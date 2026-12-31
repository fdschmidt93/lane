"""A connection to a running lane, for the interface, `lane run`, `lane acp` and your own scripts."""
import asyncio
import contextlib
import itertools
import json
import os
import re
from pathlib import Path

from .core import procs

ENDED = "lane was ended, as with `lane stop` or /quit in a terminal"
LARGEST = 2**26  # bytes of a message that the supervisor takes


def source(b):
    """(language, code) of the block of a tool call; a %%bash cell is a script. The code is "" if the call has none."""
    args = b.get("args")
    code = args.get("code") or args.get("script") if isinstance(args, dict) else None
    code = code if isinstance(code, str) else ""
    cell = re.match(r"\s*%%bash[^\n]*\n", code)
    return ("bash", code[cell.end():]) if cell else (b.get("tool"), code)


def run_dir():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"lane-{os.getuid()}"


def running():
    """[{root, pid, socket}] of live lanes; entries of dead ones are removed."""
    out, here = [], run_dir()
    if here.exists() and here.stat().st_uid != os.getuid():  # in /tmp anybody could have made it
        return out
    for f in sorted(here.glob("*.json")):
        try:
            d = json.loads(f.read_text())
            d["root"], d["pid"], d["socket"]
        except (OSError, ValueError, LookupError, TypeError):  # just being written, or not ours
            continue
        with contextlib.suppress(OSError):
            if (born := procs.born(d["pid"])) and d.get("born", born) == born:
                out.append(d)
                continue
        for dead in (f, f.with_suffix(".sock")):
            with contextlib.suppress(OSError):
                dead.unlink()
    for f in here.glob("*-*.sock"):  # those of `lane run`, which have no entry
        if not f.with_suffix(".json").exists() and not procs.born(f.name.split("-")[0]):
            f.unlink(missing_ok=True)
    return out


def find(root):
    """The socket of the lane in `root`; one that is just ending has none any more."""
    return next((d["socket"] for d in running() if d["root"] == str(root) and os.path.exists(d["socket"])), None)


class Client:
    """await Client.open(socket); send(op, …); await ask(op, …); async for message in client."""

    @classmethod
    async def open(cls, socket, kind="script", answers=False, window=None):
        """answers=True: this client shows the agents' questions to a person. window: the id of its window, the same when it connects again."""
        self = cls()
        self.reader, self.writer = await asyncio.open_unix_connection(str(socket), limit=2**31)
        self.waiting, self.ids, self.queue = {}, itertools.count(1), asyncio.Queue()
        self.ending = False  # somebody has ended lane, so it did not fail
        if kind:
            self.send("hello", kind=kind, answers=answers, window=window)
        self.task = asyncio.create_task(self._read())
        return self

    def send(self, op, **fields):
        data = (json.dumps({"op": op, **fields}, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        if len(data) > LARGEST:
            raise ValueError(f"{len(data) / 2**20:.0f} MB are too much for one message; put it in a file")
        self.writer.write(data)

    async def ask(self, op, **fields):
        """A request with an answer. Raises RuntimeError with the reason if it fails."""
        if self.task.done():
            raise RuntimeError("lane has ended")
        rid = next(self.ids)
        self.waiting[rid] = fut = asyncio.get_running_loop().create_future()
        self.send(op, rid=rid, **fields)
        try:
            r = await fut
        finally:
            self.waiting.pop(rid, None)
        if r.get("error"):
            e = RuntimeError(r["error"])
            e.kind = r.get("kind")
            raise e
        return r

    async def _read(self):
        try:
            while line := await self.reader.readline():
                m = json.loads(line)
                if m["op"] == "answer" and isinstance(m.get("rid"), int):  # one of ask(); who sent a request with an id of its own reads the answer here
                    fut = self.waiting.get(m["rid"])
                    if fut and not fut.done():
                        fut.set_result(m)
                else:
                    self.ending = self.ending or m["op"] == "ending"
                    await self.queue.put(m)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_result({"error": "lane has ended"})
            await self.queue.put(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        m = await self.queue.get()
        if m is None:
            raise StopAsyncIteration
        return m

    async def close(self):
        self.task.cancel()
        self.writer.close()
