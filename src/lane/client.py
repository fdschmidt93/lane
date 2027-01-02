"""A connection to a running lane, for the interface, `lane run`, `lane acp` and your own scripts."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import procs
from .core.wire import BlockInfo, Request, SessionInfo

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Self

ENDED = "lane was ended, as with `lane stop` or /quit in a terminal"
LARGEST = 2**26  # bytes of a message that the supervisor takes
GONE = 69  # the interface of a window of `lanes` ends with this if its lane has ended under it


def source(b: BlockInfo) -> tuple[str, str]:
    """(language, code) of the block of a tool call; a %%bash cell is a script. The code is "" if the call has none."""
    args = b.get("args")
    code = args.get("code") or args.get("script") if isinstance(args, dict) else None
    code = code if isinstance(code, str) else ""
    cell = re.match(r"\s*%%bash[^\n]*\n", code)
    return ("bash", code[cell.end() :]) if cell else (b.get("tool"), code)  # ty: ignore[invalid-explicit-return]


# how a conversation stands, what matters most first: its sign and the colour of that
STANDS = {
    "asks": ("?", "yellow"),
    "failed": ("✗", "red"),
    "paused": ("‖", "magenta"),
    "cut off": ("‖", "yellow"),
    "working": ("◌", "yellow"),
    "background": ("○", "cyan"),
    "idle": ("○", "cyan"),
    "starting": ("…", "dim"),
    "waiting": ("…", "dim"),
    "frozen": ("❄", "red"),
    "stopped": ("■", "red"),
    "done": ("✓", "green"),
}


def stands(s: SessionInfo) -> str:
    """One of these. An agent that only the end of lane has cut off has not failed: it goes on with a message, as a paused one."""
    return "cut off" if s.get("cut") else s["status"]


def fresh(s: SessionInfo) -> bool:
    """Has it ended, and you have not seen it yet?"""
    return (s.get("done_at") or 0) > s.get("seen", 0)


def asleep(s: SessionInfo) -> bool:
    """A conversation of your own in which nothing runs: writing to it goes on with it."""
    return not s.get("parent") and not s.get("alive") and s["status"] in ("idle", "stopped")


def numbered(a: Request) -> bool:
    """Whether the choices of a question have numbers: not if one is a number itself, as nobody could tell which is meant."""
    return not any(str(o).strip().isdecimal() for o in a.get("options") or [])


def choice(a: Request, text: str) -> str | None:
    """The answer that somebody gives with the words or the number of a choice; an agent also takes words of their own. None if it is none of these."""
    text, options = text.strip(), a.get("options") or []
    if text in options:
        return text
    if numbered(a) and text.isdecimal() and len(text) < 9 and 0 < int(text) <= len(options):
        return options[int(text) - 1]
    if a.get("free") or not options:
        return text
    return next((o for o in options if o.lower() == text.lower()), None)


def origin(name: str, sessions: Mapping[str, SessionInfo]) -> str:
    """The conversation of the user that an agent belongs to."""
    while (s := sessions.get(name)) and (up := s.get("parent")) and up in sessions:
        name = up
    return name


def several(word: str, sessions: Mapping[str, SessionInfo]) -> bool:
    """Is it "all" or #tag, and no name?"""
    return word not in sessions and (word == "all" or word[:1] == "#")


def meant(word: str, sessions: Mapping[str, SessionInfo], top: str | None = None) -> list[str] | None:
    """Who is meant by a name, also one that an agent had before, or of those that have not finished by "all" or #tag; in the conversation `top`, or in all of them. None if it is nothing
    of this."""
    if word in sessions:
        return [word]
    if same := [n for n in sessions if n.lower() == word.lower()] or [
        n for n, s in sessions.items() if word in s.get("was", ())
    ]:
        return same[:1]
    if not several(word, sessions):
        return None
    here = {n: s for n, s in sessions.items() if top is None or origin(n, sessions) == top}
    # a conversation of the user only if it is held: that ends with a message
    over = lambda s: s["status"] in ("done", "stopped") if s.get("parent") else s["status"] != "paused"
    return [
        n for n, s in here.items() if not over(s) and (word == "all" or word[1:] in (s.get("tags") or []))
    ]


def nobody(word: str, sessions: Mapping[str, SessionInfo], top: str | None = None) -> str:
    """Why "all" or #tag in the conversation `top`, or in all of them, means nobody."""
    its = (s for n, s in sessions.items() if top is None or origin(n, sessions) == top)
    if any(s.get("parent") if word == "all" else word[1:] in (s.get("tags") or []) for s in its):
        whom = "all agents" if word == "all" else f"all agents with {word}"
        return f"{whom} have finished; a name brings one back"
    return f"nobody to write to: @{word}"


def recipients(
    text: str, sessions: Mapping[str, SessionInfo], top: str | None = None
) -> tuple[list[str], str, bool]:
    """(names, message, whether it is for one agent) of "@name message"; also several names, @all and @#tag."""
    names, one = [], True
    while m := re.match(
        r"\s*@(\S+?)(?:,+(?=@)|[:,]*(?:\s*\n|\s+)(?=\s*\S))", text
    ):  # the first line of the message keeps its indentation
        who = meant(m[1], sessions, top)
        if who is None:
            break
        if not who:
            return [], m[1], False
        one = one and not names and not several(m[1], sessions)
        names += [n for n in who if n not in names]
        text = text[m.end() :]
    return names, text, one


def run_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"lane-{os.getuid()}"


def running() -> list[dict[str, Any]]:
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


def find(root: Path | str) -> str | None:
    """The socket of the lane in `root`; one that is just ending has none any more."""
    return next(
        (d["socket"] for d in running() if d["root"] == str(root) and os.path.exists(d["socket"])), None
    )


class Client:
    """await Client.open(socket); send(op, …); await ask(op, …); async for message in client."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    waiting: dict[int, asyncio.Future[Request]]
    ids: itertools.count[int]
    queue: asyncio.Queue[Request | None]
    task: asyncio.Task[None]

    @classmethod
    async def open(
        cls, socket: Path | str, kind: str | None = "script", answers: bool = False, window: str | None = None
    ) -> Client:
        """answers=True: this client shows the agents' questions to a person. window: the id of its window, the same when it connects again."""
        self = cls()
        self.reader, self.writer = await asyncio.open_unix_connection(str(socket), limit=2**31)
        self.waiting = {}
        self.ids, self.queue = itertools.count(1), asyncio.Queue()
        self.ending = False  # somebody has ended lane, so it did not fail
        if kind:
            self.send("hello", kind=kind, answers=answers, window=window)
        self.task = asyncio.create_task(self._read())
        return self

    def send(self, op: str, **fields: object) -> None:
        data = (json.dumps({"op": op, **fields}, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        if len(data) > LARGEST:
            raise ValueError(f"{len(data) / 2**20:.0f} MB are too much for one message; put it in a file")
        self.writer.write(data)

    async def ask(self, op: str, **fields: object) -> Request:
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
            e.kind = r.get("kind")  # ty: ignore[missing-attribute]
            raise e
        return r

    async def _read(self) -> None:
        try:
            while line := await self.reader.readline():
                m = json.loads(line)
                if m["op"] == "answer" and isinstance(
                    m.get("rid"), int
                ):  # one of ask(); who sent a request with an id of its own reads the answer here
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

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Request:
        m = await self.queue.get()
        if m is None:
            raise StopAsyncIteration
        return m

    async def close(self) -> None:
        self.task.cancel()
        self.writer.close()
