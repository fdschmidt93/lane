"""The fixed part around all agents: processes, keys, model calls, spending, logs, MCP, clients.

Nothing an agent does inside its session can change what happens here.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import fcntl
import fnmatch
import glob
import hashlib
import importlib
import itertools
import json
import math
import mimetypes
import os
import random
import re
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn

from ..client import LARGEST
from . import box, config, desktop, mcp_config, past, procs, version
from .box import open_own
from .connection import Client
from .conversations import Conversations
from .mother import Child, Mother
from .wire import BlockInfo, Handed, LogRow, ModelInfo, Request, SessionInfo, valid

if TYPE_CHECKING:
    import mcp_types

    from lane.providers import Registry

    from .mcp_config import Server
    from .mcp_host import Form, McpHost

HERE = Path(__file__).resolve().parent.parent
PING = 2.0
PATIENCE = 120.0  # seconds after its first failure in which a model call is tried again
FROZEN = 30.0  # seconds without an answer after which an agent is shown as frozen
# requests that may begin or end a turn, see Session.rests
COUNTED = ("start", "user", "message", "agent", "news", "event", "command", "back", "stop")
# tokens at most for a picture of 2000 × 2000 pixels, the largest that live/pictures.py makes: width × height / 750
PICTURE = 5400
HANDED = "handed.json"  # what one lane leaves for the next one, in .lane/s
NOBODY = {"all": "all of them", "user": "you", "lane": "lane itself"}  # what no agent is called
ASKED = "the user restarted it"  # why a process is a new one
AGAIN = "the user restarted lane"
ENDED = "it was ended before it had finished"
CUT_OFF = f"{ENDED}; a message makes it go on"
BEFORE = "the one before was ended"
RENAMED = "[your agent {old} is called {new} now]"
SHARED = "the project's uv environment, with the worktree's own code first, as there is no uv.lock"
UNSURE = "lane ended before it was known whether this ran"


def python_for(root: Path, settings: Mapping[str, Any], tree_of: Path | None = None) -> tuple[list[str], str]:
    """(command, description) that starts Python with the project's packages plus IPython, without changing the project.
    tree_of: the project, if `root` is in a worktree."""
    if settings.get("python"):
        return box.argv(settings["python"]), "your settings"
    uv, root = shutil.which("uv"), Path(root)
    project = next((p for p in [root, *root.parents] if (p / "pyproject.toml").exists()), None)
    if not uv:
        return [sys.executable], box.NO_UV if any(
            (p / ".venv").exists() for p in (root, project) if p
        ) else "lane's own environment"
    run = [uv, "run", "-q", "--with", "ipython"]
    if project and tree_of:
        lock = ["--frozen"] * any((p / "uv.lock").exists() for p in (project, *project.parents))
        # without a lock file uv would choose all versions anew, which takes long and may fail
        if not lock and box.same_project(root, tree_of) and (home := box.venv_of(tree_of)):
            return [*run, "--no-sync", "--project", str(home), "python"], SHARED
        return [*run, *lock, "--project", str(project), "python"], "this worktree's own uv environment"
    if project and (project / ".venv").exists():
        return [*run, "--no-sync", "--project", str(project), "python"], "the project's uv environment"
    if (root / ".venv").exists():
        return [
            *run,
            "--no-project",
            "--python",
            str(root / ".venv/bin/python"),
            "python",
        ], "the project's .venv"
    return [
        *run,
        "--no-project",
        "--isolated",
        "python",
    ], "a plain environment; the project has none yet (`uv sync`, then /restart)"


def words(tags: Iterable[str] | str | None) -> list[str]:
    """Tags as they are typed after a #: ["Review", "second pass"] or "review, slow", one word each."""
    out = (
        "-".join(t.strip("#: \n").split())
        for t in (tags if isinstance(tags, str) else ",".join(map(str, tags or []))).split(",")
    )
    return list(dict.fromkeys(t for t in out if t))


def _by_user(b: BlockInfo) -> bool:
    """Is this block a message of the user, or a command or cell they ran by hand?"""
    return b.get("kind") == "user" and not b.get("sender") or b.get("by") == "user"


# what the user sends to an agent, and how each begins in the message box
SENT = {"user": "", "bash": "!", "python": ">", "command": ""}


def _lock(folder: Path) -> int | None:
    """The folder, open: no other lane uses this conversation as long as we hold it. None if one does."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)


def _size(body: dict[str, Any]) -> int:
    """Bytes of a model request that cost something."""
    return len(
        json.dumps([body["messages"], body.get("tools")], ensure_ascii=False).encode("utf-8", "replace")
    )


def _pictures(model: ModelInfo, body: dict[str, Any]) -> int:
    """How many pictures the model gets with a request, see Supervisor._with_pictures()."""
    return (
        sum(len(m.get("images") or ()) for m in body["messages"])
        if "image" in (model.get("input") or ())
        else 0
    )


def refused_at(body: dict[str, Any]) -> int:
    """How many tokens a request was that the provider found too long: what it has counted, unless what one can read is more than that."""
    return max(
        body.get("used") or 0,
        _size({**body, "messages": [{**m, "native": None} for m in body["messages"]]}) // 4,
    )


def _script(job: Mapping[str, Any]) -> str:
    """How a shell command is called that has no name for the agent."""
    return f"`{textwrap.shorten(job['script'], 60, placeholder=' …')}`"


def _money(x: float) -> str:
    return f"{x:.2f}" if x >= 0.095 or not x else f"{x:.2g}" if x >= 0.0001 else "0.0001"


class Declined(Exception):
    """The user does not want to answer the question of an agent."""


class Refused(RuntimeError):
    """Not done, and why: kind is "cap" or "model"; wait: it can be done once you raise the cap."""

    def __init__(self, kind: str, text: str, wait: bool = False) -> None:
        super().__init__(text)
        self.kind, self.wait = kind, wait


@dataclass(eq=False)
class Sent:
    """Something on its way to an agent, kept until its id comes back with a message of the conversation, or it runs; each new process gets it again."""

    op: str  # of SENT: of the user; "message": of another agent; "agent": the report of one of its own; "news": what it has not read of its process, or of lane
    text: str
    kw: dict[str, Any]  # what its process gets of it, with its id
    by: str | None = None  # the window that has sent it
    client: Client | None = None
    same: tuple[Any, ...] | None = (
        None  # a later one that says the same of more, or something newer, takes its place, see _tell_name() and _told_too()
    )
    time: int = field(default_factory=lambda: int(time.time()))
    task: bool = False  # the task of an agent. It goes the way of all messages: not to one that is held back
    out: bool | Client | None = None  # a process has it, or this window, see Supervisor.flow()
    block: BlockInfo | None = None  # what the process has made of a message
    read: bool = False  # from now on it cannot be taken back
    runs: bool = False  # a cell or command that has begun, and the agent has not heard yet what came of it
    ran: str | None = None  # its block, if there is one

    @property
    def id(self) -> str:
        return self.kw["id"]


class Session:
    """One agent as the supervisor sees it."""

    def __init__(
        self,
        sup: Supervisor,
        name: str,
        folder: str,
        root: Path | str,
        parent: str | None = None,
        task: str | None = None,
        **conf: Any,
    ) -> None:
        self.sup = sup
        self.name = name
        self.root = Path(root)
        self.parent = parent
        self.task = task
        self.conf = conf
        self.dir = sup.home / "s" / folder  # that stays, whatever it is called
        self.ids = folder  # what the ids of its blocks begin with
        self.was: list[str] = []  # names it had since it was opened
        self.status = "waiting"
        self.report: str | None = None
        self.answers: list[
            str
        ] = []  # since it got its work, as it may answer again when a job of its own ends
        self.python = ""
        # since it was opened, and before that
        self.usage, self.earlier = (
            {"input": 0, "cached": 0, "written": 0, "output": 0, "cost": 0.0} for _ in range(2)
        )
        self.old = 0.0  # dollars, before lane was started
        self.context = 0  # tokens of the last request with its answer
        self.hit: float | None = None  # which part of the request came from the cache
        self.model: str | None = None
        self.thinking: str | None = None
        self.used: tuple[str, str] | None = None  # (model, level) of the last request of its conversation
        # (model, its window in models.json, so many tokens the provider did not take all the same), see window()
        self.refused: tuple[str, int | None, int] | None = None
        # why its last turn has failed, if it has; that is only its end if nothing will wake it any more
        self.failed: str | None = None
        self.seen = 0  # the user has seen on a screen how it stood then
        self.jobs: list[dict[str, Any]] = []
        self.jobs_ended: list[dict[str, Any]] = []  # since its last message
        self.jobs_closed: set[tuple[str, float]] = (
            set()
        )  # of these, (name, since) of those that the user has closed
        self.timers = 0
        # what its cells have set up: {"waits": timers and rules, "hooks"}, in words
        self.made: dict[str, list[str]] = {}
        self.wakes = 0  # how much will still wake it
        self.waking = False  # something does so now
        # the names of jobs that ended with a process of it; the agent has not read that yet
        self.lost: list[str] = []
        self.going: set[str] = set()  # ids of blocks that are not through
        # what state.json, now.json and unread.json have, see Supervisor.put()
        self.files: dict[str, Any] = {"unread.json": []}
        self.blocks: dict[str, BlockInfo] = {}
        self.calls: dict[int, asyncio.Task] = {}
        self.proc: asyncio.subprocess.Process | Child | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.kind: int | None = None  # those of the same kind can share memory, see _forked()
        self.pong: float = 0
        self.frozen = False  # it has not answered for a while, see Supervisor._watch()
        self.busy = False
        self.done_at: float | None = None
        self.starts: list[float] = []
        self.closing: str | None = None
        self.reported: str | None = None  # how it had ended when the agent that started it heard so
        self.since, self.by_user = time.time(), False
        # its work, for the clock you see
        self.began: float | None = None
        self.ended: float | None = None
        # you hold it back: until it gets a message nothing starts a turn, also in a new process
        self.halt = False
        self.shown: SessionInfo | None = None  # what the interfaces were told last
        self.stopped: bool | str = (
            False  # you have stopped it, and since then it got no message and began nothing: a new process does not go on either; "paused": with /pause
        )
        # numbers of the last request that may start a turn, and of the last one that `status` has the outcome of
        self.told = self.heard = 0
        self.moved = 0  # the number of the last request that gave it an agent of another one
        self.launching: asyncio.Task | None = None  # the task that runs the process
        self.unfit = 0  # how often its answer did not fit returns=
        self.data: str | None = None  # the last that did, as JSON
        self.why: str | None = None  # why lane ended the process
        self.crash = ""  # what the process said last
        self.variables = False  # code has run in its process
        self.spoken = False  # somebody has said something in it, though it may be taken back by now
        self.begun = False  # something is in its conversation, so it has its copies of kit.py and so on
        # {file: its rows that could not be written yet}, see write()
        self.unsaved: dict[str, list[bytes]] = {}
        self.warned: tuple[str, str] | None = None  # (the block that says so, why)
        self.commands: dict[str, str] | None = None  # the slash commands that its process has, {name: help}
        # what can follow them, {name: {word: {"takes", "help"}}}
        self.words: dict[str, dict[str, dict[str, str]]] = {}
        # what an interface or lane asked of an agent while it had no process: sent once, never again
        self.once: list[tuple[str, dict[str, Any]]] = []
        self.over: asyncio.Future[None] | None = None  # while it is closed or falls asleep: that is done
        self.pending: list[Sent] = []  # sent, but not in the conversation yet, see keep()
        if task:
            self.keep("user", task, **({"sender": parent} if parent else {}))
            self.pending[0].task = True
        # ids of what its process was sent and is not to read any more, see recall()
        self.recalled: set[str] = set()
        self.away: str | None = None  # why it had no process, for the one that starts next
        self.left: float | None = None  # when it was last seen at work, by a lane that was killed
        self.sent = 0  # messages of the agent that started it
        # of other agents that it has not answered: (who asks, the entry in pending, future), see on_question()
        self.questions: list[tuple[Session, Sent, asyncio.Future]] = []
        self.aside = False  # it had reported and only answers a question: its report stays, and nobody else hears of it
        self.stopping = False  # the user pressed stop
        self.tries = 0  # how often its process died during this turn, since a call has finished in it
        # open folder; no other lane uses this conversation as long as we hold it
        self.lock: int | None = None
        # the client this session belongs to: it offers tools, answers questions, and the session ends with it
        self.host: Client | None = None
        self.editor = False  # an editor has opened it, not somebody at a terminal
        # ids of the windows and editors that have it open, also of those that have gone without quitting, see Client.do_leave()
        self.windows: set[str] = set()
        self.held = 0.0
        self.trouble: str | None = None
        self.settings: dict[str, Any] | None = None  # those its process was started with
        # (model that has written something for it, when), see Supervisor._attempts()
        self.answered: tuple[str, float] = "", 0.0
        # what it was asked to do and has not done yet, see request()
        self.asked: dict[int, asyncio.Future] = {}
        self.cut: set[str] = set()  # blocks that are no longer in it
        self.handed: Handed | None = (
            None  # how it goes on when lane starts again, see Supervisor.restart_all()
        )
        self.follows: dict[
            str, list[str]
        ] = {}  # {folder of an agent: names of its events that this one hears}

    def last(self, usage: Mapping[str, Any]) -> None:
        """What its last request used."""
        read = {k: usage.get(k) or 0 for k in ("input", "cached", "written")}
        if any(read.values()):
            self.context = sum(read.values()) + (usage.get("output") or 0)
            self.hit = read["cached"] / sum(read.values())

    def window(self, m: ModelInfo | None) -> int | None:
        """How many tokens the model `m` takes: what models.json says, or fewer if the provider has refused so many in this conversation."""
        of, known, n = self.refused or (None, None, None)
        return (
            min(known or n, n)  # ty: ignore[invalid-argument-type]
            if m and (of, known) == (f"{m['provider']}/{m['id']}", m.get("contextWindow"))
            else (m or {}).get("contextWindow")
        )

    def last_words(self) -> str:
        return next(
            (b["md"] for b in reversed(self.blocks.values()) if b["kind"] == "text" and b.get("md")), ""
        )

    def public(self) -> SessionInfo:
        from lane.providers import cost, level, levels, rereads

        m = self.sup.find_model(self.model)
        fit, name = levels(m) if m else [], f"{m['provider']}/{m['id']}" if m else self.model
        change: dict[str, Any] | None = None  # what the next turn changes, or would change at another level
        if m and self.used:
            full = "written" if (m.get("cost") or {}).get("cacheWrite") else "input"
            none = dict.fromkeys(("input", "cached", "written", "output"), 0)
            again, cheap = (cost(m, {**none, k: self.context}) for k in (full, "cached"))
            change = {
                "from": self.used[1],
                "tokens": self.context,
                "cost": again and max(0, again - cheap),  # ty: ignore[unsupported-operator]
                "rereads": [
                    x for x in fit if self.context and (self.used[0] != name or rereads(m, self.used[1], x))
                ],
            }
        self.clock()
        if self.ended and any(c.shows == self.name for c in self.sup.clients):
            self.seen = self.ended
        return {
            "name": self.name,
            "status": self.stands,
            "parent": self.parent,
            "task": (self.task or "")[:200],
            "root": str(self.root),
            "folder": self.dir.name,
            "model": name,
            "alone": not m or bool(self.sup.fake_model) or self.sup.registry.alone(m),
            "thinking": level(m, self.thinking) if m else self.thinking,
            "levels": fit,
            "change": change,
            "usage": self.usage,
            "earlier": self.earlier,
            "screens": len({c.id for c in self.sup.clients if c.shows == self.name}),
            "context": self.context,
            "hit": self.hit,
            "window": self.window(m),
            "input": (m or {}).get("input") or ["text"],
            "python": self.python,
            "jobs": self.jobs,
            "ended": self.jobs_ended,
            "timers": self.timers,
            "heard": self.heard if self.alive else self.told,
            "rests": self.rests,
            "since": self.since,
            "unread": self.unread,
            "ids": self.ids,
            "was": self.was,
            "tags": self.conf.get("tags") or [],
            "report": (self.report or "")[:300],
            "cut": (cut := self.status == "failed" and self.report == CUT_OFF),
            "began": self.began,
            "done_at": self.ended,
            "seen": self.seen,
            "alive": self.running,
            "variables": self.running and self.variables,
            **(
                {"error": self.report or self.failed or "", "trouble": self.trouble}
                if not cut
                and (self.status == "failed" or self.failed and self.status in ("idle", "starting"))
                else {}
            ),
        }

    def choice(self) -> dict[str, Any]:
        """What its process has to know about the model and the level."""
        p = self.public()
        return {
            "config": {
                "limits": {
                    "model": p["model"],
                    "context": p["window"],
                    "levels": p["levels"],
                    "input": p["input"],
                }
            },
            "turn": {"model": self.model, "thinking": p["thinking"]},
        }

    def clock(self) -> None:
        """When it began to work and ended. The time between, when it is paused or gets more work later, does not count."""
        now = time.time()
        if self.closing == "closed":  # that is no end of its work
            return
        if not (
            self.status == "working"
            or self.stands == "background"
            or self.status == "starting"
            and (self.pending or self.busy)
            and not self.ended
        ):
            self.ended = self.began and (self.ended or now)
        elif self.began is None or self.ended:
            self.began, self.ended = self.began + now - self.ended if self.began and self.ended else now, None

    @property
    def at_work(self) -> bool:
        return self.status in ("waiting", "starting", "working", "idle")

    @property
    def running(self) -> bool:
        """Is its process there, or about to be, or not quite gone?"""
        return bool(self.launching and not self.launching.done())

    @property
    def alive(self) -> bool:
        return bool(self.proc and self.proc.returncode is None)

    @property
    def queue(self) -> list[Sent]:
        """What the user has sent and its process does not have: it waits until the agent has finished, or is held back."""
        return [p for p in self.pending if p.op in SENT and not p.out]

    @property
    def calls_for(self) -> bool:
        """Is there something for which it needs a process now? What only waits for its next turn is none."""
        waits = lambda p: p.kw.get("by_user") if p.op == "agent" else p.op == "news" and not p.kw["wake"]
        return bool(self.once or not all(map(waits, self.pending)))

    @property
    def waiting_for(self) -> int:
        """How much will still begin a turn by itself."""
        # a command of the interface, and what comes after it, waits for a window
        due = itertools.takewhile(lambda p: not p.kw.get("window"), self.queue)
        unheard = self.alive and self.moved > self.heard  # it does not count that agent yet
        return self.wakes + unheard + (len([*due]) if self.alive and not self.halt else 0)

    @property
    def stands(self) -> str:
        """Its status for everybody else, who need not know what else there is: it is not idle while something that it has started will still wake it."""
        return (
            "frozen"
            if self.frozen
            else "background"
            if self.status == "idle" and self.waiting_for
            else self.status
        )

    @property
    def rests(self) -> bool:
        """Its work is over: no turn runs, nothing is on the way to it, and nothing that it has started will wake it."""
        return (
            self.status not in ("waiting", "starting", "working")
            and not self.frozen
            and not self.waiting_for
            and (self.heard == self.told or not self.alive)
        )

    @property
    def halted(self) -> str:
        """What it is after a stop. An agent of another one has not reported yet, so it is only paused. A program waits on if somebody has paused its agent."""
        if self.host:
            return "paused" if self.stopped == "paused" else "stopped"
        return (
            "idle"
            if self.waiting_for and not self.halt
            else "paused"
            if self.parent or self.halt
            else "stopped"
        )

    @property
    def unread(self) -> list[BlockInfo]:
        """What the user has sent and it has not read or run, as blocks; by: a cell or command. The task of an agent is from the one that started it."""
        its = lambda p: {"sender": self.parent} if p.task and self.parent else {}
        return [
            {
                "id": p.id,
                "kind": "user",
                **its(p),
                **({"by": "user"} if p.op != "user" else {}),
                "text": SENT[p.op] + p.text,
                "time": p.time,
                "window": p.by,
                "state": "later" if p.kw.get("later") else "queued",
            }
            for p in self.pending
            if p.op in SENT and not p.runs
        ]

    def keep(self, op: str, text: str, /, **kw: Any) -> None:
        """Remember what is sent, see Sent."""
        more = {k: kw.pop(k) for k in ("client", "by") if k in kw}
        kw = {"id": self.sup.id("sent"), **kw}
        if op != "agent":
            kw["line" if op == "command" else "text"] = text
        self.pending.append(Sent(op, text, kw, **more))

    def send(self, op: str, **kw: Any) -> bool:
        if op in COUNTED or kw.get("later"):
            self.told += 1
            kw["n"] = self.told
        if self.writer and not self.writer.is_closing():
            self.writer.write(
                (json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            )
            return True
        return False


class Supervisor:
    def __init__(
        self,
        root: Path | str,
        given: Mapping[str, Any] | None = None,
        ask_model: Callable[[Session, dict[str, Any], Callable[[str, str], None]], Awaitable[dict[str, Any]]]
        | None = None,
        socket: Path | None = None,
        private: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.home = self.root / ".lane"
        self.real = Path(os.path.realpath(self.home))
        self.user = config.user_dir()
        self.given, self.fake_model = {k: v for k, v in (given or {}).items() if v is not None}, ask_model
        self.settings, self.notes = config.load(self.root, self.given)
        self.wrong: list[str] = []  # what is wrong with the model files
        self.sessions: dict[str, Session] = {}
        self.clients: set[Client] = set()
        self.looking: dict[
            str, set[Client]
        ] = {}  # {id of what is in a pane only in passing: the windows that show it}
        self.asks: dict[str, dict[str, Any]] = {}
        self.ui: dict[str, Any] = {}
        # connections that only say which windows there are, see Client.do_hold()
        self.holders: set[Client] = set()
        self.updated = False  # whether lane's files are others than those that run
        # block ids start with it, also those that are on disk already
        self.run_id = str(time.time_ns() // 10**6)
        self.spent, self.reserved = 0.0, 0.0
        self.capped = 0  # how many calls wait until you raise the cap
        self.signed: Counter[str] = Counter()  # {provider: how often it got another key}
        self.registry: Registry | None = None
        self.read: set[bool | tuple] | None = None  # which state of its files the sessions and clients know
        self.mothers: dict[int, asyncio.Task[Mother]] = {}
        self.old_mothers: list[asyncio.Task[Mother]] = []
        self.clean = {self.root} if self.settings["trusted"] else set()  # see trusts()
        self.mcp_wrong: list[str] = []  # what the user was told of the files that name the MCP servers
        self.mcp: McpHost | None = None
        self.mcp_task: asyncio.Task[McpHost] | None = None
        self.unsigned: list[dict[str, Any]] = []
        self.once: list[str] = []  # notes for the first interface that comes
        self.tasks: set[asyncio.Task] = set()
        self.n = 0
        self.over = asyncio.Event()
        self.private = private  # belongs to one program and runs beside others here
        self.lock: IO[Any] | None = None
        self.pinned: dict[Path, int] = {}
        kind = self.settings["sandbox"]
        self.readonly, self.boxed = kind == "readonly", {"off": "", "readonly": "closed"}.get(kind, kind)
        self.submodules: list[Path] = []
        run = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"lane-{os.getuid()}"
        self.seen: str | None = None  # the conversation of the user that a screen showed last
        self.talks = Conversations(self.home / "s")
        # while several open or end: whether the list has changed, see _as_one()
        self.moving: list[bool] = []
        self.socket = Path(socket) if socket else run / f"{os.getpid()}-{self.run_id}.sock"
        self.starts_again = False  # whether lane starts again when this is over
        self.taken: dict[str, Handed] = {}  # {folder: what the lane before this one has handed over}

    # -- life ------------------------------------------------------------------------------------------
    async def start(self) -> Supervisor:
        await asyncio.to_thread(box.check, self)
        # each agent needs four; the usual 1024 are too few for 300
        now, most = resource.getrlimit(resource.RLIMIT_NOFILE)
        # not more: programs that agents run get it, too
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(now, min(65536, most)), most))
        self.notes += config.sessions(self.root)
        self.talks.all()  # says so if a newer lane has written them, before anything here does
        if self.boxed == "closed":
            for name in box.OWN:
                (self.home / name).mkdir(exist_ok=True)
            self.pinned, self.submodules = box.pin(self), await asyncio.to_thread(box.submodules, self.root)
        if not self.private:
            self.lock = self.file(self.home / "s" / ".lock")  # no agent can have a name with a dot
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                with self.file(self.home / "s" / ".lock", "r") as f:
                    raise RuntimeError(
                        f"a lane already runs in {self.root}; `kill {f.read().strip()}` ends it"
                    ) from None
            self.lock.truncate(0)
            print(os.getpid(), file=self.lock, flush=True)
        self.log(
            f"lane {await asyncio.to_thread(version.version)} starts, Python {sys.version.split()[0]}, {sys.platform}"
        )
        self.load_models()
        if not self.settings["python"] and python_for(self.root, self.settings)[1] == box.NO_UV:
            self.notes.append(f"agents run on {box.NO_UV}")
        await self.listen()
        if not self.private:  # programs that embed an agent connect what it uses
            self.spawn_task(self.start_mcp())
        self.spawn_task(self._watch())
        return self

    async def listen(self) -> None:
        self.socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.socket.parent.stat().st_uid != os.getuid():
            raise RuntimeError(
                f"{self.socket.parent} belongs to somebody else; set XDG_RUNTIME_DIR to a folder of yours"
            )
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()
        self.server = await asyncio.start_unix_server(self._client, str(self.socket), limit=LARGEST)
        os.chmod(self.socket, 0o600)

    def load_models(self) -> None:
        from lane.providers import Registry

        if self.registry:  # after /trust
            self.registry.trusted = self.settings["projectPlugins"]
            self.registry.follow()
        else:
            self.registry = Registry(self.user, self.home, self.settings["projectPlugins"])
            self.read, self.wrong = self.registry.seen, self.registry.problems
        kept = sorted(self.key_variables() & set(os.environ))
        if kept:
            self.notes.append(
                f"agents do not see {', '.join(kept)}; name a variable in passEnv in {self.user / 'settings.json'} if your programs need it"
            )

    def key_variables(self) -> set[str]:
        """Environment variables that hold model keys. Sessions do not get them, except those named in passEnv."""
        return (self.registry.variables() if self.registry else set()) - set(
            self.settings.get("passEnv") or []
        )

    def shown_settings(self) -> dict[str, Any]:
        """The settings as sessions and clients may see them."""
        return {k: v for k, v in self.settings.items() if k != "apiKey"}

    def told(self) -> dict[str, Any]:
        """The settings that every session is told."""
        return {k: v for k, v in self.shown_settings().items() if k in box.SETTINGS or self.boxed != "closed"}

    def tell(self, s: Session) -> None:
        """Send a session those settings that count at once."""
        now = {
            k: v
            for k, v in self.told().items()
            if k not in config.SETTINGS or config.SETTINGS[k].counts != config.RESTART
        }
        s.send("config", config={**now, **s.choice()["config"]}, turn={})

    def save(self, changes: Mapping[str, Any], project: bool | None = False) -> None:
        """Store {key: value} for you or for this project. It counts more than what the command line said, but to take one out changes nothing there."""
        new = config.save(changes, self.root if project else None)
        for k, v in changes.items():
            if v is not None:
                self.given.pop(k, None)
        self.read_settings()
        if new:
            self.say_trusted()

    def say_trusted(self) -> None:
        """You saved something for a project: then its files count, also those that come later."""
        self.note("this project is trusted from now on; /trust off takes it back")

    def look_at_settings(self) -> None:
        """Take over what was saved in another project while nobody was here."""
        with contextlib.suppress(ValueError):  # a mistake in a file; /settings says which
            if (
                not self.private
                and config.load(self.root, {**self.given, "sandbox": self.settings["sandbox"]})[0]
                != self.settings
            ):
                self.read_settings()

    def read_settings(self) -> None:
        """Take over what the files say now. The sandbox stays as it was at the start."""
        before = self.notes
        self.settings, self.notes = config.load(
            self.root, {**self.given, "sandbox": self.settings["sandbox"]}
        )
        self.load_models()
        for n in self.notes:
            if n not in before:
                self.note(n)
        self.tell_clients("settings", settings=self.shown_settings())
        for s in self.sessions.values():
            self.tell(s)
            if not s.model and (model := self.default_model()):  # there was none when it began
                s.model = model
                s.send("config", **s.choice())
                self.changed(s)
        self._fill()

    def ends_with(self) -> dict[str, Any]:
        """What a restart of all of lane ends, for the question whether you want it: `jobs`, timers, rules and hooks, and the conversations of `programs`."""
        its = [s for s in self.sessions.values() if s.running]
        return {
            "jobs": [j["name"] for s in its for j in s.jobs if j["kind"] != "shell" or not self._stays(s)],
            "made": [x for s in its for some in s.made.values() for x in some],
            "programs": [s.name for s in its if not s.parent and not self._stays(s)],
        }

    def _stays(self, s: Session) -> bool:
        """Do its shell jobs run on when lane starts again? Not in a sandbox, and not what ends with the connection of a program or an editor."""
        return self.boxed != "closed" and not ((top := self.top(s)).host or top.editor)

    async def restart_all(self) -> None:
        """Start lane anew, with the files that are there now: first in an empty folder, and only if that works it ends here. Then each goes on with what it
        did, and shell jobs run on."""
        if self.private:
            raise RuntimeError("this lane belongs to a program, which has to start it again")
        cmd = self._python(self.root, self.base(s) if (s := self._latest()) else self.root)[0]
        trial = await asyncio.create_subprocess_exec(
            *(sys.executable, "-P", "-m", "lane.cli", "_try", json.dumps(cmd)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        said = (await trial.communicate())[1].decode(errors="replace").strip()
        if trial.returncode:
            self.log("lane does not start again", said)
            last = said.rpartition("\n")[2] or f"it ended with code {trial.returncode}"
            raise RuntimeError(f"lane does not start again, so all goes on as it was: {last}")
        if not self.server.is_serving():
            raise RuntimeError("lane is ending")
        for s in self.sessions.values():
            s.handed = self._hand_over(s) if not ((top := self.top(s)).host or top.editor) else None
        its = {s.dir.name: s.handed for s in self.sessions.values() if s.handed}
        self._replace(self.home / "s" / HANDED, json.dumps({"spent": self.spent, "sessions": its}).encode())
        self.starts_again = True
        await self.close()

    def _hand_over(self, s: Session) -> Handed:
        works = s.busy and not s.stopping
        waits = s.jobs or s.timers or s.follows or s.waiting_for
        return {
            "old": s.old,
            "status": s.status,
            "goes_on": not s.closing
            and (s.status == "waiting" or s.running and bool(works or waits or not s.parent)),
            "busy": works,
            "stopped": s.stopped,
            "halt": s.halt,
            "made": s.made,
            "jobs": s.jobs,
        }

    def _take_over(self, s: Session, its: Handed) -> None:
        """Go on with it as it was before lane started again."""
        if lacks := Handed.__annotations__.keys() - its.keys():  # before anything changes here
            raise ValueError(f"the lane before did not say: {', '.join(sorted(lacks))}")
        s.old = its["old"]
        if not its["goes_on"]:
            return
        s.closing, s.stopped, s.halt = None, its["stopped"], its["halt"]
        if its["status"] == "waiting":  # for room, without a process
            s.status = "waiting"
            return self._fill()
        s.jobs, s.made, s.busy, s.status = its["jobs"], its["made"], its["busy"], "starting"
        old = self._ended_with(s)
        self._anew(s, AGAIN)
        self.launch(s, restarted=AGAIN, old=old)

    def close(self) -> Coroutine[Any, Any, bool | None]:
        """End every agent, job and server started here. From this call on nobody joins, see client.find() and do_hold()."""
        if not self.server.is_serving():  # somebody else has asked for it already
            return self.over.wait()
        self.server.close()
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()
        return self._close()

    async def _close(self) -> None:
        self.tell_clients("ending", again=self.starts_again)
        for a in list(self.asks.values()):
            if not a["session"] and not a["answer"].done():  # of an MCP server; those of agents end with them
                a["answer"].set_result(None)
        if going := {s.over for s in self.sessions.values() if s.over}:
            await asyncio.wait(going)  # what you have stopped or closed just now is so in the next lane, too
        self._closed(self.sessions.values())
        await asyncio.gather(
            *(self.end(s, "closed") for s in list(self.sessions.values())), return_exceptions=True
        )
        for s in self.sessions.values():
            self._save(s)
            self._clear(s)
        for t in self.tasks - {asyncio.current_task()}:
            t.cancel()
        for t in (*self.mothers.values(), *self.old_mothers):
            with contextlib.suppress(OSError):
                await (await t).end()
        if self.mcp_task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for((await self.mcp_task).close(), 5)
        for c in list(self.clients):
            c.close()
        if self.lock:
            self.lock.close()
        for fd in [*self.pinned.values(), *(s.lock for s in self.sessions.values() if s.lock is not None)]:
            os.close(fd)
        self.over.set()

    def _closed(self, all: Iterable[Session]) -> None:
        """These end with their window, and sleep."""
        for s in all:
            s.closing = s.closing or "closed"
            if s.began and not s.reported:  # its clock goes on from there
                self._note(s, began=s.began, ended=s.ended or time.time())

    async def sleep(self, its: Sequence[Session], by_user: bool = False) -> None:
        """End what runs in these conversations, also their agents. They stay listed, without a process, until somebody writes in them, which may be
        before all has ended. by_user: they have stopped it, so it was not cut off."""
        all_ = [x for s in its for x in self.family(s)]
        with self._until_over(all_):
            held, before = {x for x in all_ if x.stopped}, {p.id for x in all_ for p in x.pending}
            for x in all_:
                # what has come by now waits until then, too
                x.closing, x.halt, x.stopped = "asleep", True, x.stopped or by_user
            await asyncio.gather(*(self.end(x, "asleep") for x in all_))
            for x in all_:
                if x.closing == "asleep" and self.sessions.get(x.name) is x:
                    self._rest(x, x in held, by_user)
                    # what you have run by hand since then; for a message it has woken already
                    if any(op != "event" for op, _ in x.once) or any(
                        p.op in ("bash", "python") and p.id not in before for p in x.pending
                    ):
                        self._wake(x)

    @contextlib.contextmanager
    def _until_over(self, its: Sequence[Session]) -> Generator[None]:
        """These are being closed, or fall asleep: see Session.over."""
        over = asyncio.get_running_loop().create_future()
        for x in its:
            x.over = over
        try:
            yield
        finally:
            over.set_result(None)
            for x in its:
                x.over = None if x.over is over else x.over

    def _rest(self, s: Session, held: bool, by_user: bool) -> None:
        """How a conversation stands whose process was ended with others, and not because it had finished."""
        s.stopped = s.stopped if held and s.parent else False
        if not s.parent:
            s.status, s.away = "idle", BEFORE
        elif s.reported or held:  # it goes on where it was held, and reports then
            s.status = s.reported or "paused"
        elif by_user:
            self._cut_off(s, "stopped", f"stopped with {self.top(s).name}")
        else:
            self._cut_off(s)
        s.halt = bool(s.stopped) or any(p.op == "user" and not p.task for p in s.pending)
        s.variables = False
        self._answer(s, "stopped", None, True)
        self._outputs_gone(s)
        self.changed(s)

    def _cut_off(self, a: Session, how: str = "failed", report: str = CUT_OFF) -> None:
        """An agent had not finished when its process was ended. The one that started it reads that with its next step."""
        a.status = a.reported = how
        a.report = report
        a.clock()
        self._note(a, status=a.status, report=a.report, began=a.began, ended=a.ended)
        self._tell_later(self.sessions[a.parent], a)  # ty: ignore[invalid-argument-type]

    def _outputs_gone(self, s: Session) -> None:
        """What is open in its pane of a job, also of one of its agents, goes on no more."""
        for b in [*s.blocks.values()]:
            out = Path(b.get("follows") or "").parent
            if "pane" in b and out.name == "out" and out.parent.parent == self.home / "s":
                self._pin(s, {**b, "state": "gone"})

    def _clear(self, s: Session) -> None:
        """A conversation of the user in which nobody has done anything leaves no folder."""
        if not (
            s.parent or s.host or self._touched(s) or any(b["kind"] != "notice" for b in s.blocks.values())
        ):
            shutil.rmtree(s.dir, ignore_errors=True)

    def _release(self, s: Session) -> bool:
        """Forget a session, unless another one has its place by now."""
        if mine := self.sessions.get(s.name) is s:
            del self.sessions[s.name]
        if s.lock is not None:
            os.close(s.lock)
            s.lock = None
        return mine

    def spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(t)

        def ended(t: asyncio.Task) -> None:
            self.tasks.discard(t)
            if not t.cancelled() and t.exception():
                e = t.exception()
                self.log("the supervisor failed", e)

        t.add_done_callback(ended)
        return t

    def log(self, text: str, fault: BaseException | str | None = None) -> None:
        """A line in lane.log; with a fault, an exception or a traceback as text, also that."""
        if isinstance(fault, BaseException):
            fault = "".join(traceback.format_exception(fault))
        if fault:
            self.look_at_files()
        with contextlib.suppress(OSError), self.file(self.home / "s" / "lane.log") as f:
            f.write(f"{time.strftime('%F %T')} {text}\n" + textwrap.indent(fault or "", "    "))

    def look_at_files(self) -> None:
        """Say once that lane was updated while it runs."""
        if not self.updated and version.replaced():
            self.updated = True
            self.log("lane was updated; what runs here goes on as it was")
            self.tell_clients("updated")

    def file(self, path: Path, mode: str = "a") -> IO[Any]:
        """Open a file in .lane, where agents write too: see open_own."""
        self._make(path.parent)
        return open_own(path, mode, self.real)

    def _replace(self, path: Path, text: bytes) -> None:
        """Write a whole file in .lane. What was there stays until all of the new one is on the disk, also if that is full or lane is killed.
        A link that an agent has put there is replaced, not followed."""
        new = path.with_name(f"{path.name}.new")
        with self.file(new, "w") as f:
            if os.write(f.fileno(), text) < len(text):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        os.replace(new, path)

    def _make(self, folder: Path) -> None:
        """Make a folder in .lane, but not the project: if that was moved or deleted, nothing goes on in its place."""
        if why := box.gone(self.root, self.home):
            raise FileNotFoundError(errno.ENOENT, why)
        folder.mkdir(parents=True, exist_ok=True)

    # -- sessions ------------------------------------------------------------------------------------------
    def _session(self, key: str | None) -> Session | None:
        """An open conversation by its name, or by its folder."""
        return self.sessions.get(key) or next((s for s in self.sessions.values() if s.dir.name == key), None)

    def _at(self, key: str) -> Path:
        """The folder of a conversation, open or not, by its name or that of the folder."""
        return s.dir if (s := self._session(key)) else self.talks.path(key)

    def _called(self, folder: str | None) -> str | None:
        """The name of the conversation in this folder now."""
        its = self.talks.all().get(folder or "")
        return its and its["name"]

    def _free(self, base: str, ever: bool = False) -> str:
        """This name, or with a number if a listed conversation has it. ever: if any has had it. None is called "all", which means all of them, "user" or "lane"."""
        has = {*NOBODY, *map(str.lower, self.sessions)}
        for folder, c in self.talks.all().items():  # a folder means what is in it, so none is called like one
            has |= {folder.lower(), *([c["name"].lower()] if ever or c["listed"] else [])}
        return next(
            n for i in itertools.count(1) if (n := f"{base}-{i}" if i > 1 else base).lower() not in has
        )

    def _begin(self, name: str, up: Session | None, ever: bool) -> tuple[str, str, int]:
        """(name, folder, lock) for a new conversation."""
        if why := box.gone(self.root, self.home):
            raise FileNotFoundError(errno.ENOENT, why)
        name = self._free(name, ever)
        folder = self.talks.make(name, up.dir.name if up else None, listed=False)
        lock = _lock(self.home / "s" / folder)
        assert lock is not None  # nobody else knows of it
        return name, folder, lock

    def _go_on(self, key: str) -> tuple[str, str, int]:
        """(name, folder, lock) of a conversation that goes on. If its name is taken by now, it has another one."""
        if s := self._session(key):
            its = self.top(s)
            raise RuntimeError(
                f"the conversation {s.name} is open in "
                + (
                    "another program"
                    if its.host
                    else "an editor; go on with it there, or close it"
                    if its.editor
                    else "`lane`; go on with it there, or close it there"
                )
            )
        if not (folder := self.talks.find(key)):
            raise LookupError(f"there is no conversation {key!r}")
        its = self.talks.all()[folder]
        others = {c["name"].lower() for f, c in self.talks.all().items() if c["listed"] and f != folder}
        taken = its["name"].lower() in others.union(map(str.lower, self.sessions))
        if (lock := _lock(self.home / "s" / folder)) is None:
            raise RuntimeError(f"the conversation {its['name']} is open in another program")
        return self._free(its["name"]) if taken else its["name"], folder, lock

    def new(
        self,
        name: str = "main",
        task: str | None = None,
        parent: str | None = None,
        root: Path | str | None = None,
        resume: bool = False,
        host: Client | None = None,
        editor: bool = False,
        asked: bool = True,
        asleep: bool = False,
        **conf: Any,
    ) -> Session:
        """Create an agent and start it when there is room. asked: the model and level of the command line are meant for it. asleep: a conversation
        that is only listed, until somebody writes in it."""
        from lane.providers import level

        if conf.get("thinking"):
            level({}, conf["thinking"])  # says so if there is no such level
        up = self._session(conf.get("like") or parent)
        if root and self.boxed:
            root = box.inside(root, self.root, "folder")
        for k in ("lib", "fork"):  # the new session copies them itself, in its own sandbox
            if conf.get(k):
                box.inside(
                    conf[k], self.real / "s" / self._at(conf.get("like") or parent or conf["source"]).name, k
                )
        name, folder, lock = (
            self._go_on(name)
            if resume
            else self._begin(box.plain(name), self.sessions.get(parent), bool(parent or host))
        )
        s = Session(self, name, folder, root or self.root, parent, task, **conf)
        s.lock, s.host, s.editor = lock, host, editor
        model, thinking, gone = self._last(folder) if resume else (None, None, conf.get("gone"))
        if up:
            s.model = model or conf.get("model") or up.model
            s.thinking = thinking or conf.get("thinking") or up.thinking
        else:  # what the command line says counts more than what the conversation had
            my_model, my_level = self.default_model(), self.settings.get("defaultThinkingLevel")
            said = conf.get("model") or asked and self.given.get("defaultModel") and my_model
            s.model = said or model or my_model
            self._gone(s, None if said else gone)
            s.thinking = (
                conf.get("thinking")
                or asked
                and self.given.get("defaultThinkingLevel")
                and my_level
                or thinking
                or my_level
            )
        if resume and self._begun(folder):
            s.begun, s.spoken, s.away = True, self._begun(folder, "user"), BEFORE
        if resume and parent:
            s.closing, s.pending = "asleep", [] if s.spoken else s.pending
        elif asleep:
            s.closing, s.status = "asleep", "idle"
        s.model = self._whole(s.model)
        if resume and (kept := self._state(folder)):
            s.files["state.json"], s.used, s.ids = kept, kept["used"], kept["ids"] or folder
            if parent:  # until it gets a message nothing starts a turn of it, as in any new process
                s.stopped, s.halt = kept["stopped"], bool(kept["stopped"])
        if resume and not host:  # a program begins anew
            s.seen = kept["seen"] if kept else time.time()
            if kept and kept["ended"]:
                s.began, s.ended = kept["began"], kept["ended"]
            if kept and kept["failed"] is not None:
                s.failed, s.trouble = kept["failed"], kept["trouble"]
        rows, paid = self._rows(folder, "blocks.jsonl") if resume else [], {}
        s.blocks = past.blocks(rows)[0]
        s.blocks |= self._read_pane(folder) if resume else {}
        self._outputs_gone(s)
        for n, r in enumerate(rows):
            i = r.get("id")
            # a copy did not pay for what it copied
            if r.get("of") == s.ids or str(i).startswith(f"{s.ids}-"):
                if isinstance(u := r.get("usage"), dict):
                    paid[i or n] = (
                        u,
                        r.get("run") == self.run_id or str(i).startswith(f"{s.ids}-{self.run_id}."),
                    )
                    if i in s.blocks:
                        s.last(u)
                elif i in s.blocks and isinstance(r.get("context"), int):  # it was shortened
                    s.context = r["context"]
        for u, now in paid.values():
            for k in s.earlier:
                s.earlier[k] += u.get(k) or 0
            s.old += 0 if now else u.get("cost") or 0
        for b in s.blocks.values():
            if b.get("kind") == "picture":
                b["path"] = str(self._image(b["path"]))
        self.sessions[name] = s
        self._remember(folder, name=name)
        for x in self.sessions.values():
            x.was = [n for n in x.was if n != name]  # from now on that means this one
        sent = self._on_its_way(s) if resume else []
        if resume:
            self._take_up(s)
        for b in [b for b in s.blocks.values() if b.get("unsaved")]:
            s.away = (
                s.away
                and f"{s.away}; the end of the conversation before that could not be saved, so you do not have it"
            )
            self.block(
                s,
                {
                    "id": b["id"],
                    "unsaved": False,
                    "text": f"the conversation could not be saved: {b['unsaved']}. The agent may not know what follows",
                },
            )
        if not s.closing:
            self._say_anew(s)
        if not resume:  # what a closed one of this name has shown
            self.ui = {k: v for k, v in self.ui.items() if not k.startswith(f"{name}:")}
        if resume:
            self._keep_again(s, sent)
        for a in self._started(folder).values() if resume else ():
            # deleted, or open elsewhere
            with contextlib.suppress(LookupError, OSError, RuntimeError, TypeError, ValueError):
                self._bring_back(s, a)
        self._fill()
        self.changed(s)
        return s

    def _say(self, s: Session, text: str, **more: str) -> None:
        """A notice, unless that is what stands there last: each message to an agent that cannot start tries again."""
        if next(reversed(s.blocks.values()), {}).get("text") != text:
            self.notice(s, text, **more)

    def _say_anew(self, s: Session) -> None:
        """Before a conversation goes on: that its variables are gone, if its last process had any."""
        if s.away and (s.lost or not s.parent and self._ran(s)):
            self._anew(s)

    def _ran(self, s: Session) -> bool:
        """Has the last process of a conversation run any Python?"""
        with contextlib.suppress(OSError), self.file(s.dir / "cells.jsonl", "r") as f:
            return [line.strip() for line in f][-1:] not in ([], ['"# a new process"'])  # cells.NEW
        return False

    def _anew(self, s: Session, why: str = "") -> None:
        """Tell the user that a conversation goes on in a new process: once, as long as nothing happens in between."""
        last = next((b for b in reversed(s.blocks.values()) if "pane" not in b), {})
        lost = f" Ended with the old one: {', '.join(s.lost)}." if s.lost else ""
        self.block(
            s,
            {
                **({"id": last["id"]} if last.get("anew") else {}),
                "kind": "notice",
                "anew": True,
                "text": (f"session restarted: {why}. " if why else "")
                + f"The Python process of {s.name} is a new one: files are as they are, but variables, functions and timers from before are gone.{lost} The agent is told.",
            },
        )

    def _yours(self) -> list[Session]:
        """The conversations of the user, without those of an editor or a program."""
        return [s for s in self.sessions.values() if not (s.parent or s.host or s.editor)]

    def _touched(self, s: Session) -> float:
        """When the user did something last in this conversation or with an agent of it; 0: never."""
        # they may have gone back to before all they had said
        return max(
            (
                b.get("time") or 0
                for x in self.family(s)
                for b in (*x.blocks.values(), *x.unread)
                if _by_user(b)
            ),
            default=0,
        ) or int(s.spoken)

    @staticmethod
    def at_it(s: Session) -> bool:
        """Would something of its work be cut off if it ended now?"""
        return s.closing != "asleep" and (
            s.status == "working" or bool(s.timers or s.calls_for and not s.halt)
        )

    def _counts(self, s: Session) -> bool:
        """Is this a conversation of the user, or an agent of one, in which they have done something?"""
        return self.top(s) in self._yours() and self._touched(self.top(s)) > 0

    def anybody(self, but: Client | None = None) -> bool:
        """Is a window, an editor or a program there? The list of `lanes` only looks."""
        return bool(self.holders) or any(c is not but and not c.tells for c in self.clients)

    def in_use(self, s: Session) -> bool:
        """Does lane stay for it, also without a window? For what the user has said something in, until they end it."""
        return (
            s.closing != "asleep"
            and self._counts(s)
            or s.status in ("working", "starting")
            or bool(s.jobs or s.timers)
        )

    def _latest(self) -> Session | None:
        """The conversation that the user had on the screen last, also with one of its agents; if they did nothing there, the one in which they did something last."""
        return max(
            reversed(self._yours()),
            key=lambda s: (s.name == self.seen and self._touched(s) > 0, self._touched(s)),
            default=None,
        )

    def on_screen(self) -> str | None:
        """Its name, for a window that opens: this one also if nothing has been done in it yet."""
        s = self.sessions.get(self.seen)
        s = s if s in self._yours() else self._latest()
        return s.name if s and s.closing != "closed" else None  # else it is just ending with its window

    @contextlib.contextmanager
    def _as_one(self) -> Generator[None]:
        """Several conversations open or end, and the list is written when all have: who kills lane meanwhile loses none."""
        self.moving.append(False)
        try:
            yield
        finally:
            if self.moving.pop():
                self._note_open()

    def _note_open(self) -> None:
        """Write down which conversations the user has open. One in which they have done nothing yet is left out."""
        if self.moving:
            self.moving = [True] * len(self.moving)
            return
        self.private or config.sandbox(self.root, self.asked_for())
        its = {s.dir.name: (s, when) for s in self._yours() if (when := self._touched(s))}
        with contextlib.suppress(OSError):
            for f, (s, when) in its.items():
                if not (was := self.talks.all().get(f)):
                    continue
                first = was["first"] or next(
                    (str(b.get("text") or "")[:200] for b in s.blocks.values() if _by_user(b)), ""
                )
                self.talks.note(f, listed=True, deleted=False, used=max(when, was["used"]), first=first)
            if its:
                self.talks.show(self._latest().dir.name)

    def _remember(self, folder: str, **fields: Any) -> None:
        """Write down something of a conversation. If there is no room, it goes on all the same."""
        with contextlib.suppress(OSError):
            self.talks.note(folder, **fields)

    def reopen(self, wake: bool = True) -> str | None:
        """Open the conversations that are listed and not open here yet: all of them sleep but, with `wake`, the one that was on the screen last.
        Returns the name of the one to go on with; with `wake` that is a new one if there is none."""
        all_, last = self.talks.all(), self.talks.last()
        if self.talks.damaged:
            self.notes.append(
                "the list of your conversations is damaged: the history (ctrl+r, tab) has all of them, and the file is kept as .lane/s/conversations.json.damaged"
            )
        with contextlib.suppress(OSError), self.talks.change():  # the format stands there from now on
            pass
        for s in self.sessions.values():
            if all_.get(s.dir.name, {}).get("listed"):  # an editor has opened it
                s.editor = False
        if handed := self._whole_of(self.home / "s" / HANDED):
            self.spent, self.taken = self.spent + handed.get("spent", 0), handed.get("sessions", {})
        names = sorted(
            (f for f, c in all_.items() if c["listed"]), key=lambda f: (f == last, all_[f]["used"])
        )
        with self._as_one():
            for f in [f for f in names if not self._session(f)]:
                try:
                    wakes = wake and f == last and f not in self.taken
                    self.new(f, resume=True, asked=wakes, asleep=not wakes)
                except Exception as e:  # open in another program, or damaged: the others open all the same
                    self.notes.append(f"the conversation {all_[f]['name']} is not open again: {e}")
            if last and (s := self._session(last)):  # before this is written down again
                self.seen = s.name
            for f, its in self.taken.items():
                if s := self._session(f):
                    try:
                        self._take_over(s, its)
                    except (
                        Exception
                    ) as e:  # another version wrote it: lane starts all the same, and it sleeps
                        self.notes.append(
                            f"{s.name} does not go on with what it did: {type(e).__name__}: {e}"
                        )
        self.taken = {}
        with contextlib.suppress(OSError):
            (self.home / "s" / HANDED).unlink()
        if wake and not self._yours():
            self.new()
        return s.name if (s := self._latest()) else None

    def asked_for(self) -> str | None:
        """The sandbox that the command line has asked for, now or, with -c, before; None also for `off`: then the settings count."""
        return kind if (kind := self.given.get("sandbox")) != "off" else None

    def _rows(self, name: str, file: str) -> list[Any]:
        """The lines of a file of any conversation, also those that could not be written yet."""
        s, out = self._session(name), []
        late = list(s.unsaved.get(file, ())) if s else ()
        if (path := self._at(name) / file).exists():
            with self.file(path, "r") as f:
                out = list(past.rows(f))
        return [*out, *past.rows(late)]

    def _begun(self, name: str, *roles: str) -> bool:
        """Has a conversation any messages, or any of these roles?"""
        with contextlib.suppress(OSError), self.file(self._at(name) / "messages.jsonl", "r") as f:
            return any(
                "reset" in m or (m.get("role") in roles if roles else "role" in m) for m in past.rows(f)
            )
        return False

    def _ever(self, name: str) -> dict[str, BlockInfo]:
        """All blocks that a conversation ever had."""
        return past.blocks(self._rows(name, "blocks.jsonl"))[1]

    def _past(self, name: str, at: str | None) -> tuple[list[LogRow], list[LogRow], str]:
        return past.upto(self._rows(name, "messages.jsonl"), self._rows(name, "blocks.jsonl"), at)

    def rename(self, s: Session, name: str) -> str:
        """Another name for `s`. Its folder stays as it is, and so does all that is written down, which speaks of folders."""
        new, old, top = box.plain(name), s.name, self.top(s)
        if new == "agent" != name.strip().lower():  # what is left of a text without a letter
            raise ValueError(f"{name!r} is no name: it takes letters, digits, - and _")
        if means := NOBODY.get(new.lower()):
            raise ValueError(f"no agent can be called {new}: that means {means}")
        if new == old:
            raise ValueError(f"{old} has this name already")
        if top.host or top.editor or any(c.editor and c.id in top.windows for c in self.clients):
            raise RuntimeError(
                f"{old} is open in {'a program' if top.host else 'an editor'}, which knows it by this name"
            )
        if top.closing not in (None, "asleep"):
            raise RuntimeError(f"{old} is being closed")
        if new in self.sessions or self._free(new) != new:
            raise RuntimeError(f"the name {new} is taken")
        try:
            self.talks.note(s.dir.name, name=new)
        except OSError as e:
            raise RuntimeError(f"{old} cannot be called {new}: {e.strerror}") from None
        put = lambda x: new if x == old else x
        self.sessions = {put(n): x for n, x in self.sessions.items()}
        s.name, s.was = new, [n for n in (*s.was, old) if n != new]
        for x in self.sessions.values():
            x.parent, x.was = put(x.parent), [n for n in x.was if n != new]
            for p in x.pending:
                p.kw |= {k: put(p.kw[k]) for k in ("sender", "name") if k in p.kw}
            self._note_pending(x)
        for a in self.asks.values():
            a["session"], a["maybe"] = put(a["session"]), [*map(put, a["maybe"])]
        for c in self.clients:
            c.shows = put(c.shows)
        for names in self.mcp.holders.values() if self.mcp else ():
            if old in names:
                names.symmetric_difference_update((old, new))
        self.seen = put(self.seen)
        self.ui = {
            re.sub(rf"\A{old}:", f"{new}:", k): v
            for k, v in self.ui.items()
            if k not in (f"{old}:commands:{old}", f"{old}:words:{old}")
        }
        self.changed(s)  # first, as they learn the name from it
        for x in self.family(s)[1:]:
            if x.parent == new:
                self.changed(x)
        self._commands(s)
        for x in self.known_to(s):
            x.send("renamed", old=old, new=new)
            if card := next(
                (b for b in reversed(x.blocks.values()) if b.get("kind") == "agent" and b.get("name") == old),
                None,
            ):
                self.block(x, {"id": card["id"], "name": new})
        if up := self.sessions.get(s.parent):
            self._tell_name(up, s, old, RENAMED)
        self._tell_name(s, s, old, past.NAMED)
        return new

    def _tell_name(self, to: Session, s: Session, old: str, text: str) -> None:
        """`to` reads once with its next message that `s` has another name, and nothing if it has the old one again by then."""
        if not (to.begun or to.writer):  # it reads its name when it begins
            return
        for p in [p for p in to.pending if p.same and p.same[0] is s]:
            old = p.same[1]
            self._take(to, p)
        if s.name != old:
            self.tell_agent(
                to,
                text.format(old=old, new=s.name),
                about="name()" if to is s else "hold()",
                same=(s, old),
            )
        self._note_now(to)

    def request(self, s: Session, op: str, **kw: Any) -> asyncio.Future:
        """Ask a session to do something for the user. Returns a future, which has what came of it when it is done."""
        self.n += 1
        self.reach(s, op, id=self.n, **kw)
        fut = s.asked[self.n] = asyncio.get_running_loop().create_future()
        return fut

    def on_done(self, s: Session, m: Request) -> None:
        if fut := s.asked.pop(m.pop("id"), None):
            fut.set_exception(RuntimeError(m["error"])) if m.get("error") else fut.set_result(m)

    async def on_back(self, s: Session, m: Request) -> dict[str, Any]:
        """The turn of `s` has ended, and it takes the conversation as it was at a block. What is cut stays in the files."""
        order, at = list(s.blocks), m["block"]
        before = set(order)
        said, rows, text = await asyncio.to_thread(self._past, s.name, at)
        # the rows do not have what was not through by then, such as a cell
        above = set(order[: order.index(at)]) if at in before else ()
        stay = {
            i
            for i, b in s.blocks.items()
            if i not in before or "pane" in b or i in above and b.get("kind") != "user"
        }
        new = past.begun(past.blocks(rows)[0] | {i: b for i, b in s.blocks.items() if i in stay})
        cut = {i: b for i, b in s.blocks.items() if i not in new}
        last, since = past.since(await asyncio.to_thread(self._ever, s.name), new)
        self.write(s, "blocks.jsonl", {"reset": list(new)})
        s.blocks, s.cut = new, (s.cut | set(cut)) - set(new)
        self.tell_clients("blocks", session=s.name, blocks=list(new.values()))
        return {
            "messages": past.messages(said),
            "last": last or 0,
            "since": since or time.time(),
            "text": text,
            "cut": list(s.cut),
        }

    async def fork(self, old: str, at: str | None = None, aside: str = "") -> tuple[Session, str]:
        """(another agent of the user, text): it has the conversation `old`, open or not, as it was at a block. That one is not touched.
        aside: a question for it. It gets the conversation only, no variables: an agent that works need not stop for that."""
        s, folder = self._session(old), self._at(old)
        runs = self._runs(s, at) if s else []
        said, rows, text = await asyncio.to_thread(self._past, old, at)
        if not said:
            raise LookupError(f"there is no conversation {old!r}")
        kept, there = past.blocks(rows)
        since = past.since(await asyncio.to_thread(self._ever, old), kept)[1] if at else None
        rows += [b for b in runs if b["id"] not in there]
        has = (
            await self.request(s, "fork")
            if s and not aside
            else {"lib": str(folder / "lib"), "fork": str(folder)}
        )
        model, thinking, gone = (s.model, s.thinking, None) if s else self._last(old)
        name = s.name if s else self.talks.all()[folder.name]["name"]
        base = re.sub(r"-\d+$", "", name)  # main of main-2, but lr-3 is a name of its own
        a = self.new(
            "btw" if aside else base if self.talks.find(base) else name,
            root=s and s.root,  # ty: ignore[invalid-argument-type]
            source=folder.name,
            aside=bool(aside),
            runs=bool(runs),
            since=since,
            lib=has["lib"],
            fork=has["fork"],
            model=model,
            thinking=thinking,
            gone=gone,
        )
        # its process starts after this
        for name, lines in (("messages.jsonl", said), ("blocks.jsonl", rows)):
            with self.file(a.dir / name, "w") as f:
                f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in lines)
        a.blocks = past.blocks(rows)[0]
        if self._counts(a):
            self._note_open()
        for b in await asyncio.to_thread(self._copy_shown, folder, a):
            self._pin(a, b)
        self.tell_clients("blocks", session=a.name, blocks=list(a.blocks.values()))
        return a, text

    def _runs(self, s: Session, at: str | None) -> list[BlockInfo]:
        """The calls of the answer `at`, or of the last one, that still run, for a copy: they are not on disk before they end."""
        last = next(
            (i for i, b in reversed(s.blocks.items()) if b.get("kind") == "text" and "pane" not in b), None
        )
        return [
            {**b, "state": "failed", "output": past.RUNS.format(s.name)}
            for b in s.blocks.values()
            if at in (None, last)
            and b.get("kind") == "tool"
            and b.get("state") == "running"
            and not _by_user(b)
        ]

    def _copy_shown(self, folder: Path, a: Session) -> list[BlockInfo]:
        """Copy the rows of the tables of another conversation. Returns what is in its pane, for that of `a`. It may take long, so it runs in a thread,
        where nothing may write to a conversation."""
        sha, pane = lambda id: hashlib.sha256(id.encode()).hexdigest()[:16], []
        for b in self._read_pane(folder.name).values():
            if b.get("passing"):
                continue
            id = f"{a.ids}-pane-{b['pane']}"
            with contextlib.suppress(OSError):
                if b.get("all"):
                    self._copy_rows(folder, b["all"], a.dir, b2 := f"{sha(id)}.json")
                    b = {**b, "all": b2}
            pane.append({**b, "id": id})
        for b in list(a.blocks.values()):
            if b.get("all") and "pane" not in b:
                with contextlib.suppress(OSError):
                    self._copy_rows(folder, b["all"], a.dir, b["all"])
        return pane

    def _copy_rows(self, folder: Path, name: str, to: Path, new: str) -> None:
        with (
            self.file(folder / "tables" / Path(name).name, "r") as f,
            self.file(to / "tables" / Path(new).name, "w") as out,
        ):
            shutil.copyfileobj(f, out)

    def history(self, name: str | None = None) -> list[dict[str, Any]]:
        """What was said in one conversation, or in all of this project, also what was cut."""
        all_, out = self.talks.all(), []
        for f in [self._at(name).name] if name else all_:
            with contextlib.suppress(OSError):
                shown, every = past.blocks(self._rows(f, "blocks.jsonl"))
                said = [
                    {k: b[k] for k in ("id", "kind", "text", "md", "time", "state") if k in b}
                    | {"cut": i not in shown}
                    for i, b in every.items()
                    if b.get("kind") in ("user", "text")
                ]
                if said:
                    s, c = self._session(f), all_[f]
                    its = {"name": s.name if s else c["name"], "folder": f, "open": bool(s)}
                    out.append({**its, "agent": bool(c["agent_of"]), "blocks": said})
        return out

    def _read(self, name: str, file: str, key: str) -> dict[str, dict[str, Any]]:
        """{key: dict} of a file with one dict per line, of which a later one with the same key replaces fields, and all of them if it has a
        "task": then an agent has begun. "was", of an older lane: it had this name until then. "news": the reports of an agent that it had not been told when
        a lane before this one ended, which wrote down here if it was "told"."""
        out: dict[str, dict[str, Any]] = {}
        for x in self._rows(name, file):
            with contextlib.suppress(TypeError, KeyError):  # the agent could have written there
                if x.get("moved"):  # it has another parent now
                    del out[x[key]]
                    continue
                if "task" in x:
                    out.pop(x[key], None)
                if "told" in x:
                    x["news"] = (
                        []
                        if x["told"]
                        else [
                            *out[x[key]].get("news", []),
                            {"status": x["status"], "report": x["report"]},
                        ]
                    )
                out[x[key]] = {**(x.get("was") and out.pop(x["was"], None) or out.get(x[key], {})), **x}
        return out

    def _started(self, name: str) -> dict[str, dict[str, Any]]:
        """{folder: dict} of the agents that this one has started, as _note() has written them down."""
        return {
            f: {**x, "folder": f}
            for f, x in self._read(name, "agents.jsonl", "name").items()
            if f in self.talks.all()
        }

    def _read_pane(self, name: str) -> dict[str, BlockInfo]:
        """{id: block} of what is in the pane, in the order in which it came there."""
        out: dict[str, Any] = {
            k: b
            for f in sorted((self._at(name) / "pane").glob("*.json"))
            for k, b in self._read(name, f"pane/{f.name}", "id").items()
        }
        return dict(
            sorted(
                out.items(),
                key=lambda kb: kb[1]["time"] if isinstance(kb[1].get("time"), (int, float)) else 0,
            )
        )

    def _bring_back(self, s: Session, old: dict[str, Any]) -> None:
        """An agent that `s` had when lane ended, but none that was closed. It sleeps until it gets a message; `s` reads with its next step what
        it was not told yet."""
        if old.get("closed"):
            return
        # a lane before this one may not have said it
        its = self.home / "s" / old["like"] if old.get("like") else s.dir
        # copies are made if it had not begun
        conf: dict[str, Any] = {
            "lib": str(its / "lib"),
            **{k: old.get(k) for k in ("tags", "model", "thinking", "fork", "returns", "turn")},
            "like": old.get("like"),
        }
        if conf["fork"]:
            # the project may have been moved
            conf["fork"] = str(
                its / "fork" / copy.name if (copy := Path(conf["fork"])).parent.name == "fork" else its
            )
        before = self.talks.all()[old["folder"]].copy()
        root = str(
            Path(self.root, old["root"])
        )  # relative to the project, so that it can be moved and copied
        a = self.new(old["folder"], old["task"], s.name, root, resume=True, **conf)
        a.status, a.report, a.data = old.get("status"), old.get("report"), old.get("data")  # ty: ignore[invalid-assignment]
        if a.name != (was := before["name"]):  # somebody else has its name by now
            a.was.append(was)
            self._tell_name(s, a, was, RENAMED)
        times = [t for t in (*(b.get("time") for b in a.blocks.values()), a.left) if t]
        a.began, a.ended = (
            (old.get("began"), old["ended"])
            if old.get("ended")
            else (min(times), max(times))
            if times
            else (None, None)
        )
        if news := old.get("news"):  # from now on they are in unread.json
            for x in news:
                self._tell_later(s, a, **x)
            self._note(a, told=True)
        if a.status in ("done", "failed", "stopped"):
            a.reported = a.status
        elif a.stopped:  # it goes on where it was held, and reports then
            a.status = "paused"
        elif old["folder"] in self.taken:
            a.status = self.taken[old["folder"]]["status"]
        else:
            self._cut_off(a)
        self.changed(a)

    def _tell_later(self, s: Session, a: Session, **report: str) -> None:
        """`s` reads with its next step how its agent stands. That starts neither a turn nor its process."""
        news = {**self._news(a), **report}
        s.keep("agent", news["report"], by_user=True, **news)
        s.send("agent", **s.pending[-1].kw)
        self._note_pending(s)

    def _note(self, a: Session, **fields: Any) -> None:
        """Keep how an agent stands with the conversation of the one that started it, for _bring_back(). Its folder stands for it, as names change."""
        if a.parent in self.sessions:
            self.write(self.sessions[a.parent], "agents.jsonl", {"name": a.dir.name, **fields})

    def _keep_state(self, s: Session) -> None:
        """Write down in state.json how a conversation stands, whenever that has changed: the clients hear of each change, and so it passes here.
        Until something was said or chosen in it there is nothing to keep: it goes on with the default of then."""
        if (
            "state.json" not in s.files
            and not (s.begun or s.parent or s.conf.get("source"))
            and (s.model, s.thinking)
            == (self._whole(self.default_model()), self.settings.get("defaultThinkingLevel"))
        ):
            return
        its = {
            "model": s.model,
            "thinking": s.thinking,
            "used": s.used,
            "began": s.began,
            "ended": s.ended,
            "seen": s.seen,
            "failed": s.failed,
            "trouble": s.failed and s.trouble,
            "ids": s.ids,
            "stopped": s.stopped,
        }
        self.put(s, "state.json", its)

    def _whole_of(self, path: Path) -> Any:
        """What is in a file that is replaced as a whole, of a conversation or beside them; None: nothing, or it is damaged."""
        with (
            contextlib.suppress(OSError, ValueError, RecursionError),
            self.file(path, "r") as f,
        ):
            return json.load(f)

    def _state(self, name: str) -> dict[str, Any] | None:
        """What _keep_state() has written, or None: there is none, or somebody has damaged it."""
        with contextlib.suppress(ValueError, TypeError, LookupError):
            x = self._whole_of(self._at(name) / "state.json")
            for k in "began", "ended", "seen":
                x[k] = x[k] and float(x[k])
            model, level = x["used"] or (None, None)
            return {
                **x,
                "ids": x.get("ids") and str(x["ids"]),
                "stopped": x.get("stopped") if x.get("stopped") in (True, "paused") else False,
                "used": (model, level) if model else None,
                "failed": None if x["failed"] is None else str(x["failed"]),
            }

    def _last(self, name: str) -> tuple[str | None, str | None, str | None]:
        """The model and level of a conversation, to go on with them; and that model if there is none like it now."""
        from lane.providers.common import LEVELS

        x = self._state(name) or {}
        model, thinking = x.get("model"), x.get("thinking")
        m = self.find_model(model)
        there = m and (self.fake_model or f"{m['provider']}/{m['id']}" == model)
        return model if there else None, thinking if thinking in LEVELS else None, None if there else model

    def _whole(self, model: str | None) -> str | None:
        """Its name with the provider: what "glm" means may change while a conversation runs."""
        m = None if self.fake_model else self.find_model(model)
        return f"{m['provider']}/{m['id']}" if m else model

    def _gone(self, s: Session, model: str | None) -> None:
        """Say that a conversation has another model, as this one is not there any more, or that its own is not there."""
        # a program hears it with its first message
        if s.model and not s.host and not self.find_model(s.model):
            self.tell_person(
                "lane",
                f"{s.name} has no model: {s.model} is not there. /model NAME takes another one, /model NAME! also as the default",
            )
        elif model:
            self.tell_person("lane", f"{s.name} goes on with another model: {model} is not there any more")

    def top(self, s: Session) -> Session:
        """The agent that a person or program started, from which `s` comes."""
        while s.parent in self.sessions:
            s = self.sessions[s.parent]
        return s

    def family(self, s: Session) -> list[Session]:
        """`s` and all agents below it."""
        out = [s]
        for x in out:
            out += [c for c in self.sessions.values() if c.parent == x.name]
        return out

    def base(self, s: Session) -> Path:
        """The project of an agent: its .lane has the libraries, notes, skills and plugins that count for it. Each embedded one can have its own."""
        top = self.top(s)
        return top.root if top.host else self.root

    def trusts(self, base: Path) -> bool:
        """Do the session plugins of this project load? If they did once, they do until lane ends, as your agents write some there."""
        if self.given.get("trusted", True) and config.trusted(base):
            self.clean.add(base)
        return base in self.clean

    def known_to(self, s: Session) -> list[Session]:
        """The agents that `s` may know of. Those of an embedded one are strangers to all others: it may serve somebody else."""
        top = self.top(s)
        return self.family(top) if top.host else [x for x in self.sessions.values() if not self.top(x).host]

    def default_model(self) -> str | None:
        return config.model(self.settings, self.find_model)

    def _fill(self) -> None:
        """Start waiting agents while there is room. Agents you started yourself never wait, nor one in which you run or look for something, and one that has agents at work takes no room."""
        parents = {s.parent for s in self.sessions.values() if s.at_work}
        working = sum(
            1
            for s in self.sessions.values()
            if s.parent and s.at_work and s.status != "waiting" and s.name not in parents
        )
        by_hand = lambda s: s.once or any(p.op in ("bash", "python") for p in s.pending)
        for s in list(self.sessions.values()):
            if (
                s.status == "waiting"
                and not s.closing
                and (
                    not s.parent
                    or by_hand(s)
                    or s.name in parents
                    or (most := self.settings["maxAgents"]) is None
                    or working < most
                )
            ):
                working += 1
                s.status = "starting"
                if s.parent in self.sessions and not s.reported:
                    self.sessions[s.parent].send("agent", name=s.name, status="starting")
                self.launch(s, restarted=s.away)

    def launch(self, s: Session, **kw: Any) -> None:
        s.writer = None  # nothing more goes to a process that has ended
        s.launching = self.spawn_task(self._launch(s, **kw))

    async def _launch(
        self,
        s: Session,
        restarted: str | None = None,
        old: dict[str, Any] | None = None,
    ) -> None:
        """Run the process of an agent until it ends, and start another one if it should not have ended."""
        s.starts.append(time.time())
        # uv may have to make an environment first; set before the watcher can see the process
        s.pong, s.frozen = math.inf, False
        self.n += 1
        try:
            first, now, top, s.settings = not s.begun, s.choice(), self.top(s), self.settings
            conf = {
                "ids": s.ids,
                "run": f"{self.run_id}.{self.n}",
                "root": str(s.root),
                "home": str(self.base(s) / ".lane"),
                "dir": str(s.dir),
                **(
                    {
                        "fork": s.conf.get("fork"),
                        "lib": s.conf.get("lib"),
                        **{k: self._called(s.conf.get(k)) for k in ("source", "like")},
                        "aside": s.conf.get("aside"),
                        "runs": s.conf.get("runs"),
                        "since": s.conf.get("since"),
                        "agents": [c.name for c in self.sessions.values() if c.parent == s.name],
                    }
                    if first
                    else {
                        "restarted": restarted,
                        "lost": s.lost,
                        "ended": s.jobs_ended,
                        "yours": [b for b in self._going(s) if b.get("job")],
                        "unsaved": [x.decode() for x in s.unsaved.get("messages.jsonl", ())],
                        **(old or {}),
                    }
                ),
                "tools": top.conf.get("tools"),
                "instructions": top.conf.get("instructions"),
                "config": {**self.told(), "trusted": self.trusts(self.base(s)), **now["config"]},
                "turn": now["turn"],
                "guards": self.guards(),
            }
            if why := box.gone(s.root, self.base(s) / ".lane"):
                raise RuntimeError(why)
            cmd, s.python, env, fd, conf["site"] = await asyncio.to_thread(self._command, s)
            reader = await self._process(s, cmd, env, fd)
        except (OSError, RuntimeError, ValueError) as e:
            if isinstance(e, OSError) and e.filename not in (None, str(s.root)):
                e = f"{e.strerror}: {e.filename}{self._whose()}"
            self._say(s, f"session {s.name} cannot start: {e}", level="error")
            self._no_answer(s, f"{s.name} cannot start: {e}")
            self._break_off(s, self._going(s))
            return self._status(s, "failed", f"cannot start: {e}")
        proc = s.proc
        # it looks itself whether the agent knows its name
        self._arrived(s, [p.id for p in s.pending if p.kw.get("about") == "name()"])
        # not in the environment, where a long task has no room
        s.send("start", **conf, id=s.name, parent=s.parent, python=s.python, halted=s.halt, goes_on=s.busy)
        if s.settings is not self.settings:  # you have changed some while the process started
            self.tell(s)
        s.send("config", **s.choice())  # and maybe the model
        self._catch_up(s)
        ready = await self._listen(s, reader)
        code, s.frozen = await proc.wait(), False
        self._lost(s)
        ready = ready or getattr(proc, "lost", False)  # then it was not its fault
        if code == 2 and not ready and not s.why and not s.closing and shutil.which("uv") in cmd:
            s.why = 'uv could not set up its Python, for which it needs the network the first time. /restart tries again; "Python of the agents" in /settings can name another one'
        self._killpg(proc)  # ty: ignore[invalid-argument-type]
        self._cancel(s)
        self.on_follow(s, {"of": {}})  # its rules have ended with it
        self._no_answer(s, f"the process of {s.name} has ended before it was done")
        # a command that the user ran goes on
        self._break_off(
            s, [b for b in self._going(s) if s.closing or self.boxed == "closed" or not b.get("job")]
        )
        if s.closing and s.busy and not s.handed:
            self.notice(s, "stopped" if s.closing == "stopped" or s.stopped else CUT_OFF, cut=True)
        if not s.closing:
            await self._ended(s, code, ready)

    def _whose(self) -> str:
        """Behind what is wrong with the Python of an agent: where you have chosen it."""
        return ' ("Python of the agents" in /settings)' if self.settings["python"] else ""

    def _no_answer(self, s: Session, why: str) -> None:
        s.once = [(op, kw) for op, kw in s.once if kw.get("id") not in s.asked]
        for id in list(s.asked):
            self.on_done(s, {"id": id, "error": why})

    async def _process(
        self, s: Session, cmd: list[str], env: dict[str, str], fd: int | None
    ) -> asyncio.StreamReader:
        """Start its Python. s.writer leads to it from now on; returns the reader of what it sends."""
        proc, more = None, [] if fd is None else [fd]
        try:
            with self.file(s.dir / "start.log", "w") as err:
                for way in (self._alone,) if self.boxed else (self._forked, self._alone):
                    # each has pipes of its own: a mother that has died may have left a child, which ends when nobody holds the other end of its
                    its_in, w = os.pipe()
                    r, its_out = os.pipe()
                    try:
                        proc = await way(s, cmd, env, [its_in, its_out, err.fileno()], more)
                    finally:
                        for x in (its_in, its_out, *([] if proc else [r, w])):
                            os.close(x)
                    if proc:
                        break
        finally:
            for x in more:
                os.close(x)
        s.proc, s.variables = proc, False
        if s.closing:  # ended while it was starting
            self._killpg(s.proc)  # ty: ignore[invalid-argument-type]
        loop, reader = asyncio.get_running_loop(), asyncio.StreamReader(limit=2**27)
        out, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(r, "rb", 0)
        )
        self.spawn_task(self._reap(s.proc, out))  # ty: ignore[invalid-argument-type]
        transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, os.fdopen(w, "wb", 0)
        )
        s.writer = asyncio.StreamWriter(transport, protocol, None, loop)
        return reader

    async def _alone(
        self, s: Session, cmd: Sequence[str], env: Mapping[str, str], fds: Sequence[int], more: Sequence[int]
    ) -> asyncio.subprocess.Process:
        """Its process, started on its own."""
        its_in, its_out, err = fds
        return await asyncio.create_subprocess_exec(
            *cmd,
            str(HERE / "core" / "boot.py"),
            env={**env, "LANE_SESSION": json.dumps([its_in, its_out])},
            cwd=self.root if self.boxed else s.root,
            pass_fds=[its_in, its_out, *more],
            stdin=subprocess.DEVNULL,
            stdout=err,
            stderr=err,
            start_new_session=True,
        )

    async def _forked(
        self, s: Session, cmd: list[str], env: dict[str, str], fds: list[int], _: Sequence[int]
    ) -> Child | None:
        """Its process, if another agent with the same Python is running: then they share memory, see mother.py. Else None."""
        if sys.platform == "darwin":  # its libraries do not take it well to be forked
            return None
        # what session.prepare() loads
        files = [HERE / "api.py", *HERE.glob("core/*.py"), *HERE.glob("live/*.py")]
        for p in (s.root, *s.root.parents, self.base(s)):
            # .pth: Python reads them only when it starts
            if any(x.startswith(f"{p}/.venv/") or x == str(p) for x in cmd):
                files += [p / ".venv/pyvenv.cfg", *p.glob(".venv/lib/python*/site-packages/*.pth")]
        # changed files make it another one
        s.kind = hash(json.dumps([cmd, env, [p.stat().st_mtime_ns for p in files if p.exists()]]))
        if not any(
            x.kind == s.kind and x is not s and (x.proc is None or x.proc.returncode is None)
            for x in self.sessions.values()
        ):
            return None
        for kind, task in list(self.mothers.items()):
            if task.done() and (task.exception() or task.result().ended or task.result().hangs):
                self.old_mothers.append(self.mothers.pop(kind))
        if s.kind not in self.mothers:
            log = self.file(self.home / "s" / "mother.log", "w")
            self.mothers[s.kind] = asyncio.create_task(
                Mother.start([*cmd, str(HERE / "core" / "boot.py")], env, self.root, log)
            )
        try:
            return await (await asyncio.shield(self.mothers[s.kind])).fork(fds)
        except OSError as e:
            self.log(f"{s.name} gets a process of its own: {type(e).__name__}: {e}")

    async def _listen(self, s: Session, reader: asyncio.StreamReader) -> bool:
        """Do what its process sends, until that ends. Returns whether it got ready."""
        ready = False
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    self.log(f"{s.name}: a message was too large and was dropped")
                    continue
                if not line:
                    return ready
                try:
                    m = json.loads(line)
                    ready = ready or m["op"] == "ready"
                except (ValueError, TypeError, KeyError, RecursionError):
                    continue
                try:
                    self._from_session(s, m)
                except Exception as e:
                    self.log(f"{s.name}: {m.get('op')}", e)
                    if "rid" in m:
                        s.send("answer", rid=m["rid"], error=f"{type(e).__name__}: {e}")
        finally:
            s.writer.close()

    async def _ended(self, s: Session, code: int, ready: bool) -> None:
        """Its process ended, but not because the agent did. Start another one, unless that makes no sense."""
        why, s.why = s.why or f"it ended with code {code}{'' if ready or s.crash else self._whose()}", None
        asked = why == ASKED
        old = self._ended_with(s)
        # below 0 somebody has killed it
        if not ready and not asked and code >= 0 or sum(t > time.time() - 60 for t in s.starts) > 3:
            s.busy, tail = False, ""
            with contextlib.suppress(OSError), self.file(s.dir / "start.log", "r") as f:
                tail = f.read().strip()
            if self.boxed == "closed" and code == 97:
                why = "a folder that must not change (.git or lane's own Python) was replaced; restart lane"
            what = (
                f"has ended {sum(t > time.time() - 60 for t in s.starts)} times within a minute"
                if ready
                else "does not start"
            )
            self._break_off(s, self._going(s))
            self._say(
                s,
                f"session {s.name} {what}: {why}{'. A message or /restart starts it again' * ready}\n{(s.crash or tail)[-1500:]}".rstrip(),
                level="error",
            )
            last = (s.crash or tail).strip().rpartition("\n")[2]
            s.tries = 0
            return self._status(s, "failed", f"the session {what}: {why}" + (f"\n{last}" if last else ""))
        if s.status == "done" and not asked:  # it has nothing to do now; a message brings it back
            s.closing = "asleep"
            return self._wake(s) if s.calls_for else self.changed(s)
        self._anew(s, why)
        if self.ui.get(f"{s.name}:status"):  # it told of what ran in the old one
            self.on_ui_set(s, {"name": "status", "value": ""})
        s.halt = s.halt or bool(s.stopped)
        # somebody waits for what an agent of another one, or of a program, does
        go_on = bool(s.busy and not s.stopping and s.tries < 3 and (s.parent or s.host or not asked))
        if s.busy and not go_on:
            if s.stopping or asked:
                self.notice(s, "stopped")
                self._status(s, s.halted)
            else:
                self._status(s, "failed", f"its session ended {s.tries + 1} times at the same work: {why}")
        s.tries = s.tries + 1 if go_on else 0
        s.busy, s.stopping, s.status = go_on, False, "starting"
        await self._launch(s, restarted=why, old=old)

    def _ended_with(self, s: Session) -> dict[str, Any]:
        """What has ended with the old process of `s`, for the new one: what its cells had set up, and all jobs but those of the shell."""
        gone = [j for j in s.jobs if j["kind"] != "shell" or self.boxed == "closed"]
        how = {"ended": time.time(), "how": "stopped with the old process"}
        waits = bool(gone or s.made.get("waits"))  # it may be at rest until one of them wakes it
        self._lose(s, [j["name"] for j in gone])
        s.jobs = [j for j in s.jobs if j not in gone]
        s.jobs_ended = [*s.jobs_ended, *({**j, **how} for j in gone)][-20:]
        return {"wake": waits, "ended": s.jobs_ended}

    def _lose(self, s: Session, jobs: Iterable[str]) -> None:
        """These jobs have ended with its process, and so has what its cells had set up: the user and the agent read that when it goes on."""
        s.lost = [*dict.fromkeys([*s.lost, *jobs, *(x for its in s.made.values() for x in its)])]
        s.made, s.timers = {}, 0

    def _going(self, s: Session) -> list[BlockInfo]:
        """The blocks that are not through, with what has come of them."""
        return [{**b} for i, b in s.blocks.items() if i in s.going]

    def _break_off(self, s: Session, blocks: Iterable[BlockInfo], why: str | None = None) -> None:
        """These do not go on. What has come of them stays, on the screen and in the conversation, as after a stop."""
        why = why or {"closed": ENDED, "asleep": "stopped" if s.stopped else ENDED, "stopped": "stopped"}.get(
            s.closing, "its process ended before it had finished"
        )
        for b in blocks:
            # that is all one sees of it
            more = (
                {"text": f"{b.get('text')} not done: its process has ended"} if b["kind"] == "notice" else {}
            )
            if b["kind"] == "tool" and _by_user(b):
                more = {"output": f"{b.get('output') or ''}\n[{why}]".strip()}
                self._tell_ran(s, {**b, **more})
            self.block(s, {**b, "state": "failed" if b["kind"] == "tool" else "done", **more})
            if b["kind"] == "text" and (b.get("md") or b.get("reasoning")):
                more = {"reasoning_content": b["reasoning"]} if b.get("reasoning") else {}
                self.write(
                    s,
                    "messages.jsonl",
                    {"role": "assistant", "content": b.get("md") or "", **more, "blocks": [b["id"]]},
                )

    def _tell_ran(self, s: Session, b: BlockInfo) -> None:
        """The agent hears what the user ran, as its process could not say so any more."""
        if not b.get("quiet"):
            self.tell_agent(
                s,
                f"[the user ran {b['tool']}]\n{next(iter(b['args'].values()))}\n→ {b['output'][-1500:]}",
                about=b["id"],
            )

    def _note_now(self, s: Session) -> None:
        """Keep in now.json what would be missing if lane were killed: whether it works, the blocks that are not through, and the names of its jobs;
        and what it has not read, see _note_pending()."""
        self._note_pending(s)
        now = {
            "busy": s.busy,
            "blocks": self._going(s) if s.going else [],
            "jobs": [
                *s.lost,
                *(j["name"] for j in s.jobs),
                *(x for its in s.made.values() for x in its),
                *self._questions(s),
            ],
            "ended": s.jobs_ended,
            **({"sandbox": self.settings["sandbox"]} if self.boxed else {}),
        }
        self.put(s, "now.json", now)

    def _take_up(self, s: Session) -> None:
        """Go on where now.json says that lane ended."""
        with contextlib.suppress(OSError, ValueError, TypeError, LookupError):  # none, or damaged
            now = s.files["now.json"] = self._whole_of(s.dir / "now.json")
            s.left = (s.dir / "now.json").lstat().st_mtime  # see _watch()
            s.lost, s.jobs_ended = (
                [*map(str, now["jobs"])],
                [j for j in now.get("ended") or () if isinstance(j["ended"], (int, float))],
            )
            its = s.blocks | {b["id"]: b for b in now["blocks"]}
            s.blocks = past.begun(its)
            self._break_off(s, now["blocks"], ENDED)
            if now["busy"]:
                self.notice(s, CUT_OFF, cut=True)
            was, kind = now.get("sandbox", "off"), self.settings["sandbox"]
            kinds = [*config.SETTINGS["sandbox"].choices]
            if not s.parent and kinds.index(was) > kinds.index(kind):
                self.notice(
                    s,
                    f"The sandbox of this conversation was {was}, and is {kind} now; `-c --sandbox {was}` goes on with it",
                )
            self._note_now(s)

    def _lost(self, s: Session) -> None:
        """What a process had been sent and had not in its conversation is with the supervisor alone again. A cell or command that has no block
        yet had not begun; what comes of one that still runs, see _break_off()."""
        s.recalled.clear()
        for p in [p for p in s.pending if p.runs and (p.ran or p.op == "command")]:  # which has no block
            s.pending.remove(p)
            if (b := s.blocks.get(p.ran)) and b["state"] != "running":
                self._tell_ran(s, b)
        for p in s.pending:
            p.runs = False
            if not p.kw.get("window"):
                p.out = p.block = None
                p.read = False

    async def _reap(self, proc: asyncio.subprocess.Process | Child, out: asyncio.ReadTransport) -> None:
        """What a session forked keeps its pipes open; without this nobody would notice that the session is gone."""
        await proc.wait()
        self._killpg(proc)
        await asyncio.sleep(0.1)  # what it still sent is read first
        out.close()  # a daemon with a group of its own lives on

    def _catch_up(self, s: Session) -> None:
        """Tell a new process of an agent about its agents, and what came before it ran or was lost with the last one."""
        late = {p.kw["name"] for p in s.pending if p.op == "agent"}
        self._tell_followed(s)
        mine = [c for c in self.sessions.values() if c.parent == s.name]
        for c in mine:  # first, as it counts its messages from here; a report may have the count of a lane before this one
            s.send("agent", known=True, **self._news(c))
        self._lost(s)
        # in this order; the rest is for flow()
        self._hand(s, [p for p in s.pending if p.op not in SENT or self._due(s, p)])
        for c in mine:
            if c.name in late:  # what it just heard may be old by now
                s.send("agent", known=True, **self._news(c))
        once, s.once = s.once, []
        for op, kw in once:
            s.send(op, **kw)

    def _command(self, s: Session) -> tuple[list[str], str, dict[str, str], int | None, str | None]:
        """(command that starts the session's Python, what that is, its environment, descriptor or None, folder with IPython or None)."""
        if self.boxed == "closed":
            return box.closed(self, s)
        cmd, what = self._python(s.root, self.base(s), box.worktree(self, s))
        secret = self.key_variables()
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in secret and k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "LANE_SESSION")
        }
        if what == SHARED and (home := box.venv_of(self.base(s))):
            env["PYTHONPATH"] = box.own_code(s.root, self.base(s))
            env["PATH"] = f"{home / '.venv/bin'}:{env.get('PATH', os.defpath)}"  # for its shell
        return [*(box.writable(self, s) if self.boxed else []), *cmd], what, env, None, None

    def _python(self, root: Path, base: Path, tree: bool = False) -> tuple[list[str], str]:
        """(command, description) of the Python for a session in `root`. base: its project, of which `root` may be a worktree."""
        if self.given.get("trusted", True) and not config.refused(base) or self.settings["python"]:
            return python_for(root, self.settings, base if tree else None)
        # you were asked and said no: uv would read files of the project, and its Python can be any program
        return [sys.executable], box.NO_TRUST

    def _commands_of(self, s: Session) -> list[tuple[int, dict[str, Any]]]:
        """[(process, shell command that it is of)] of what the session's commands have running, but not what was detached on purpose (setsid)."""
        leaders, out = {}, []
        if self.boxed == "closed":  # there they end with it, and the numbers are not those out here
            return out
        with contextlib.suppress(OSError), self.file(s.dir / "jobs.jsonl", "r") as f:
            for line in f:
                with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
                    rec = json.loads(line)
                    leaders[rec["pid"]] = rec
        for p, leader in procs.of_session(leaders).items() if leaders else ():
            with contextlib.suppress(OSError):
                if procs.ours(p, leader, f"LANE_JOB={s.dir}", leaders[leader].get("born")):
                    out.append((p, leaders[leader]))
        return out

    def beside(self, s: Session) -> list[str]:
        """What would end with its process though no turn runs: its jobs, and what its commands have left. In a turn they may still be at work, which counts as that."""
        names = [j["name"] for j in s.jobs]
        left = {} if s.busy else {rec["pid"]: rec for _, rec in self._commands_of(s)}
        return [*names, *(_script(rec) for rec in left.values() if rec["name"] not in names)]

    def _end_jobs(self, s: Session) -> list[dict[str, Any]]:
        """End what the session's shell commands left behind. Returns these commands."""
        left: dict[int, dict[str, Any]] = {}
        for p, rec in self._commands_of(s):
            with contextlib.suppress(OSError):
                os.kill(p, signal.SIGKILL)
                left[rec["pid"]] = rec
        return list(left.values())

    def _look_at_jobs(self, s: Session) -> None:
        """It has failed, and its commands run on without a process that would see their end. The next one tells the agent."""
        there = {rec["name"] for p, rec in self._commands_of(s) if p == rec["pid"]}
        if over := [j for j in s.jobs if j["name"] not in there]:
            for j in over:
                j |= {"ended": time.time(), "how": "an exit code that is not known"}
                with (
                    contextlib.suppress(OSError, ValueError, IndexError),
                    self.file(s.dir / "out" / Path(j["path"]).with_suffix(".code").name, "r") as f,
                ):
                    code = int(f.read().split()[0])
                    j |= {"ended": os.fstat(f.fileno()).st_mtime, "how": f"exit {code}" if code else ""}
            s.jobs, s.jobs_ended = [j for j in s.jobs if j not in over], [*s.jobs_ended, *over][-20:]
            self._note_now(s)
            self.changed(s)

    @staticmethod
    def _killpg(proc: asyncio.subprocess.Process | Child) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    async def end(self, s: Session, why: str = "stopped") -> None:
        """End an agent's process, and also the agents it started if it does not only go to sleep."""
        s.closing, proc, launching = why, s.proc, s.launching
        # its process has not said so yet
        over = [
            j["name"]
            for j in s.jobs
            if j["kind"] == "shell" and (s.dir / "out" / Path(j["path"]).with_suffix(".code").name).exists()
        ]
        its = [s]
        for x in its:  # also below one that sleeps
            its += [c for c in self.sessions.values() if c.parent == x.name and (x is s or x.closing)]
        below = [c for c in its[1:] if not c.closing and why != "asleep"]
        if why != "asleep":
            self._answer(s, why, None, True)
        for c in below:
            c.closing = why  # so that none starts now
        self._cancel(s)
        if proc and proc.returncode is None:
            s.send("ping")  # which jobs end now?
            if s.handed or not s.send("exit"):  # which would end its shell jobs
                self._killpg(proc)
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                self._killpg(proc)
                await proc.wait()
            self._killpg(proc)
        if launching and launching is not asyncio.current_task():
            await asyncio.wait({launching}, timeout=5)
            if s.closing:
                launching.cancel()  # it may still wait for its process, and a message starts another one
        left = [] if s.handed else self._end_jobs(s)
        # you may have written to one in the meantime
        await asyncio.gather(*(self.end(c, c.closing) for c in below if c.closing))
        for c in below:
            if why == "stopped" == c.closing and c.reported != "stopped":
                self._stopped(c, f"stopped with {s.name}")
        if s.closing:
            names = [
                j["name"]
                for j in s.jobs
                if j["name"] not in over and not (s.handed and j["kind"] == "shell" and self._stays(s))
            ]
            self._lose(s, [*names, *(_script(x) for x in left if x["name"] not in names)])
            s.busy, s.jobs, s.wakes = False, [], 0
            # it had no process when it was ended
            self._break_off(s, [b for b in self._going(s) if not (s.handed and b.get("job"))])
            self._note_now(s)
            if s.at_work or s.status == "paused":
                s.status = "stopped"
            self.changed(s)
        if s.closing == "asleep" and s.calls_for and not s.halt:  # a message came just then
            self._wake(s)
        self._fill()

    async def drop(self, s: Session, why: str = "stopped") -> None:
        """End an agent and those below it, and forget them. The conversation stays on disk, and in the list if only a program has let go of it."""
        with self._until_over(self.family(s)):
            await self._drop(s, why)

    async def _drop(self, s: Session, why: str) -> None:
        used, host = self._counts(s), self.top(s).host
        await (self.stop_agent(s, "by the user", True) if s.parent in self.sessions else self.end(s, why))
        while back := [x for x in self.family(s) if x.running]:  # somebody wrote to one in the meantime
            await asyncio.gather(*(self.end(x, why) for x in back))
        self._note(s, closed=True)
        if not host and why != "closed":
            self._remember(s.dir.name, listed=False)
        for x in reversed(self.family(s)):  # so that nobody takes one below it for a conversation of its own
            self._save(x)
            self._clear(x)
            if self._release(x):
                if self.mcp:
                    self.mcp.give(x.name, {})
                # of a program, which may make thousands; one of yours has it again when you open it again
                if host:
                    self.ui = {k: v for k, v in self.ui.items() if not k.startswith(f"{x.name}:")}
                self.tell_clients("gone", name=x.name, spent=self.cost)
        if used:
            self._note_open()
        self._fill()

    def restart(self, s: Session, why: str = ASKED) -> None:
        if s.proc and s.proc.returncode is None:
            s.why, s.closing, s.starts = why, None, s.starts[-1:]
            self._killpg(s.proc)
        elif s.status != "waiting" and not s.running:  # else it is starting anyway
            s.closing, s.starts, s.busy, s.halt = None, [], False, s.halt or bool(s.stopped)
            if s.begun:
                self._anew(s, why)
            self._status(s, "starting")
            self.launch(s, restarted=why)

    async def _watch(self) -> NoReturn:
        """Ping sessions, show which are frozen and restart those that stay so, let finished agents go to sleep."""
        now = time.monotonic()
        while True:
            await asyncio.sleep(PING)
            self.look_at_files()
            try:
                self.look_at_mcp()
            except Exception as e:  # a damaged file must not end the pings
                self.log("look_at_mcp", e)
            before, now = now, time.monotonic()  # stands still while the computer sleeps
            # if this process itself stood still, their answers are still to be read
            late = now - before - PING
            parents = {s.parent for s in self.sessions.values() if s.at_work}
            for s in list(self.sessions.values()):
                if s.unsaved:
                    self._save(s)
                if s.jobs and not s.running:
                    self._look_at_jobs(s)
                if s.proc is None or s.proc.returncode is not None or s.closing:
                    continue
                # if lane is killed, one sees there how long it has worked
                if s.parent and s.began and not s.ended:
                    with contextlib.suppress(OSError):
                        os.utime(s.dir / "now.json", follow_symlinks=False)
                s.send("ping")
                s.pong += late
                if s.going:  # a reply may have become longer
                    self._note_now(s)
                silent, most = now - s.pong, self.settings["freezeSeconds"]
                if not s.frozen and silent > min(FROZEN, most):
                    s.frozen = True
                    self.changed(s)
                # who has pressed Esc does not wait that long
                if silent > (min(FROZEN, most) if s.stopping else most):
                    s.pong = now
                    self.restart(s, f"it did not answer for {silent:.0f} s, probably a long call into C code")
                elif (
                    s.reported
                    and s.done_at
                    and now - s.done_at > self.settings["idleAgentSeconds"]
                    and not (s.jobs or s.timers or s.follows or s.calls_for or s.asked or s.name in parents)
                ):
                    # what its commands have left would end with it, so it stays; look again when it has rested as long once more
                    s.done_at = now if self.beside(s) else None
                    if s.done_at is None:
                        self.spawn_task(self.end(s, "asleep"))

    def _needed(self, s: Session) -> None:
        """There is something for it to do. It gets a process if it has none: as it sleeps, or was paused before it had one. If one ends just now, see _launch()."""
        if not s.running and (s.closing == "asleep" or s.status in ("paused", "waiting")):
            self._wake(s)

    def _wake(self, s: Session) -> None:
        """Start an agent that has no process."""
        if s.closing:
            s.away = (not s.parent and s.away) or {
                "stopped": "it was stopped",
                "failed": "it had failed",
                "paused": "it was paused",
            }.get(s.status, "it had finished and went to sleep")
            self._say_anew(s)
        s.closing, s.status, s.busy = None, "waiting", False
        self._fill()

    # -- messages from sessions ---------------------------------------------------------------------------------
    def _from_session(self, s: Session, m: Request) -> None:
        op = m.pop("op")
        handler = getattr(self, "on_" + op.replace(".", "_"), None)
        if handler is None:
            raise LookupError(f"unknown request {op}")
        if "rid" not in m:
            handler(s, m)
            return
        rid = m.pop("rid")

        async def answer() -> None:
            mcp_config.caller.set(s)
            try:
                out = handler(s, m)
                out = await out if asyncio.iscoroutine(out) else out
                s.send("answer", rid=rid, **(out or {}))
            except asyncio.CancelledError:
                s.send("answer", rid=rid, error="cancelled")
            except Exception as e:
                s.send("answer", rid=rid, error=str(e) or type(e).__name__, kind=getattr(e, "kind", None))
            finally:
                s.calls.pop(rid, None)

        # cancelled before its first step, so answer() could not say it
        def never_ran(task: asyncio.Task) -> None:
            if task.cancelled():
                s.calls.pop(rid, None)
                s.send(
                    "answer",
                    rid=rid,
                    **(
                        {"message": {"role": "assistant", "content": ""}, "finish": "stopped", "usage": {}}
                        if op == "model"
                        else {"error": "cancelled"}
                    ),
                )

        s.calls[rid] = task = self.spawn_task(answer())
        task.set_name("aside" if m.get("aside") else op)
        task.add_done_callback(never_ran)

    def on_began(self, s: Session, m: Request) -> None:
        """Its Python runs. What it loads now, such as plugins, may take a while."""
        s.pong = time.monotonic() + 60

    def on_ready(self, s: Session, m: Request) -> None:
        s.pong = time.monotonic()
        s.python = f"{m['python']}, {s.python}"
        s.usage.setdefault("cost", 0.0)
        self._drop_copy(
            s.conf.get("like") or s.parent or s.conf.get("source") or "", s.conf.get("fork") or ""
        )
        if s.busy:
            self._status(s, "working")
        else:  # whether an agent has finished shows with its next pong, which knows what it still waits for
            s.status, s.report = s.halted if s.halt else "idle", s.failed or s.report
            s.send("ping")
            if s.parent and s.reported:
                s.status, s.done_at = s.reported, time.monotonic()
            self.changed(s)
            self._fill()
        self.tell_clients("ready", session=s.name)

    def on_crash(self, s: Session, m: Request) -> None:
        s.crash, s.why = ("", m["why"]) if m.get("why") else (m["error"], s.why)
        self.log(f"{s.name} crashed", str(m["error"]))

    def on_fault(self, s: Session, m: Request) -> None:
        self.log(f"{s.name} failed", str(m["text"])[:50_000])

    def guards(self) -> dict[str, list[str]]:
        """{plugin file: the hooks with which it is a guard}, as sessions have last loaded them, also in an earlier lane."""
        try:
            return {
                str(k): [*map(str, v)] for k, v in config.read_json(config.user_dir() / "guards.json").items()
            }
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):  # none yet, or damaged
            return {}

    def on_guards(self, s: Session, m: Request) -> None:
        # for all projects: a plugin of the user is a guard also where it has never loaded
        with contextlib.suppress(OSError, ValueError):
            config.rewrite(
                config.user_dir() / "guards.json",
                lambda text: config.put(text, [str(m["file"])], [*map(str, m["names"])] or None),
                mode=0o600,
            )

    def on_kept(self, s: Session, m: Request) -> None:
        """A hook has kept a message from the agent."""
        if kept := next((p for p in s.pending if p.id == m["id"]), None):
            self._arrived(s, [kept.id])
            self.unread(s, "user", kept.text, kept.id)
            self.tell_clients("dropped", session=s.name)
        s.send("ping")  # its state may be the same as before

    def on_pong(self, s: Session, m: Request) -> None:
        s.pong, thawed, s.frozen = time.monotonic(), s.frozen, False
        if s.done_at and m.get("quiet"):  # you run something in it
            s.done_at = s.pong
        changed = self._picture(s, m) or thawed
        self._note_now(s)
        if s.closing == "stopped":  # what it said last is not its report
            pass
        elif s.failed and s.status == "idle" and s.rests:  # nothing came that would have made it go on
            self._status(s, "failed")
        elif s.parent and s.status in ("idle", "done") and s.rests and not s.reported:
            self._status(s, "idle")
        elif s.status in ("paused", "stopped") and s.halted == "idle" and not s.closing:
            # a command of yours has started something, which will wake it
            self._status(s, "idle", waiting=s.wakes)
        elif changed:
            self.changed(s)
        self.flow(s)

    def _picture(self, s: Session, m: Request) -> bool:
        """What its process says of itself. Returns whether that is news."""
        old, s.waking, s.made = (s.jobs, s.jobs_ended, s.timers, s.wakes, s.heard), m["waking"], m["made"]
        its = {(j["name"], j["since"]): j for j in m["ended"]}
        s.jobs_closed &= {*its}
        ended = [j for k, j in its.items() if k not in s.jobs_closed]
        new = m["jobs"], ended, m["timers"], m["waiting"], m["heard"]
        s.jobs, s.jobs_ended, s.timers, s.wakes, s.heard = new
        return old != new

    def close_job(self, s: Session, name: str) -> None:
        """The user no longer wants to see it in the list. What the agent hears of its end stays as it is."""
        s.jobs_closed |= {(j["name"], j["since"]) for j in s.jobs_ended if j["name"] == name}
        s.jobs_ended = [j for j in s.jobs_ended if j["name"] != name]
        self.changed(s)

    def on_status(self, s: Session, m: Request) -> None:
        self._picture(s, m)
        s.busy = m["status"] == "working"
        s.stopping = False
        s.failed = (m.get("report") or "failed") if m["status"] == "failed" else None
        self._note_now(s)
        s.tries = s.tries if s.busy else 0
        status = s.halted if m["status"] == "stopped" else m["status"]
        # a program hears of it at once, and says itself what comes next
        if s.failed and s.waiting_for and not s.host:
            status = "idle"
        self._status(s, status, m.get("report"), s.wakes)
        self.flow(s)

    def _status(
        self, s: Session, status: str, report: str | None = None, waiting: int = 0, known: bool = False
    ) -> None:
        """known: the agent that started `s` has done this itself, so it needs no message of it."""
        if status == "idle" and s.parent and s.halt and not s.reported:  # who is held has not finished
            status = s.halted
        held = status == "paused" != s.status
        if status != s.status:
            s.since = time.time()
        s.status, s.wakes = status, waiting
        if held and (
            parent := self.sessions.get(s.parent)
        ):  # else it would wait for a report without knowing why none comes
            whom = "the user writes to it" if s.stopped == "paused" else "it gets a message"
            self._told_too(parent, s, "stopped", f"it is paused until {whom}")
        over = status in ("failed", "stopped") or status == "idle" and not s.waiting_for
        if report is not None and status == "idle" or status in ("failed", "stopped"):
            self._answer(s, status, report, over)
        if s.aside and status == "working" and all(q[2].done() for q in s.questions):
            self._again(s)  # what wakes it now is news: what it says to that is a report
        if s.aside:
            over = over and not (status == "idle" and any(self._unread_by(s, q[1]) for q in s.questions))
            s.done_at = time.monotonic() if over else None
            s.stopped = s.stopped and status != "working"
            if over:
                s.aside, s.status = False, s.reported  # ty: ignore[invalid-assignment]
                if not s.alive:  # it could not start, or has died: the next message tries again
                    s.closing = "asleep"
            self.changed(s)
            return self._fill()
        if report is not None:
            s.report = report
            if status == "idle" and not s.failed and report.strip():
                s.answers.append(report)
        if status == "working":
            self._again(s)
            s.done_at, s.stopped = None, False
        # also if a message is on the way: that gets a report of its own
        if s.parent and over and not s.reported:
            return self._finished(s, None if status == "idle" else status, known)
        self.changed(s)
        parent = self.sessions.get(s.parent)
        if parent and status != "idle" and not s.reported:
            parent.send("agent", name=s.name, status=status)
        if status == "paused":
            self._fill()

    def _finished(self, s: Session, status: str | None = None, known: bool = False) -> None:
        # what you ask it yourself needs no form
        if status is None and s.conf.get("returns") is not None and not s.by_user:
            from lane.embed import UNFIT, checker, last_that_fits

            try:
                value = last_that_fits(checker(s.conf["returns"])[1], s.answers)
                s.report = s.data = json.dumps(value, ensure_ascii=False)
                s.unfit = 0
            except ValueError as e:
                s.unfit += 1
                if s.unfit < 3:
                    self._send_message(s, UNFIT.format(e), "lane")
                    return
                status, s.report, s.unfit = "failed", f"its answer does not fit: {e}\n\n{s.report}", 0
        elif status is None and s.answers:
            s.report = "\n\n".join(s.answers)
        s.answers = []
        s.status = s.reported = status or "done"
        s.done_at = time.monotonic()
        s.clock()
        self._note(s, status=s.status, report=s.report, data=s.data, began=s.began, ended=s.ended)
        self.changed(s)
        parent = self.sessions.get(s.parent)
        # what you have stopped, or started yourself after it had reported, does not start a turn of the parent
        by_user, s.by_user = s.by_user, False
        if parent and known:
            parent.send("agent", known=True, **self._news(s))
        elif parent and (
            parent.closing is None or parent.closing == "asleep" and not (parent.halt or by_user)
        ):
            news = self._news(s)
            self.post(parent, "agent", news["report"], by_user=by_user, **news)
        elif parent:
            self._tell_later(parent, s)
        self._fill()

    def _news(self, s: Session) -> dict[str, Any]:
        unread = sum(p.op == "message" and p.kw["sender"] == s.parent for p in s.pending)
        return {
            "name": s.name,
            "status": s.at_work and s.reported or s.status,
            "report": s.report or "",
            "data": s.data,
            "task": (s.task or "")[:200],
            "root": str(s.root),
            "tags": s.conf.get("tags") or [],
            "turn": s.conf.get("turn"),
            "ended": s.ended,
            "sent": s.sent,
            "read": s.sent - unread,
        }

    def post(self, s: Session, op: str, text: str, /, **kw: Any) -> None:
        """Send what must not get lost: kept until `text` is in the conversation, and sent again if the session dies before that."""
        was = s.status
        if op == "agent" and s.aside:
            self._again(s)  # what it says from now on is a report
            if above := self.sessions.get(s.parent):
                above.send("agent", name=s.name, status="working")
        if op not in ("agent", "bash", "python") and not kw.get("window"):
            s.halt = s.stopped = False
        if s.halt and not s.busy and not s.queue and not kw.get("window"):  # there is no work to wait for
            kw["later"] = False
        s.keep(op, text, **kw)
        if op in SENT:
            self.flow(s)  # with what was held back until now
        else:
            s.send(op, **s.pending[-1].kw)
        self._needed(s)
        if op in SENT:
            self._unread(s)
        else:
            self._note_pending(s)
            if s.status != was:
                self.changed(s)

    def _note_pending(self, s: Session) -> None:
        """Keep in unread.json all that is on its way to `s`, whoever has sent it, for a lane that goes on with the conversation. Its task is in
        agents.jsonl. runs: the block of what it runs for the user, "" if there is none yet."""
        now = [
            {**p.kw, "op": p.op, "text": p.text, **({"runs": p.ran or ""} if p.runs else {})}
            for p in s.pending
            if not p.task
        ]
        self.put(s, "unread.json", now)

    def _unread(self, s: Session) -> None:
        """What the user has sent and `s` has not read has changed: on disk, and on the screens."""
        self._note_pending(s)
        if self._counts(s):
            self._note_open()
        self.changed(s)

    def _on_its_way(self, s: Session) -> list[dict[str, Any]]:
        """The rows that _note_pending() has written before lane ended. What is in the conversation was read, whatever they say."""
        out: list[Any] = []
        with contextlib.suppress(TypeError, AttributeError):  # damaged: the agent could have written there
            out += self._whole_of(s.dir / "unread.json") or ()
        out, read = [x for x in out if isinstance(x, dict)], {}
        for m in self._rows(s.dir.name, "messages.jsonl") if out else ():
            read |= m.get("read") or {}
        for x in out:
            if (
                b := read.get(x.get("id"))
            ) and b not in s.blocks:  # lane was killed before the screen had it, too
                self.block(s, {"id": b, "kind": "user", "text": x["text"]})
        return [x for x in out if x.get("id") not in read]

    def _keep_again(self, s: Session, rows: Sequence[dict[str, Any]]) -> None:
        """What was on its way to `s` when lane ended waits until somebody writes to it, as looking at a conversation starts nothing. A command of
        the user that had not begun by then does not run, nor again if nobody knows; and a program or an editor does not wait for what it had sent."""
        if not rows:
            return
        yours = self.top(s) in self._yours()
        del s.files["unread.json"]
        for x in rows:
            with contextlib.suppress(KeyError, TypeError):  # damaged
                op, text = x.pop("op"), str(x.pop("text"))
                if "runs" in x and op == "command":
                    self.block(s, {"id": x["id"], "kind": "notice", "text": f"{text}: {UNSURE}"})
                elif "runs" in x:
                    if not (b := s.blocks.get(x["runs"])):
                        args = {"script" if op == "bash" else "code": text}
                        b = {"id": x["id"], "kind": "tool", "tool": op, "args": args, "by": "user"}
                        self._break_off(s, [{**b, "quiet": x.get("quiet")}], UNSURE)
                    elif not any(p.kw.get("about") == b["id"] for p in s.pending):  # see _take_up()
                        self._tell_ran(s, b)
                elif op == "news":
                    s.keep(op, text, **{**x, "id": x["id"], "wake": False})
                elif op == "agent":
                    s.keep(op, text, **{**x, "name": x["name"], "by_user": True})
                elif op == "message":
                    self.tell_agent(s, past.heard(x["sender"], text, x.get("question")))
                elif op == "user" and yours:
                    s.keep(op, text, **x)
                    s.halt = True
                else:
                    self.unread(s, op, text, x["id"])
        self._unread(s)

    def unread(self, s: Session, op: str, text: str, id: str) -> None:
        """What the user had sent stays in the conversation as something that nobody has read, or that did not run."""
        self.block(
            s,
            {
                "id": id,
                "kind": "user",
                "text": SENT[op] + text,
                "state": "withdrawn",
                **({"by": "user"} if op != "user" else {}),
            },
        )

    def open(self, s: Session) -> list[Sent]:
        """What the user has sent and `s` has not begun to read, so they can still take it back."""
        return [p for p in s.pending if p.op in SENT and not (p.task or p.read)]

    @staticmethod
    def plain(p: Sent) -> bool:
        """Is it a message that can become one with others? What begins with a command would be none any more."""
        return p.op == "user" and p.text[:1] not in ("/", "!", ">")

    def take_back(self, s: Session, its: Sequence[Sent]) -> dict[str, Any]:
        """These, of open(), go back to the user: the text, as they wrote it, and since when they wait."""
        self.recall(s, its)
        s.pending = [p for p in s.pending if p not in its]
        if its:
            self._unread(s)
            self.flow(s)
        return {
            "text": "\n".join(SENT[p.op] + p.text for p in its),
            "time": min((p.time for p in its), default=None),
        }

    def recall(self, s: Session, its: Iterable[Sent]) -> None:
        """The process of `s` is not to read these any more. What it has made of them by now it asks about before it does, see on_read()."""
        its = [p for p in its if p.out]
        for p in its:
            s.recalled |= {p.id, *([p.block["id"]] if p.block else [])}
            p.kw["id"], p.out, p.block = self.id("sent"), None, None
        if its and not any(p.out for p in self.open(s)):  # else those that stay go on waiting there
            s.send("unqueue")

    @staticmethod
    def _due(s: Session, p: Sent) -> bool:
        """Does the process of `s` get this at once, not when the agent has finished or goes on?"""
        return not p.kw.get("later") and not (s.halt and p.op == "user")

    @staticmethod
    def _hand(s: Session, its: Sequence[Sent]) -> None:
        """Give these to the process of `s`. It reads the messages among them together, as it waits for the last one."""
        last = next((p for p in reversed(its) if p.op == "user"), None)
        for p in its:
            sent = s.send(p.op, **p.kw, **({"more": True} if p.op == "user" and p is not last else {}))
            if p.op in SENT:
                p.out = sent

    def flow(self, s: Session) -> None:
        """Hand on what the user has sent: at once, or, what was sent for later, when the agent has finished: all messages up to the next command, or
        that command. Nothing of it to an agent that is held back. A command of the interface goes to a window that shows the conversation."""
        self._hand(s, [p for p in s.queue if self._due(s, p)])
        if (
            s.halt
            or s.busy
            or s.waking
            or s.stopping
            or s.closing
            or s.heard != s.told
            or not s.alive
            or s.status in ("waiting", "starting")
            or any(p.out for p in s.pending)
        ):
            return
        if messages := list(itertools.takewhile(lambda p: p.op == "user", s.queue)):
            return self._hand(s, messages)
        for p in s.queue[:1]:
            if not p.kw.get("window"):
                self._hand(s, [p])
            elif there := [c for c in self.clients if c.shows == s.name and c.answers]:
                p.out = c = p.client if p.client in there else there[0]
                p.read = True
                c.send("ui.do", session=s.name, command=p.text, id=p.id)

    def ran(self, s: Session, test: Callable[[Sent], bool], again: bool = False) -> None:
        """A window has run a command of its own that had waited, or, again=True, shows something else by now."""
        its = [p for p in s.pending if p.kw.get("window") and p.out and test(p)]
        for p in its:
            p.out, p.read = None, False
        self._arrived(s, [p.id for p in its if not again])
        again or self.flow(s)

    def on_read(self, s: Session, m: Request) -> dict[str, list[str]]:
        """It is about to read or run these. Returns which of them were taken back."""
        its = [p for p in s.pending if p.block and p.block["id"] in m["ids"] or p.id in m["ids"]]
        for p in its:
            p.read, p.runs = True, p.op in ("bash", "python", "command")
            s.done_at = s.done_at and time.monotonic()  # it rests from the end of this on
        # a message is read when it is in the conversation
        if any(p.runs for p in its):
            self._unread(s)
        return {"back": [x for x in m["ids"] if x in s.recalled]}

    def on_message(self, s: Session, m: Request) -> None:
        s.begun, s.spoken = True, s.spoken or m["message"].get("role") == "user"
        blocks = m["message"].get("blocks") or ()
        its = [p for p in s.pending if p.block and p.block["id"] in blocks]
        # {id of what it brings: its block}, for a lane that goes on, see _on_its_way()
        read = dict.fromkeys(m.get("news") or ()) | {p.id: p.block["id"] for p in its}
        size = self.write(s, "messages.jsonl", {**m["message"], **({"read": read} if read else {})})
        if "reset" in m["message"]:  # until the provider counts again
            s.context = size // 4
            self.changed(s)
        # it reads there which jobs have ended
        if s.lost and m["message"].get("role") == "user" and past.LOST in str(m["message"].get("content")):
            s.lost = []
            self._note_now(s)
        for p in its:
            # here, where the agent reads it
            (b := p.block.copy()).pop("state", None)
            self.block(s, b)
            parent = self.sessions.get(s.parent)
            if not parent:
                s.halt = False  # what you had said before the stop is answered after it
            elif not p.task:
                self._told_too(parent, s, "wrote to", p.text)
        if read:
            self._arrived(s, read)

    def on_news(self, s: Session, m: Request) -> None:
        """It has something for the agent to read with its next step, or other than before."""
        if p := next((p for p in s.pending if p.op == "news" and p.id == m["id"]), None):
            p.text, p.kw = m["text"], m
        else:
            s.keep("news", m.pop("text"), **m)
        # both at once: what the user ran, and what came of it
        self._arrived(s, [p.id for p in s.pending if p.ran == m["about"]])
        self._note_now(s)

    def on_follow(self, s: Session, m: Request) -> None:
        """It wants to hear of these events of others: {folder of an agent: names}."""
        before, s.follows = s.follows, m["of"]
        for x in self.known_to(s):
            if before.get(x.dir.name) != s.follows.get(x.dir.name):
                self._tell_followed(x)

    def _tell_followed(self, x: Session) -> None:
        names = {e for s in self.sessions.values() for e in s.follows.get(x.dir.name, ())}
        x.send("followed", events=sorted(names))

    def on_event(self, x: Session, m: Request) -> None:
        """Something has happened in an agent that others follow."""
        for s in self.sessions.values():
            names = s.follows.get(x.dir.name, ())
            if any(fnmatch.fnmatchcase(m["event"], e) for e in names) and x in self.known_to(s):
                s.send("event", event=m["event"], of=x.dir.name, fields={**m["fields"], "of": x.name})

    def on_forget(self, s: Session, m: Request) -> None:
        """The agent has looked at these itself, or what the user ran is over or goes on in the background."""
        self._arrived(s, m["ids"])
        self._note_now(s)

    def tell_agent(
        self, s: Session, text: str, about: str = "hold()", same: tuple[Any, ...] | None = None
    ) -> None:
        """`s` reads this with its next step; it starts no turn. same: see Sent."""
        s.keep("news", text, id=self.id(), wake=False, later=False, about=about)
        s.pending[-1].same = same
        s.send("news", **s.pending[-1].kw)
        self._note_pending(s)

    def _take(self, s: Session, p: Sent) -> None:
        """`s` need not read this any more."""
        self._arrived(s, [p.id])
        s.send("forget", ids=[p.id])

    def _told_too(self, parent: Session, s: Session, did: str, text: str) -> None:
        """The agent that started `s` hears what the user has done with it: once, if they have done the same with several of its agents."""
        its = next((p for p in parent.pending if p.same and p.same[1:] == (did, text)), None)
        names = [*dict.fromkeys([*(its.same[0] if its else ()), s.name])]
        if its:
            self._take(parent, its)
        self.tell_agent(
            parent,
            f"[the user {did} your agent{'s' * (len(names) > 1)} {', '.join(names)}: {text}]",
            same=(names, did, text),
        )

    def write(self, s: Session, name: str, row: LogRow | list[Any]) -> int:
        """Append a row to a file of its conversation; one that is no .jsonl has only this row, and until that is written the one before. What cannot
        be written, as on a full disk, stays in s.unsaved until it can: _watch() tries again. Returns the bytes of the row."""
        rows = s.unsaved.setdefault(name, [])
        if not name.endswith(".jsonl"):
            rows.clear()
        rows.append((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        size = len(rows[-1])
        self._save(s)
        return size

    def put(self, s: Session, name: str, now: Any) -> None:
        """Replace a file of its conversation, if that has something else."""
        if name not in s.files or s.files[name] != now:
            s.files[name] = now
            self.write(s, name, now)

    def _save(self, s: Session) -> None:
        """Write what its conversation has new, only whole rows. The user is told once that this does not work, and in the same place when it does again."""
        wrong: str | None = None
        for name, rows in list(s.unsaved.items()):
            try:
                if name.endswith(".jsonl"):
                    with self.file(s.dir / name) as f:
                        while rows:
                            size = os.fstat(f.fileno()).st_size
                            if os.write(f.fileno(), rows[0]) < len(rows[0]):
                                os.ftruncate(f.fileno(), size)
                                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                            del rows[0]
                else:
                    self._replace(s.dir / name, rows[0])
                del s.unsaved[name]
            except OSError as e:
                wrong = e.strerror or str(e)
        if wrong and not s.warned:
            s.warned = self.id(), wrong  # before the block, which has to be written, too
            self.block(
                s,
                {
                    "id": s.warned[0],
                    "kind": "notice",
                    "level": "error",
                    "unsaved": wrong,
                    "text": f"the conversation cannot be saved: {wrong}. What follows is lost if it ends before that works again",
                },
            )
        elif s.warned and not wrong:
            (id, wrong), s.warned = s.warned, None
            self.block(
                s,
                {
                    "id": id,
                    "level": None,
                    "unsaved": False,
                    "text": f"the conversation could not be saved for a while: {wrong}. Now all of it is",
                },
            )
            self._note_open()

    def _arrived(self, s: Session, ids: Iterable[str]) -> None:
        """Forget what is pending with these ids: it is in the conversation, or was dropped."""
        gone = [p for p in s.pending if p.id in ids]
        s.pending = [p for p in s.pending if p not in gone]
        if any(p.op in SENT for p in gone):
            self._unread(s)
        else:
            self._note_pending(s)

    def on_block(self, s: Session, m: Request) -> None:
        b = m["block"]
        sent = b.pop("sent", None)
        for p in s.pending if sent and b.get("by") else ():
            if p.id == sent:
                p.ran = b["id"]
                self._note_pending(s)  # before the block is
        if sent in s.recalled:
            s.recalled.add(b["id"])
        elif (
            b.get("kind") == "user"
            and "text" in b
            and (
                p := next(
                    (p for p in s.pending if p.op == "user" and p.out and not p.block and sent == p.id),
                    None,
                )
            )
        ):
            p.block = b  # it is shown when it is read, see on_message()
        elif b.get("kind") == "user" and b.get("state") in ("withdrawn", "seen"):
            pass  # that is known here; an older copy of live/turn.py also says when it was seen
        else:
            if b.get("kind") == "tool" and b.get("state") in ("done", "failed") and not _by_user(b):
                s.tries = 0  # its work goes on: a process that dies later does not die at the same call
            s.variables |= b.get("kind") == "tool" and b.get("tool") == "python"
            self.block(s, b)

    def block(self, s: Session, b: BlockInfo) -> None:
        """Store what is new in a block, and show all clients the block as it is now."""
        b = valid(b)
        if "id" not in b:
            b["id"] = self.id()
        if b["id"] in s.cut:  # a call that was cut goes on in the background
            return
        if "pane" in b:  # it is replaced as a whole and often: it has a file of its own
            self._pin(s, b)
        else:
            if new := b["id"] not in s.blocks:
                self.n += 1
                b = {"time": int(time.time()), **b, "nr": [int(self.run_id), self.n]}
            b = s.blocks[b["id"]] = {**s.blocks.get(b["id"], {}), **b}
            if b.get("state") != "running":
                b.pop("note", None), b.pop("again", None)
            if new and _by_user(b) and self._counts(s):
                self._note_open()
        if b.get("state") == "running" and "pane" not in b:
            s.going.add(b["id"])
            self._note_now(s)
        elif "pane" not in b:
            self.write(s, "blocks.jsonl", s.blocks[b["id"]])
            if b["id"] in s.going and "state" in b:
                s.going.discard(b["id"])
                self._note_now(s)
        self.tell_clients("block", session=s.name, block=b)

    def close_pane(self, s: Session, id: str) -> None:
        """The user has closed it."""
        if (b := s.blocks.get(id)) and "pane" in b and not b.get("closed"):
            self.block(s, {**b, "closed": True})

    def look(self, c: Client, id: str, passing: bool) -> None:
        """A window shows this, in passing: it closes when the last of these windows leaves it. Or to keep it."""
        if passing:
            self.looking.setdefault(id, set()).add(c)
        else:
            self.looking.pop(id, None)

    def look_away(self, c: Client, *ids: str) -> None:
        """The user has closed these in a window, or that window is gone. What another one shows in passing stays."""
        for id in ids or [x for x, its in self.looking.items() if c in its]:
            its = self.looking.get(id, set())
            its.discard(c)
            for s in self.sessions.values():
                its or self.close_pane(s, id)

    def keep_stand(self, s: Session, id: str, stand: dict[str, Any]) -> None:
        """How the user has zoomed, sorted or searched it, for the next lane; the other windows have it as they like."""
        if (b := s.blocks.get(id)) and "pane" in b:
            b["stand"] = stand
            self._pin(s, b)

    def _pin(self, s: Session, b: BlockInfo) -> None:
        old = s.blocks.get(b["id"]) or {}
        b.setdefault("time", old.get("time") or time.time())
        if "stand" in old:
            b["stand"] = old["stand"]
        if old.get("closed") and "closed" not in b:
            b["closed"] = True  # only something in it has changed; what is shown again says "closed": False
        if not b.pop("asked", False) and b.get("closed") is False:  # the agent shows it
            self.looking.pop(b["id"], None)
        b.pop("passing", None)
        if (its := self.looking.get(b["id"])) is not None:
            b["passing"] = True
            if not its:  # you have left it before it came
                b["closed"] = True
        name = f"pane/{hashlib.sha256(b['id'].encode()).hexdigest()[:16]}.json"
        if b.get("state") == "gone":
            s.blocks.pop(b["id"], None), s.unsaved.pop(name, None)
            with contextlib.suppress(OSError):
                (s.dir / name).unlink(missing_ok=True)
        else:
            s.blocks[b["id"]] = b
            self.write(s, name, b)
            # while something goes on in its pane it does not go to sleep
            if s.done_at and not b.get("closed"):
                s.done_at = time.monotonic()

    def on_restart(self, s: Session, m: Request) -> None:
        self.restart(s, "it asked for it")

    def on_notify(self, s: Session, m: Request) -> None:
        about: dict[str, Any] = {
            "session": s.name,
            "text": m["text"],
            "title": m["title"],
            "urgent": m.get("urgent", False),
        }
        if self.top(s).host:  # the program hears it
            return self.tell_clients("notify", **about)
        self.tell_person(**about)
        self.ring(m["title"], m["text"], m.get("urgent", False))

    def ring(self, title: str, text: str, urgent: bool = False) -> None:
        """News for you. What shows lane, a window or `lanes`, says it if you look at something else, and if nothing does, the system."""
        self.tell_clients("ring", title=title, text=text, urgent=urgent)
        if not any(c.shows or c.tells for c in self.clients) and (
            cmd := desktop.command(f"{title} · {self.root.name}", text, urgent)
        ):
            self.spawn_task(self._quiet_run(*cmd))

    async def _quiet_run(self, *cmd: str) -> None:
        with contextlib.suppress(OSError, TimeoutError):
            p = await asyncio.create_subprocess_exec(
                *cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            await asyncio.wait_for(p.wait(), 5)

    def on_ui_set(self, s: Session, m: Request) -> None:
        if m["name"] in [f"commands:{n}" for n in (s.name, *s.was)]:
            s.commands = m["value"]
            return self._commands(s)
        if m["name"] in [f"words:{n}" for n in (s.name, *s.was)]:  # the commands follow
            s.words = m["value"]
            return None
        self.ui[f"{s.name}:{m['name']}"] = m["value"]
        self.tell_clients("ui.set", session=s.name, name=m["name"], value=m["value"])

    def on_ui_do(self, s: Session, m: Request) -> None:
        self.tell_clients("ui.do", session=s.name, command=m["command"])

    async def on_ask(self, s: Session, m: Request) -> dict[str, Any]:
        try:
            answer = await self.ask(s.name, m["question"], m.get("options") or [], free=True)
        except Declined:
            return {"answer": None, "declined": True}
        if answer is not None and not self.top(s).host:  # the cell that asked may show it nowhere
            self.notice(s, f"{m['question']}\n→ {answer}")
        return {"answer": answer}

    def _questions(self, s: Session) -> list[str]:
        """What `s` asks the user now, as something that ends with its process."""
        return [
            f"the question {textwrap.shorten(a['question'], 80, placeholder=' …')!r}"
            for a in self.asks.values()
            if a["session"] == s.name and a["free"] and not a["answer"].done()
        ]

    def _cancel(self, s: Session) -> None:
        """Its process ends, and so do its requests."""
        s.lost += self._questions(s)
        for t in list(s.calls.values()):
            t.cancel()

    async def ask(
        self,
        session: str | None,
        question: str,
        options: Iterable[str] = (),
        free: bool = False,
        form: Form | None = None,
        **about: Any,
    ) -> str | None:
        """Ask the user, who may come later, or the program an agent is embedded in. None if that takes no questions.
        The question is open until it is answered or this is cancelled, as whoever asks has ended. free: an agent asks, so words of the user's own are an answer, too.
        form: see mcp_host.Form; its fields are one question, which is open until the form is over. about: field, wrong: which one, and whether the last answer to it was refused;
        sign, it is a sign-in, see McpHost.sign_in; server, the MCP server that needs a permission."""
        top = self.top(self.sessions[session]) if session in self.sessions else None
        host = top.host if top else None
        if not (
            host in self.clients and top.conf.get("answers")
            if host
            else not self.private or any(c.answers for c in self.clients)
        ):
            if "server" in about:  # it would be the same the next time
                raise mcp_config.Nobody
            return None
        fut = asyncio.get_running_loop().create_future()
        a: dict[str, Any] | None = next((a for a in self.asks.values() if form and a["form"] is form), None)
        if new := a is None:
            id = self.id("ask")
            a = self.asks[id] = {
                "id": id,
                "session": session,
                "maybe": [],
                "free": free,
                "host": host,
                "form": form,
                "early": [],
            }
        a.update(question=question, options=list(options), answer=fut, **about)
        if form:
            a["session"], a["maybe"] = self._callers(form)
            form.changed = lambda: self._form(a)
        self.tell_clients("ask", host, **self.shown_ask(a))
        if new and not host:
            self.ring(f"{' or '.join(filter(None, (a['session'], *a['maybe']))) or 'lane'} asks", question)
        if about.get("wrong"):
            a["early"].clear()  # they were not for this field
        elif a["early"]:
            fut.set_result(a["early"].pop(0))
        try:
            return await fut
        finally:
            if not form:
                self._asked(a)

    def _asked(self, a: dict[str, Any]) -> None:
        self.asks.pop(a["id"], None)
        self.tell_clients("asked", a["host"], id=a["id"])

    @staticmethod
    def shown_ask(a: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in a.items() if k not in ("answer", "host", "form", "early")}

    def _callers(self, form: Form) -> tuple[str | None, list[str]]:
        """(agent, agents): whose question a form of an MCP server is, or whose it may be. Who talks to an embedded agent may be a stranger, so it is not told."""
        its = {*form.calls.values()} - {None}
        mine = [n for n, s in self.sessions.items() if s in its and not self.top(s).host]
        return (mine[0], []) if mine and len(its) == 1 else (None, mine)

    def _form(self, a: dict[str, Any]) -> None:
        """A call that this form may be for has ended, or the form."""
        if a["form"].over:
            self._asked(a)
        elif (now := self._callers(a["form"])) != (a["session"], a["maybe"]):
            a["session"], a["maybe"] = now
            self.tell_clients("ask", **self.shown_ask(a))

    def answer(self, a: dict[str, Any], answer: str | None) -> bool:
        """None: the user declines it; a program that answers for its agent gives it just that. False if it has an answer already."""
        if a["answer"].done():
            if "field" in a:  # typed ahead, for the next one
                a["early"].append(answer or "")
            return "field" in a
        if answer is None and a["free"] and not a["host"]:
            a["answer"].set_exception(Declined())
        else:
            # so that who asked knows that somebody was there
            a["answer"].set_result(
                answer if answer is not None else None if a["options"] or a["free"] else ""
            )
        return True

    async def on_host(self, s: Session, m: Request) -> dict[str, Any]:
        """An agent calls a function of the program it is embedded in. A client answers with `result`."""
        c = self.top(s).host
        if c not in self.clients:
            raise RuntimeError(f"{m['tool']} is gone: the program that offered it is no longer connected")
        cid = self.id("call")
        c.calls[cid] = fut = asyncio.get_running_loop().create_future()
        c.send(
            "call",
            id=cid,
            session=s.name,
            tool=m["tool"],
            args=m.get("args") or [],
            kwargs=m.get("kwargs") or {},
        )
        try:
            return await fut
        except asyncio.CancelledError:
            c.send("call.end", id=cid)
            raise
        finally:
            c.calls.pop(cid, None)

    # -- agents ---------------------------------------------------------------------------------------------------------
    async def on_spawn(self, s: Session, m: Request) -> dict[str, Any]:
        """like: whose conversation, libraries, model and folder the new one begins with, `s` by default. agents: those that report to it from now on."""
        team = lambda: [self._own(s, n) for n in m.get("agents") or ()]
        like = self._known(s, m.get("like") or s.name)
        if self.top(like) is not self.top(s):
            raise LookupError(f"{like.name!r} is not an agent of this conversation")
        if s in team():
            raise LookupError("you cannot work for an agent that you start")
        if m.get("model") and not self.find_model(m["model"]):
            self.registry.find(m["model"])  # says why, and what is close
        root, tags = Path(s.root, m.get("root") or ""), words(m.get("tags"))
        task, returns = m["task"], m.get("returns")
        if returns is not None:  # {} is a schema, too
            from lane.embed import checker, wanted

            checker(returns)  # says what is wrong with it
            task += wanted(returns)
        if like is not s and not like.begun:
            raise RuntimeError(
                f"agent {like.name} has not begun yet, so there is nothing to copy: wait for it"
            )
        has = (
            m
            if like is s
            else await self.request(like, "fork")
            if like.alive
            else {"lib": str(like.dir / "lib"), "fork": str(like.dir)}
        )
        try:
            if s.closing or s.stopping:  # meanwhile
                raise RuntimeError(f"agent {s.name} is being stopped")
            its = team()
            a = self.new(
                m["name"],
                task,
                s.name,
                root,
                turn=m.get("turn"),  # in which `s` has started it: those of one turn report together
                like=like.dir.name,  # also of `s` itself, as it may get another parent
                tags=tags,
                returns=returns,
                **{k: m[k] for k in ("model", "thinking") if m.get(k)},
                **{k: has[k] for k in ("lib", "fork") if has.get(k)},
            )
        except BaseException:
            if like is not s:
                self._drop_copy(like.name, has["fork"])
            raise
        self.block(s, {"kind": "agent", "name": a.name, "task": m["task"], "tags": tags})
        self._note(
            a,
            task=task,
            tags=tags,
            root=os.path.relpath(a.root, self.root) if box.within(a.root, self.root) else str(a.root),
            model=a.model,
            thinking=a.thinking,
            returns=returns,
            fork=has.get("fork"),
            turn=m.get("turn"),
            like=like.dir.name,
        )
        for x in its:
            self._move(x, a)
        self._fill()  # who has agents at work needs no room
        return {"name": a.name, "tags": tags, "status": a.status}

    def _move(self, c: Session, up: Session) -> None:
        """From now on `c` is an agent of `up`, which gets its report, also one that is there already."""
        if up in self.family(c):
            raise LookupError(f"{up.name} is {c.name} or below it")
        self._reachable(up)
        old = self.sessions[c.parent]  # ty: ignore[invalid-argument-type]
        if old is up:
            return
        its = self._started(old.name).get(c.dir.name, {})
        self.talks.note(c.dir.name, agent_of=up.dir.name)  # first, as it fails if there is no room
        self._note(c, moved=True)
        self._arrived(old, [p.id for p in old.pending if p.op == "agent" and p.kw["name"] == c.name])
        old.send("left", name=c.name)
        c.parent = up.name
        for p in [p for p in c.pending if p.task]:
            p.kw["sender"] = up.name
        self._note(c, **{k: v for k, v in its.items() if k not in ("name", "folder", "news", "told")})
        c.send("parent", name=up.name)
        up.send("agent", known=True, **self._news(c))
        up.moved = up.told
        if again := bool(up.parent and up.reported):  # it has work again
            self._again(up)
            if above := self.sessions.get(up.parent):
                above.send("agent", name=up.name, status="working")
        if c.reported:
            self._note(c, status=c.reported, report=c.report, data=c.data)
            self.post(up, "agent", c.report or "", by_user=False, **self._news(c))
        elif again:
            self._reopen(up)
            up.halt = False
            self._needed(up)
            if up.alive:
                self._status(up, "idle", waiting=up.wakes or 1)
        self.changed(c)

    def on_agent_parent(self, s: Session, m: Request) -> dict[str, Any]:
        if (c := self._own(s, m["name"])) is s:
            raise LookupError("an agent cannot give itself another parent")
        self._move(c, self._own(s, m["parent"]))
        return {}

    def _own(self, s: Session, name: str) -> Session:
        """`s` itself or an agent below it."""
        if (x := self._known(s, name)) not in self.family(s):
            raise LookupError(f"{name!r} is not one of your agents")
        return x

    def _drop_copy(self, name: str, copy: Path | str) -> None:
        """Remove what the agent `name` had copied for the start of another one."""
        if (copy := Path(copy)).parent == self._at(name) / "fork":
            with contextlib.suppress(OSError):
                # an agent writes there and could have made it a link
                at = os.open(copy.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                shutil.rmtree(copy.name, ignore_errors=True, dir_fd=at)
                os.close(at)

    def on_tell(self, s: Session, m: Request) -> dict[str, str]:
        a = self._known(s, m["name"])
        if its := [q for q in self._open(s) if q[0] is a]:  # the one it has read first
            its[0][2].set_result({"text": m["text"]})
            a.sent += a.parent == s.name  # as `s` counts it, too
            return {"result": "answered"}
        self.deliver(a, s.name, m["text"])
        return {"result": "sent"}

    async def on_question(self, s: Session, m: Request) -> dict[str, Any]:
        """`s` asks another agent, and gets {"text": its answer}, see _answer()."""
        if (a := self._known(s, m["name"])) is s:
            raise LookupError("this is you")
        message = self.deliver(a, s.name, m["text"], question=True)
        a.questions.append(q := (s, message, asyncio.get_running_loop().create_future()))
        try:
            return await q[2]
        finally:
            a.questions.remove(q)

    @staticmethod
    def _unread_by(a: Session, message: Sent) -> bool:
        return any(p is message for p in a.pending)

    def _open(self, a: Session) -> list[tuple[Session, Sent, asyncio.Future]]:
        """What `a` has read and not answered yet."""
        return [q for q in a.questions if not (q[2].done() or self._unread_by(a, q[1]))]

    def _answer(self, a: Session, status: str, text: str | None, over: bool) -> None:
        """A turn of `a` has ended. The next tell() to the one that asks is the answer, see on_tell(); without that it is what `a` says at the end of the turn
        in which it has read the question. All after that is a message if it is told, or its report if it ends its work."""
        gone = status not in ("idle", "failed") or status == "failed" and not a.alive
        for by, _, answer in [q for q in a.questions if not q[2].done()] if gone else self._open(a):
            if status == "idle" and not a.failed and text:
                # its report, which it has not given yet, is read there
                answer.set_result({"text": text, "report": over and not a.reported and a.parent == by.name})
            else:
                why = f"was {status}"
                if status in ("idle", "failed"):
                    why = (
                        "ended its turn without an answer" if status == "idle" and not a.failed else "failed"
                    )
                answer.set_exception(RuntimeError(f"agent {a.name} {why}" + (f": {text}" if text else "")))

    @staticmethod
    def _reachable(a: Session) -> None:
        """One that was stopped is only for the user to bring back."""
        if a.reported == "stopped" or a.closing not in (None, "asleep"):
            raise RuntimeError(
                f"agent {a.name} was {a.closing if a.closing not in (None, 'asleep') else a.reported}"
            )

    def _known(self, s: Session, name: str) -> Session:
        known = {x.name: x for x in self.known_to(s)}
        if name not in known:
            raise LookupError(f"no agent {name!r}; there are {', '.join(known)}")
        return known[name]

    def steer(self, s: Session, text: str, later: bool = False, **more: str) -> None:
        """You write to an agent. One that has ended comes back for it; the agent that started it hears of it when it reads that, see on_message().
        full: what the agent reads in place of the text."""
        if s.reported == "done":
            s.by_user = True  # what it does now is between you and it
        self._again(s)
        self._reopen(s)
        self.post(s, "user", text, later=later, **more)

    def _again(self, s: Session) -> None:
        """It gets new work, so its report does not count any more."""
        if s.reported:
            self._note(s, status="working")
        s.reported, s.aside = None, False

    def reach(self, s: Session, op: str, **kw: Any) -> None:
        """Send a request of the user to any agent, whoever started it. One that has ended comes back for it."""
        self._reopen(s)
        if op == "command":  # it may start a turn
            s.halt = s.stopped = False
        s.done_at = s.done_at and time.monotonic()
        if op in SENT:
            return self.post(s, op, kw.pop("text"), **kw)
        if s.closing or not s.send(op, **kw):
            s.once.append((op, kw))
            self._needed(s)

    def _reopen(self, s: Session) -> None:
        """An agent that was stopped, or whose process does not run any more, sleeps from now on: a message brings it back."""
        if s.closing not in (None, "asleep") and not s.parent:
            raise RuntimeError(f"agent {s.name} was ended ({s.closing})")
        if s.closing not in (None, "asleep") or s.status == "failed" and not s.running:
            # what you look at in it does not make it go on, a message does
            s.halt = s.halt or s.status == "failed"
            s.closing, s.starts = "asleep", []

    async def stop_turn(
        self,
        s: Session,
        below: bool | None = False,
        hold: bool = False,
        own: bool = True,
        why: str = "by the user",
    ) -> None:
        """Stop the current turn. What the agent has started goes on, and wakes it when it ends. hold=True: only a message does; that is
        also so for a program, which says itself what comes next, unless it has by now, and for an agent that has not begun.
        below=True: also end the agents below it. own=False: not what the user has begun by hand; and with nothing to hold back it is not paused.
        why: what the agent reads behind "stopped"."""
        waits = own or s.waiting_for or s.timers
        s.stopped = "paused" if hold else True
        s.halt = (
            s.halt
            or hold
            or bool(s.host and not self.open(s))
            or s.status in ("waiting", "starting")
            and bool(s.parent)
        )
        if s.halt:
            self.recall(s, [p for p in self.open(s) if p.op == "user"])
        if s.halt and s.at_work and s.status != "working" and waits:
            self._status(s, s.halted)
        for t in list(s.calls.values()):
            if t.get_name() == "model":
                t.cancel()
        # its process has just ended by itself: the next one does not go on with the work
        if not s.send("stop", hold=s.halt, own=own, why=why) and s.busy:
            s.busy = False
        # who is paused does not wait for you, also not with what it runs in the background
        for a in [a for a in self.asks.values() if hold and own and a["session"] == s.name]:
            self.answer(a, None)
        s.send("ping")
        s.stopping = s.busy  # until it has, it starts no more agents
        agents = self.family(s)[1:] if below else []
        await asyncio.gather(*(self.stop_agent(c, why) for c in agents))

    def bring(self, name: str, below: tuple[str, ...] = ()) -> str:
        """List a conversation again that was closed, an agent below the one that has started it. Returns its name, which is another one if that is taken."""
        if s := self._session(name):
            return s.name
        if not (folder := self.talks.find(name)):
            raise LookupError(f"there is no conversation {name!r}")
        up = self.talks.all()[folder]["agent_of"]
        if up in self.talks.all() and up not in below and folder in self._started(up):
            s = self.sessions[self.bring(up, (*below, folder))]
            self.write(s, "agents.jsonl", {"name": folder, "closed": False})
            if not self._session(folder):
                self._bring_back(s, self._started(up)[folder])
            if not (a := self._session(folder)):
                raise RuntimeError(f"the conversation {name} is open in another program")
            return a.name
        return self.new(folder, resume=True, asked=False, asleep=True).name

    async def delete(self, name: str) -> None:
        """End a conversation, if it is open, and do not list it any more."""
        if folder := self._at(name).name * (self._at(name).is_dir()):
            if s := self._session(name):
                await self.drop(s)
            self._remember(folder, listed=False, deleted=True)

    async def stop_agent(self, s: Session, why: str, at_once: bool = False) -> None:
        """End an agent for good; the one that started it is told, unless it has done this itself. Of what it has not read, only its task and news of its agents wait for it."""
        for x in self.family(s):
            for p in self.open(x):
                self.unread(x, p.op, p.text, p.id)
            x.pending, x.once = [p for p in x.pending if p.op in ("agent", "news") or p.task], []
            # the end of those below does not wake one that sleeps
            x.halt = x.halt or x.closing == "asleep"
            self._unread(x)
        its = sum(not x.reported for x in self.family(s)[1:])
        await self.end(s, "stopped")
        if s.closing != "stopped":  # you wrote to it in the meantime
            return
        if s.reported != "stopped":
            # which hears of it: at once if it works for another agent itself, as it may have waited for this
            # one, or if a program has closed it; else with its next turn
            up = self.sessions.get(s.parent)
            s.by_user = s.by_user or not (at_once or up and up.parent)
            last = s.last_words()
            also = f" with its {its} agent{'s' * (its > 1)}" if its else ""
            self._stopped(
                s, f"stopped {why}{also}" + (f"; its last words: {last}" if last else ""), why == "by you"
            )

    def _stopped(self, s: Session, report: str, known: bool = False) -> None:
        """What had reported keeps that and can be asked again; all else is over until the user writes to it."""
        s.aside = False
        if s.reported:
            s.status, s.closing = s.reported, "asleep"
            return self.changed(s)
        self._status(s, "stopped", report, known=known)

    def deliver(self, a: Session, sender: str, text: str, question: bool = False) -> Sent:
        """A message from one agent to another; wakes a sleeping one. One that had reported goes on with its work, or only answers a question. Returns its entry in pending."""
        self._reachable(a)
        if question:
            a.aside = bool(a.reported)
        else:
            self._again(a)
        if sender == a.parent and not question:
            a.sent, a.by_user = a.sent + 1, False
        return self._send_message(a, text, sender, question)

    def _send_message(self, a: Session, text: str, sender: str, question: bool = False) -> Sent:
        self._reopen(a)  # one that failed may have no process any more
        # with /pause: only the user makes it go on, and then it reads this
        if a.halt and a.stopped == "paused":
            self.tell_agent(a, past.heard(sender, text, question))
        else:
            self.post(a, "message", text, sender=sender, question=question)
        return a.pending[-1]

    async def on_agent_stop(self, s: Session, m: Request) -> dict[str, Any]:
        if (a := self._own(s, m["name"])) is s:
            raise LookupError("an agent does not stop itself")
        # it is finished also if `s` ends or stops waiting
        await asyncio.shield(
            self.spawn_task(self.stop_agent(a, "by you" if a.parent == s.name else f"by {s.name}"))
        )
        return {}

    def on_agent_list(self, s: Session, m: Request) -> dict[str, list[SessionInfo]]:
        if name := m.get("name"):  # one, with its whole report
            x = self._known(s, name)
            return {"agents": [{**x.public(), "report": x.report or "", "data": x.data}]}
        if m.get("own"):
            return {"agents": [s.public()]}
        return {"agents": [x.public() for x in self.known_to(s)]}

    # -- models ------------------------------------------------------------------------------------------------------------
    def find_model(self, name: str | None) -> ModelInfo | None:
        if self.fake_model:
            return {
                "provider": "demo",
                "id": name or "demo",
                "contextWindow": 128000,
                "maxTokens": 8000,
                "cost": {},
            }
        from lane.providers import ProviderError

        try:
            return self.registry.find(name) if name and self.registry else None
        except ProviderError:
            return None
        finally:
            if self.registry and self.registry.seen is not self.read:
                self._models_changed()

    def _models_changed(self) -> None:
        """models.json counts as soon as it is saved, and so do its mistakes."""
        before, self.read, self.wrong = self.wrong, self.registry.seen, self.registry.problems
        for p in self.wrong:
            if p not in before:
                self.note(p)
        for s in self.sessions.values():
            s.send("config", config=s.choice()["config"], turn={})
            self.changed(s)

    def on_think(self, s: Session, m: Request) -> dict[str, str]:
        """The agent asks about its thinking level, or chooses the one of its next turn."""
        if len(s.public()["levels"]) < 2:
            return {"text": "this model has no thinking levels"}
        if m.get("thinking"):
            self.think(s, m["thinking"])
            s.send("config", **s.choice())
            self.notice(s, f"the agent chose thinking: {s.public()['thinking']}, from its next turn")
            self.changed(s)
        p = s.public()
        now, c = p["thinking"], p["change"] or {"from": p["thinking"], "rereads": []}
        text = (
            f"thinking: {now}"
            + (f" from your next turn, {c['from']} until then" if now != c["from"] else "")
            + f"; there are {', '.join(p['levels'])}."
        )
        if c["rereads"]:
            what = "This change" if now in c["rereads"] else f"Changing to {', '.join(c['rereads'])}"
            text += (
                f" {what} makes the model read the whole conversation again (about {c['tokens']:,} tokens"
                + (f", ${c['cost']:.2f})" if c["cost"] else ")")
            )
            text += (
                f"; me.thinking = {c['from']!r} takes it back."
                if now != c["from"] and now in c["rereads"]
                else "."
            )
            text += " For one hard question use agent(question, thinking=...): it starts with an empty conversation."
        return {"text": text}

    def on_models(self, s: Session, m: Request) -> dict[str, Any]:
        """The agent asks which models there are, or chooses its own."""
        if m.get("choose"):
            model = self.find_model(m["choose"]) or self.registry.find(m["choose"])  # the second says why not
            s.model = f"{model['provider']}/{model['id']}"
            s.send("config", **s.choice())
            self.notice(s, f"the agent chose the model {s.model}")
            self.changed(s)
        return {
            "model": s.model,
            "models": [f"{x['provider']}/{x['id']}" for x in self.registry.list(available=True)]
            if self.registry
            else [],
        }

    def think(self, s: Session, wanted: str | None) -> None:
        """Set the level of an agent. As long as its model does not offer it, the nearest one counts, see public()."""
        from lane.providers import level

        level({}, wanted)  # says so if there is no such level
        s.thinking = wanted

    def on_cancel(self, s: Session, m: Request) -> None:
        t = s.calls.get(m["target"])
        if t:
            t.cancel()

    async def on_model(self, s: Session, m: Request) -> dict[str, Any]:
        """One model call; if it fails, what kind of trouble it was is kept for the clients."""
        s.trouble = None
        try:
            return await self._model(s, m)
        except Exception as e:
            s.trouble = getattr(e, "kind", None)
            raise

    async def _model(self, s: Session, m: Request) -> dict[str, Any]:
        """Key, spending cap, retries, streaming to the clients."""
        # note: a block that says only why it takes long
        body, bid, shown = {**m["body"]}, m.get("block"), m.get("block") or m.get("note")
        if bid and s.halt:  # its turn began by itself
            return {"message": {"role": "assistant", "content": ""}, "finish": "stopped", "usage": {}}
        name = body.get("model") or s.model
        if not name and not self.fake_model:
            raise Refused(
                "model",
                "no model is chosen. Use /model to pick one and /login to store a key; without a model you can still work by hand (!command, >python)",
            )
        model = self.find_model(name)
        if model is None:
            self.registry.find(name)  # says why, and what is close  # ty: ignore[invalid-argument-type]
        model = {**model, "contextWindow": s.window(model)}  # ty: ignore[invalid-argument-type]
        # of this try; what you see, which stays until another one brings more
        got, came = ({"text": "", "reasoning": "", "tool": ""} for _ in range(2))

        def emit(kind: str, text: str) -> None:
            again = any(came.values()) and not any(got.values())
            if again:
                came.update(text="", reasoning="", tool="")
            if kind in got:
                got[kind] += text
                came[kind] += text
            if bid:
                self.delta(s, bid, **({"reset": True} if again else {}), **{kind: text})

        def half() -> dict[str, str]:
            """What came of a reply that did not reach its end."""
            return {
                "role": "assistant",
                "content": came["text"],
                **({"reasoning_content": came["reasoning"]} if came["reasoning"] else {}),
            }

        # is it a request of the conversation, to the model that is chosen for it?
        chosen, its = s.model, bool(shown) and body.get("model") in (None, s.model)
        moved = lambda: its and s.model != chosen

        from lane.providers import level
        from lane.providers.common import error

        top = self.top(s)
        now, before = (f"{model['provider']}/{model['id']}", level(model, body.get("thinking"))), s.used
        held = 0.0
        try:
            aside = await self._room(s, model, body, top, shown, moved)
            held, reply = aside or 0.0, None
            if aside is not None and not moved():
                if bid and now != before:
                    s.used = now
                    self.changed(s)
                seen = (
                    s.context if bid and now == before and (model.get("cost") or {}).get("cacheRead") else 0
                )
                reply = await self._attempts(s, m, model, body, emit, got, seen, shown, moved)
            if reply is None:
                s.used = before
        except asyncio.CancelledError:
            return {"message": half(), "finish": "stopped", "usage": {}}
        except Exception as e:
            if bid:
                s.used = before  # nothing was read, so the old cache is still the one that counts
            if its and getattr(e, "kind", None) == "context":
                self._fits(s, model, refused_at(body))
            if not bid or not came["text"]:
                raise
            s.trouble = getattr(e, "kind", None)
            return {"message": half(), "finish": "error", "failed": str(e), "kind": s.trouble, "usage": {}}
        finally:
            self.reserved -= held
            top.held -= held
        if reply is None:
            if any(came.values()):
                self.delta(s, bid, reset=True)
            new = moved() and self.find_model(s.model)
            # its process shortens the conversation first
            if new and (s.window(new) or math.inf) < (body.get("used") or 0):
                raise error(new, "context", f"it has {body['used']:,} tokens, and {s.window(new):,} fit")
            return await self._model(s, {**m, "body": {**m["body"], "model": s.model}} if its else m)
        usage = reply.get("usage") or {}
        # the provider did not say; do not count it as free
        if not usage.get("output") and not self.fake_model:
            m = reply["message"]
            usage = self._guess(
                model,
                body,
                {
                    "text": m.get("content") or "",
                    "reasoning": m.get("reasoning_content") or "",
                    "tool": json.dumps(m.get("tool_calls") or ""),
                },
                known=usage,
            )
            reply["usage"] = usage  # its block keeps it, so that it is still there after lane was ended
        self._book(s, usage, body if bid else None)
        if bid and s.refused and s.context > s.refused[2]:  # so it was not the length
            self._fits(s, model, None)
        reply["message"]["model"] = f"{model['provider']}/{model['id']}"
        return reply

    def _image(self, path: Path | str) -> Path:
        """Where a picture is now: its name says what is in it, and the folder it is in may have got another name, see rename()."""
        p = Path(path)
        return p if p.exists() else next((self.home / "s").glob(f"*/images/{glob.escape(p.name)}"), p)

    def _with_pictures(self, model: ModelInfo, body: dict[str, Any]) -> dict[str, Any]:
        """The messages name their pictures by path in .lane; the model gets what is in the files, if it reads pictures."""
        out: list[dict[str, Any]] = []
        for m in body["messages"]:
            paths, m = m.get("images") or [], {k: v for k, v in m.items() if k != "images"}
            for p in paths if "image" in (model.get("input") or []) else ():
                try:
                    with self.file(self._image(self.home / p), "rb") as f:
                        data = f.read()
                    m.setdefault("images", []).append(
                        {"mime": mimetypes.guess_type(p)[0], "data": base64.b64encode(data).decode()}
                    )
                except OSError:
                    m["content"] = f"{m['content']}\n[the picture {p} is gone]"
            out.append(m)
        return {**body, "messages": out}

    def _fits(self, s: Session, model: ModelInfo, n: int | None) -> None:
        """The provider has refused a request of `n` tokens of this conversation, so no more fit; None: it has taken more than that since."""
        s.refused = n and (  # ty: ignore[invalid-assignment]
            f"{model['provider']}/{model['id']}",
            (self.find_model(f"{model['provider']}/{model['id']}") or {}).get("contextWindow"),
            n,
        )
        # before the answer, after which its process shortens the conversation
        s.send("config", config=s.choice()["config"], turn={})
        self.changed(s)

    def delta(self, s: Session, bid: str | None, **more: Any) -> None:
        """Something has come for a block, or why nothing does; not for one that was cut meanwhile, which the clients no longer have."""
        if bid in s.cut:
            return
        if b := s.blocks.get(bid):  # who connects now gets it as the others have it
            b.pop("note", None), b.pop("again", None)
            for k in "note", "again":
                if k in more:
                    b[k] = more[k]
            for k, to in (("text", "md"), ("reasoning", "reasoning")):
                if k in more or "reset" in more:
                    b[to] = ("" if "reset" in more else b.get(to) or "") + more.get(k, "")
        self.tell_clients("delta", session=s.name, block=bid, **more)

    @contextlib.contextmanager
    def _says(self, s: Session, bid: str | None, **why: Any) -> Generator[None]:
        """Tell the clients why a reply does not come yet, also those that come meanwhile, and then that this is over."""
        if bid:
            self.delta(s, bid, **why)
        try:
            yield
        finally:
            if bid:
                self.delta(s, bid)

    async def _wait(self, seconds: float, sooner: Callable[[], bool]) -> None:
        """So long, or until sooner() is true."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not sooner():
            await asyncio.sleep(min(left, 0.2))

    async def _room(
        self,
        s: Session,
        model: ModelInfo,
        body: dict[str, Any],
        top: Session,
        shown: str | None,
        moved: Callable[[], bool],
    ) -> float | None:
        """Set the worst cost of this call aside, as soon as the caps leave room for it. If only you can make room, by raising the cap, it waits
        for that, too. None if the model is to be looked up again: you chose another one meanwhile, or gave this one a price."""
        waits, name = False, f"{model['provider']}/{model['id']}"
        price = lambda m: (m.get("cost"), m.get("free"))
        try:
            while True:
                caps = self._caps(top)
                note = "The spending cap has no room for one more call now. This one waits until a running one has ended."
                try:
                    if (aside := self._reserve(model, body, top)) is not None:
                        return aside
                except Refused as e:
                    if not e.wait:
                        raise
                    note = f"{e}. The agent goes on then."
                    if not waits:
                        waits, self.capped = True, self.capped + 1
                        if self.capped == 1:  # once for all that wait
                            self.on_notify(
                                s,
                                {
                                    "title": "lane",
                                    "text": f"{e}. The agents wait until then.",
                                    "urgent": True,
                                },
                            )
                with self._says(s, shown, note=note):
                    while caps == self._caps(top):
                        await asyncio.sleep(0.2)
                        if moved() or price(self.find_model(name) or model) != price(model):
                            return None
        finally:
            self.capped -= waits

    async def _attempts(
        self,
        s: Session,
        m: Request,
        model: ModelInfo,
        body: dict[str, Any],
        emit: Callable[[str, str], None],
        got: dict[str, str],
        seen: int,
        shown: str | None,
        moved: Callable[[], bool],
    ) -> dict[str, Any] | None:
        """The reply, or None if it was to be tried again and has to look for room under the cap again, or moved(): the user chose another model for this conversation.
        m: the request; with "once" it is not tried again. seen: so many tokens the provider has cached, as far as we know."""
        if self.fake_model:
            return await self.fake_model(s, body, emit)
        from lane.providers import ProviderError, stream

        r, full = self.settings["retry"], await asyncio.to_thread(self._with_pictures, model, body)
        name = f"{model['provider']}/{model['id']}"
        began = m.setdefault("failures", {})  # {model: when it failed first for this request}
        tries = 0 if m.get("once") or not r["enabled"] else r.get("maxRetries", math.inf)

        def heard(kind: str, text: str) -> None:
            s.answered = name, time.monotonic()
            emit(kind, text)

        for n in itertools.count():
            signed = self.signed[model["provider"]]
            try:
                key = await asyncio.to_thread(self.registry.key, model)
                return await stream(
                    model, full, key, heard, timeout=self.settings.get("httpIdleTimeoutMs", 600000) / 1000
                )
            except asyncio.CancelledError:
                self._book(s, self._guess(model, body, got, seen), None)
                raise
            except ProviderError as e:
                over = False
                if any(got.values()):  # a reply that broke off is paid for, too
                    self._book(s, self._guess(model, body, got, seen), None)
                    for cap, spent, aside, _, yours in self._caps(self.top(s)):
                        over = over or spent + aside > cap
                        if spent + aside > cap and not yours:
                            used = f"${_money(spent + aside)} of ${_money(cap)} used or set aside for running calls"
                            raise Refused(
                                "cap", f"spending cap: {used}, too much to try again after: {e}"
                            ) from None
                now = time.monotonic()
                since = began.setdefault(name, now)
                if e.kind == "rate":
                    # nobody is out as long as the model answers others: then all are only slow
                    others = (x.answered for x in self.sessions.values() if x is not s)
                    since = max([since, *(t for of, t in others if of == name)])
                left = since + PATIENCE - now
                if not e.retry or n >= tries or left <= 0 or (e.after or 0) > left:
                    raise
                got.update(text="", reasoning="", tool="")
                wait = max(e.after or 0, min(r["baseDelayMs"] / 1000 * 2 ** min(n, 9), 10))
                # many agents that were refused together must not come back together
                wait = min(wait * random.uniform(1, 2), left)
                with self._says(s, shown, note=f"{e.what} Trying again", again=time.time() + wait):
                    # or there is another key
                    await self._wait(
                        wait, lambda was=signed: moved() or self.signed[model["provider"]] != was
                    )
                if over or moved():
                    return None

    def _caps(self, top: Session | None = None) -> list[tuple[float, float, float, str, bool]]:
        """[(cap, how much of it is used, how much is set aside, what to do, does somebody sit there who can?)] of this lane and of the agent `top` with all below it."""
        yours = bool(top) and not (top.host or top.editor)
        hint = (
            "Raise it with /cap"
            if yours or not top
            else "It is spendingCap in the settings"
            if self.private
            else "It is that of the lane that runs in this project; /cap there raises it"
        )
        caps: list[tuple[Any, float, float, str, bool]] = [
            (self.settings.get("spendingCap"), self.spent, self.reserved, hint, yours)
        ]
        if top and top.conf.get("cap") is not None:
            caps.append(
                (
                    top.conf["cap"],
                    sum(x.usage["cost"] or 0 for x in self.family(top)),
                    top.held,
                    "It is the limit of this conversation",
                    False,
                )
            )
        return [c for c in caps if c[0] is not None]

    def _reserve(self, model: ModelInfo, body: dict[str, Any], top: Session | None = None) -> float | None:
        """Refuse a call that could go over the cap of this lane or of the agent `top`; otherwise set its worst cost aside.
        None: there is no room as long as others run, which seldom need what is set aside for them."""
        caps = self._caps(top)
        if not caps or self.fake_model or model.get("free"):
            return 0.0
        size = _size(body) / 3 + PICTURE * _pictures(model, body)
        read = price = 0.0
        # another one may answer, which can be dearer
        others = (model.get("compat") or {}).get("allowedFallbackModels") or []
        for name, cost in [(model["id"], model.get("cost")), *((x["model"], x.get("cost")) for x in others)]:
            if not cost or not cost.get("output"):
                raise Refused(
                    "cap",
                    f"there is a spending cap, but no price is known for {name}; add its cost to models.json or remove the cap",
                    all(c[4] for c in caps),
                )
            peak = (cost.get("peak") or {}).get("factor", 1)
            rates = max(
                [cost, *[t for t in cost.get("tiers") or [] if size > t["inputTokensAbove"]]],
                key=lambda t: t["output"],
            )
            read = max(read, peak * size * max(rates.get("input") or 0, rates.get("cacheWrite") or 0) / 1e6)
            price = max(price, peak * rates["output"] / 1e6)
        most = max(1, int(min(body.get("max_tokens") or math.inf, model.get("maxTokens") or 16384)))
        left = min(cap - spent - aside for cap, spent, aside, *_ in caps) - read
        # a quarter of what is left, so that others can work beside it
        out = min(most, max(16000, int(left / 4 / price)))
        worst = read + out * price
        for cap, spent, _, hint, yours in caps:
            if spent + worst > cap:
                raise Refused(
                    "cap",
                    f"spending cap: ${_money(spent)} of ${_money(cap)} used, and this call could cost up to ${_money(worst)}. {hint}",
                    yours,
                )
        if any(spent + aside + worst > cap for cap, spent, aside, *_ in caps):
            return None
        body["max_tokens"] = out
        self.reserved += worst
        if top:
            top.held += worst
        return worst

    def _guess(
        self,
        model: ModelInfo,
        body: dict[str, Any],
        got: Mapping[str, str],
        seen: int = 0,
        known: Mapping[str, float] | None = None,
    ) -> dict[str, float | None]:
        """A stopped call reports no usage; estimate it so that the cap stays honest. The input may be `known`, or a part of it `seen` before."""
        from lane.providers import cost

        read = {k: (known or {}).get(k) or 0 for k in ("input", "cached", "written")}
        size = _size(body) // 4
        usage: dict[str, float] = {
            **(
                read
                if any(read.values())
                else {"input": max(0, size - seen), "cached": min(size, seen), "written": 0}
            ),
            "output": sum(map(len, got.values())) // 4,
        }
        return {**usage, "cost": cost(model, usage)}

    def _book(self, s: Session, u: Mapping[str, float | None], body: dict[str, Any] | None) -> None:
        for k in ("input", "cached", "written", "output"):
            s.usage[k] += u.get(k) or 0
        s.usage["cost"] = s.usage.get("cost") or 0.0
        s.usage["cost"] += u.get("cost") or 0
        self.spent += u.get("cost") or 0
        if body is not None:
            s.last(u)
        elif u:  # no block of its own has it
            self.write(s, "blocks.jsonl", {"of": s.ids, "run": self.run_id, "usage": u})
        self.changed(s)

    # -- MCP -----------------------------------------------------------------------------------------------------------------
    def mcp_host(self) -> asyncio.Future[McpHost]:
        """What connects the MCP servers, to be awaited. Its library takes a second to import, so that waits until somebody needs it."""

        async def make() -> McpHost:
            lib = await asyncio.to_thread(importlib.import_module, "lane.core.mcp_host")
            self.mcp = lib.McpHost(
                self.root,
                self.user,
                self._mcp_asks,
                self.log,
                hidden=self.key_variables,
                boxed=bool(self.boxed),
                key=lambda provider: self.registry.key({"provider": provider}),
            )
            return self.mcp

        self.mcp_task = self.mcp_task or asyncio.create_task(make())
        return asyncio.shield(self.mcp_task)

    async def _mcp_asks(self, question: str, options: Iterable[str], **about: Any) -> str | None:
        """A server or its permission, in the conversation of the agent that uses it. A sign-in stands below the message box of all, and who
        talks to an embedded agent may be a stranger."""
        s = None if "form" in about else mcp_config.caller.get()
        return await self.ask(
            s.name
            if s and self.sessions.get(s.name) is s and not self.top(s).host and "sign" not in about
            else None,
            question,
            options,
            **about,
        )

    def no_mcp(self) -> bool:
        """Is there no MCP server, and nothing wrong with the files that would name one?"""
        return not self.mcp_task and not any(mcp_config.load(self.root, self.user))

    async def start_mcp(self) -> None:
        """Connect the servers in the background, and say once what needs the user."""

        def tell(lines: Sequence[str], sign: Sequence[str]) -> None:
            self.look_at_mcp()
            text = lambda rows: "\n  ".join(["MCP servers need attention:", *rows]) + "\nRun /mcp to fix."
            if lines:
                self.tell_person("MCP", text(lines))
            if sign:
                self.tell_clients(
                    "notify", session=None, title="MCP", text=text(sign), urgent=False, unsigned=True
                )

        if not self.no_mcp():
            h = await self.mcp_host()
            self.mcp_wrong = h.load()[1]  # start() says it
            await h.start(tell)
            self.look_at_mcp()

    def look_at_mcp(self) -> None:
        """Tell the clients which servers wait for a sign-in, and which commands there are, if that has changed."""
        if self.mcp:
            before, self.mcp_wrong = self.mcp_wrong, self.mcp.load()[1]
            if new := [e for e in self.mcp_wrong if e not in before]:
                self.tell_person(
                    "MCP",
                    "\n".join([*new, "What cannot be used counts as it was before, until you correct it."]),
                )
            for name in [
                n for n, c in self.mcp.conns.items() if c.state == "connected" and c.prompts and not c.fresh
            ]:
                self.spawn_task(self.mcp.tools(name))
            for s in self.sessions.values():
                self._commands(s)
        if self.mcp and (now := self.mcp.unsigned()) != self.unsigned:
            self.unsigned = now
            self.tell_clients("mcp", unsigned=now)

    def servers_of(self, s: Session) -> dict[str, Server]:
        """The MCP servers for this agent: not what an editor has given to another conversation, and only those that whoever embeds
        it has named (`mcp` in `new`); they run outside of the sandbox."""
        top = self.top(s)
        names = top.conf.get("mcp")
        return {
            k: x
            for k, x in (self.mcp.load()[0] if self.mcp else {}).items()
            if (names is None or k in names) and (x.scope != "editor" or top.name in self.mcp.holders[k])
        }

    async def prompts_of(self, s: Session, server: str) -> dict[str, mcp_types.Prompt]:
        """{word: Prompt} of a server, which is connected for it if it is not."""
        if self.no_mcp():
            return {}
        await self.mcp_host()
        if server not in self.servers_of(s):
            return {}
        await self.mcp.connected(server)
        return self.mcp.prompts(server)

    def _commands(self, s: Session) -> None:
        """The slash commands of an agent: those that its process has, and one for each MCP server with prompts, whose names follow it."""
        if s.commands is None:  # its process has not started yet
            return
        prompts = {
            server: {
                k: {
                    "takes": self.mcp.takes(p),
                    "help": (p.description or p.title or "").strip().split("\n")[0],
                }
                for k, p in its.items()
            }
            for server in (self.servers_of(s) if self.mcp and self.mcp.conns else ())
            if (its := self.mcp.prompts(server))
        }
        mine = {server: f"prompts of the MCP server: {', '.join(own)}" for server, own in prompts.items()}
        for name, now in (
            (f"words:{s.name}", {**prompts, **s.words}),
            (f"commands:{s.name}", {**mine, **s.commands}),
        ):
            if now != self.ui.get(f"{s.name}:{name}", {}):
                self.ui[f"{s.name}:{name}"] = now
                self.tell_clients("ui.set", session=s.name, name=name, value=now)

    async def on_mcp_list(self, s: Session, m: Request) -> dict[str, Any]:
        if self.no_mcp():
            return {"servers": []}
        h, its = await self.mcp_host(), self.servers_of(s)
        rows = [
            {
                **row,
                "status": f"{row['status']}. {x.asks_login(not self._shut(s))}"
                if row["state"] == "needs-auth"
                else row["status"],
            }
            for x in its.values()
            if x.enabled and not x.hidden
            for row in [h.about(x)]
        ]
        return {
            "servers": [{k: x[k] for k in ("name", "status", "description")} for x in rows],
            "disabled": [k for k, x in its.items() if not x.enabled],
        }

    async def on_mcp_tools(self, s: Session, m: Request) -> dict[str, Any]:
        server = await self._server(s, m)
        return await self.mcp.for_agent(server, self.mcp.tools(server), not self._shut(s))

    async def on_mcp_call(self, s: Session, m: Request) -> dict[str, Any]:
        server = await self._server(s, m)
        return {
            "result": await self.mcp.for_agent(
                server, self.mcp.call(server, m["tool"], m["args"]), not self._shut(s)
            )
        }

    async def _server(self, s: Session, m: Request) -> str:
        await self.mcp_host()
        if m["server"] not in self.servers_of(s):
            raise PermissionError(f"there is no MCP server {m['server']!r} for you")
        return m["server"]

    def _shut(self, s: Session) -> bool:
        """Can it neither add a server nor ask for a sign-in? Who answers questions may be a stranger."""
        return self.boxed == "closed" or self.top(s).conf.get("mcp") is not None

    def _open_box(self, s: Session) -> None:
        if self._shut(s):
            raise PermissionError("not here; MCP servers come from the user's mcp.json")

    async def on_mcp_add(self, s: Session, m: Request) -> dict[str, Any]:
        self._open_box(s)
        name, h = m["name"], await self.mcp_host()
        # no `auth`: that would send a key of the user to any address
        fields = ("url", "headers", "command", "args", "env", "timeout")
        entry = h.free(name, {k: v for k, v in m["entry"].items() if k in fields}).config
        if self.boxed:  # servers run outside of the sandbox
            what = entry.get("url") or shlex.join([entry["command"], *entry.get("args", [])])
            given = [*entry.get("env", {}), *entry.get("headers", {})]
            what += f"\nIt gets: {', '.join(given)}" if given else ""
            what += "\nIt is kept for all your projects." if m.get("save") else ""
            if (
                await self.ask(
                    s.name,
                    f"Agent {s.name} wants to connect the MCP server {name!r}: {what}",
                    ["yes", "no"],
                )
                != "yes"
            ):
                raise PermissionError("the user did not allow this server")
        await h.for_agent(name, h.add(name, entry, m.get("save", False)))
        return {}

    async def on_mcp_login(self, s: Session, m: Request) -> dict[str, Any]:
        self._open_box(s)
        h = await self.mcp_host()
        await h.for_agent(m["server"], h.login(m["server"]))
        return {}

    # -- clients ----------------------------------------------------------------------------------------------------------------
    def tell_person(self, title: str, text: str, urgent: bool = True, session: str | None = None) -> None:
        """A note for whoever is there. If that is no window, the first one that comes shows it."""
        self.tell_clients("notify", session=session, title=title, text=text, urgent=urgent)
        if (
            not any(c.window for c in self.clients)
            and (note := f"{title}: {text}" if session else text) not in self.once
        ):
            self.once.append(note)

    @property
    def cost(self) -> float:
        """Dollars: what the cap counts, which is all since lane was started, and what the open conversations had cost before that."""
        return self.spent + sum(s.old for s in self.sessions.values())

    def changed(self, s: Session) -> None:
        """Something about `s` is not as it was: on disk, on the screens, and it may be news for the user."""
        now = s.public()  # first, as this stops its clock
        if self.sessions.get(s.name) is s:
            self._keep_state(s)
            # an agent of another one is news for that one
            if not s.parent and not s.host and (told := desktop.news(s.shown, now, s.last_words)):
                self.ring(*told)
            s.shown = now
        self.tell_clients("session", session=now, spent=self.cost)

    def notice(self, s: Session, text: str, **more: Any) -> None:
        """A line in the conversation that is for the user."""
        self.block(s, {"kind": "notice", "text": text, **more})

    def note(self, text: str, session: str | None = None) -> None:
        """What lane says on the screens that are there now; also for later: tell_person()."""
        self.tell_clients("notify", session=session, title="lane", text=text, urgent=False)

    def id(self, what: str = "sup") -> str:
        self.n += 1
        return f"{what}-{self.run_id}-{self.n}"

    def tell_clients(self, op: str, only: Client | None = None, **kw: Any) -> None:
        if self.clients:
            data = (json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            for c in list(self.clients):
                if only in (None, c):
                    c.write(data)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        c = Client(self, reader, writer)
        try:
            await c.run()
        except ConnectionError:  # it has gone without a word
            pass
        except ValueError as e:
            self.log(f"a program was cut off, whose message was too long: {e}")
        finally:
            c.close()


async def trial(python: list[str]) -> None:
    """Does this version of lane start, and a session of it with this Python? In an empty folder, before the lane that runs ends for it."""
    with tempfile.TemporaryDirectory(prefix="lane-") as folder:
        sup = await Supervisor(folder, {"python": python, "sandbox": "off"}, private=True).start()
        try:
            s = sup.new()
            for _ in range(600):
                if s.status not in ("waiting", "starting"):
                    break
                await asyncio.sleep(0.1)
            if s.status != "idle":
                raise RuntimeError(s.report or "a session has not started within a minute")
        finally:
            await sup.close()


async def embedded() -> None:
    """A lane of its own for one program (lane/embed.py), which starts it, writes the options to stdin and reads the
    socket from stdout. It ends when that program does, or when nobody has been connected for 10 s."""
    opts = json.loads(sys.stdin.readline())
    sup = await Supervisor(opts["root"], opts["given"], private=True).start()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: sup.spawn_task(sup.close()))
    print(sup.socket, flush=True)
    seen = time.time()
    while not sup.over.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(sup.over.wait(), 1)
        seen = time.time() if sup.clients else seen
        if not sup.over.is_set() and (os.getppid() != opts["host"] or time.time() - seen > 10):
            await sup.close()
