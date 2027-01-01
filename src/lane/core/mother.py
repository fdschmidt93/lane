"""One process that has loaded what all sessions have in common, and forks each of them. So they share that memory, and none has to load
it again: an agent takes 10 ms to start instead of 170, and a fraction of the memory. Each is still a process with an interpreter of its own.

The supervisor starts one as soon as a second session wants the same Python (Mother), and sends it the descriptors of each new one over a
socket. Back come its pid and, when it has ended, its code. The mother runs main() and ends with lane."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import json
import os
import select
import signal
import socket
import sys
import tempfile
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import procs

if TYPE_CHECKING:
    from typing import Self  # Python 3.10, which may run main(), does not have it

PATIENCE = 10  # seconds in which a mother that has answered before has to fork


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())  # so that the folder below goes
    given = int(os.environ.pop("LANE_MOTHER"))
    sock = socket.socket(fileno=os.dup(given))  # a low number, as select() needs it, and not inherited
    os.close(given)
    from . import session

    def say(**kw: Any) -> None:
        with contextlib.suppress(OSError):  # lane has gone
            sock.send(json.dumps(kw).encode())

    with tempfile.TemporaryDirectory() as folder:
        base = session.prepare(folder)
    bell, ring = os.pipe()
    os.set_blocking(ring, False)
    signal.set_wakeup_fd(ring)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    gc.collect()
    gc.freeze()  # a collection would write to all objects, and so copy them for each child

    children: set[int] = set()
    more = True
    while more or children:
        ready, _, _ = select.select([bell, *([sock] if more else [])], [], [])
        if bell in ready:
            os.read(bell, 4096)
            for pid in list(children):
                gone, status = os.waitpid(pid, os.WNOHANG)
                if gone:
                    children.discard(pid)
                    say(pid=pid, code=os.waitstatus_to_exitcode(status))
        if sock in ready:
            data, fds, _, _ = socket.recv_fds(sock, 2**16, 3)
            if not data:
                more = False
                continue
            began, go = os.pipe()
            id = json.loads(data)["id"]
            try:
                pid = os.fork()
            except OSError as e:  # no more processes: the others go on
                for x in (began, go, *fds):
                    os.close(x)
                say(id=id, error=str(e))
                continue
            if not pid:
                signal.set_wakeup_fd(-1)
                signal.signal(signal.SIGCHLD, signal.SIG_DFL), signal.signal(signal.SIGTERM, signal.SIG_DFL)
                os.setsid()
                os.write(go, b".")
                for x in (sock.detach(), bell, ring, began, go):
                    os.close(x)
                os.dup2(fds[2], 1), os.dup2(fds[2], 2), os.close(fds[2])
                return session.main(fds[:2], base)
            children.add(pid)
            os.close(go), os.read(began, 1), os.close(began)  # it can be ended as a group from now on
            for x in fds:
                os.close(x)
            say(id=id, pid=pid)


class Child:
    """A session that a mother has forked, for the supervisor: what it needs of asyncio's Process."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.gone = asyncio.Event()
        self.lost = False  # it ended only because the mother did

    def end(self, code: int) -> None:
        self.returncode = code
        self.gone.set()

    async def wait(self) -> int:
        while self.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.gone.wait(), 1)
            # the mother hangs, or it would have said so
            if self.returncode is None and not procs.born(self.pid):
                self.end(-signal.SIGKILL)
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            os.kill(self.pid, signal.SIGKILL)


class Mother:
    children: dict[int, Child]
    asked: dict[int, asyncio.Future[Child]]
    ids: itertools.count[int]
    lock: asyncio.Lock
    sock: socket.socket
    proc: asyncio.subprocess.Process
    reading: asyncio.Task[None]

    @classmethod
    async def start(cls, cmd: list[str], env: dict[str, str], cwd: Path, log: IO[Any]) -> Self:
        self = cls()
        self.children = {}
        self.asked = {}
        self.ids = itertools.count()
        self.lock = asyncio.Lock()
        self.ended = False
        self.answers = False  # has it answered yet? The first time it may have to make an environment
        # it does not answer any more: its children go on, but the next ones are not from it
        self.hangs = False
        self.sock, its = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.sock.setblocking(False)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *cmd,
                env={**env, "LANE_MOTHER": str(its.fileno())},
                cwd=cwd,
                pass_fds=[its.fileno()],
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        except BaseException:
            self.sock.close()
            raise
        finally:
            its.close(), log.close()
        self.reading = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        loop = asyncio.get_running_loop()
        with contextlib.suppress(OSError):
            while data := await loop.sock_recv(self.sock, 2**16):
                m = json.loads(data)
                if "code" in m:
                    child = self.children.pop(m["pid"])
                    child.gone.is_set() or child.end(m["code"])
                    continue
                asked, self.answers = self.asked.pop(m["id"]), True
                if "error" in m:
                    asked.done() or asked.set_exception(ChildProcessError(m["error"]))
                    continue
                self.children[m["pid"]] = child = Child(m["pid"])
                if asked.done():  # nobody waits for it any more
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    asked.set_result(child)
        self.ended = True
        self.sock.close()
        for f in self.asked.values():
            if not f.done():
                f.set_exception(ChildProcessError("what forks the sessions has ended"))
        for child in self.children.values():  # nobody would hear of their end
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.lost = True
            child.end(-signal.SIGKILL)
        await self.proc.wait()

    async def fork(self, fds: list[int]) -> Child:
        """A child with these descriptors: what it reads and writes, and its log."""
        async with self.lock:  # the socket takes only a few at once
            if self.ended or self.hangs:
                raise ChildProcessError(
                    f"what forks the sessions {'has ended' if self.ended else 'does not answer'}"
                )
            id = next(self.ids)
            self.asked[id] = f = asyncio.get_running_loop().create_future()
            socket.send_fds(self.sock, [json.dumps({"id": id}).encode()], fds)
            try:
                # what comes later is ended in _read()
                return await asyncio.wait_for(asyncio.shield(f), PATIENCE if self.answers else 60)
            except TimeoutError:
                f.cancel()
                self.hangs = True
                raise ChildProcessError("what forks the sessions does not answer") from None
            except asyncio.CancelledError:  # nobody hears its answer
                f.cancel()
                raise

    async def end(self) -> None:
        # after the first, `uv run` and the mother remove their folders
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not self.reading.done():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, sig)
                await asyncio.wait({self.reading}, timeout=2)
