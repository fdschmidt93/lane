"""The fixed part around all agents: processes, keys, model calls, spending, logs, MCP, clients.

Nothing an agent does inside its session can change what happens here.
"""
import asyncio
import base64
import contextlib
import errno
import fcntl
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
import textwrap
import time
import traceback
import types
from collections import Counter
from pathlib import Path

from . import box, config, desktop, mcp_config, past, procs, version
from ..client import LARGEST
from .box import open_own
from .connection import Client
from .mother import Mother
from .wire import valid

HERE = Path(__file__).resolve().parent.parent
PING = 2.0
COUNTED = "start", "user", "message", "agent", "news", "event", "command", "back", "stop"  # requests that may begin or end a turn, see Session.rests
GO_ON = "You were in the middle of your work. Go on."
ENDED = "lane was ended before it had finished"
CUT_OFF = f"{ENDED}; a message makes it go on"


def python_for(root, settings, fresh_tree=False):
    """(command, description) that starts Python with the project's packages plus IPython, without changing the project."""
    if settings.get("python"):
        return box.argv(settings["python"]), "your settings"
    uv, root = shutil.which("uv"), Path(root)
    project = next((p for p in [root, *root.parents] if (p / "pyproject.toml").exists()), None)
    if not uv:
        return [sys.executable], box.NO_UV if any((p / ".venv").exists() for p in (root, project) if p) else "lane's own environment"
    run = [uv, "run", "-q", "--with", "ipython"]
    if project and fresh_tree:
        lock = ["--frozen"] if (project / "uv.lock").exists() else []
        return [*run, *lock, "--project", str(project), "python"], "this worktree's own uv environment"
    if project and (project / ".venv").exists():
        return [*run, "--no-sync", "--project", str(project), "python"], "the project's uv environment"
    if (root / ".venv").exists():
        return [*run, "--no-project", "--python", str(root / ".venv/bin/python"), "python"], "the project's .venv"
    return [*run, "--no-project", "--isolated", "python"], "a plain environment; the project has none yet (`uv sync`, then /restart)"


def words(tags):
    """Tags as they are typed after a #: ["Review", "second pass"] or "review, slow", one word each."""
    out = ("-".join(t.strip("#: \n").split()) for t in (tags if isinstance(tags, str) else ",".join(map(str, tags or []))).split(","))
    return list(dict.fromkeys(t for t in out if t))


def _used(folder):
    """Has anybody said something in this conversation?"""
    for file, sign in (("messages.jsonl", '"role": "user"'), ("blocks.jsonl", '"by": "user"'), ("unread.json", '"text"')):  # said, run by hand, or not read yet
        with contextlib.suppress(OSError), open_own(folder / file, "r") as f:
            if any(sign in line for line in f):
                return True
    return False


def _by_user(b):
    """Is this block a message of the user, or a command or cell he ran by hand?"""
    return b.get("kind") == "user" and not b.get("sender") or b.get("by") == "user"


SENT = {"user": "", "bash": "!", "python": ">", "command": ""}  # what the user sends to an agent, and how each begins in the message box


def _lock(folder):
    """The folder, open: no other lane uses this conversation as long as we hold it. None if one does."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)


def _set_aside(folder):
    to = folder.with_name(f"{folder.name}.{time.strftime('%Y%m%d-%H%M%S')}")
    while to.exists():
        to = to.with_name(f"{to.name}+")
    folder.rename(to)


def _size(body):
    """Bytes of a model request that cost something."""
    return len(json.dumps([body["messages"], body.get("tools")], ensure_ascii=False).encode("utf-8", "replace"))


def refused_at(body):
    """How many tokens a request was that the provider found too long: what it has counted, unless what one can read is more than that."""
    return max(body.get("used") or 0, _size({**body, "messages": [{**m, "native": None} for m in body["messages"]]}) // 4)


def _money(x):
    return f"{x:.2f}" if x >= 0.095 or not x else f"{x:.2g}" if x >= 0.0001 else "0.0001"


class Declined(Exception):
    """The user does not want to answer the question of an agent."""


class Refused(RuntimeError):
    """Not done, and why: kind is "cap" or "model"; wait: it can be done once you raise the cap."""

    def __init__(self, kind, text, wait=False):
        super().__init__(text)
        self.kind, self.wait = kind, wait


class Session:
    """One agent as the supervisor sees it."""

    def __init__(self, sup, name, root, parent=None, task=None, **conf):
        self.sup, self.name, self.root, self.parent, self.task, self.conf = sup, name, Path(root), parent, task, conf
        self.dir = sup.home / "s" / name  # that stays as long as it is open, see Supervisor.rename()
        self.ids, self.was = name, []  # what the ids of its blocks begin with, the name it was made with; names it had since it was opened
        self.status, self.report, self.python = "waiting", None, ""
        self.usage, self.earlier = ({"input": 0, "cached": 0, "written": 0, "output": 0, "cost": 0.0} for _ in range(2))  # since it was opened, and before that
        self.old = 0.0  # dollars, before lane was started
        self.context, self.hit = 0, None  # tokens of the last request with its answer, and which part of the request came from the cache
        self.model = self.thinking = None
        self.used = None  # (model, level) of the last request of its conversation
        self.refused = None  # (model, its window in models.json, so many tokens the provider did not take all the same), see window()
        self.failed = None  # why its last turn has failed, if it has; that is only its end if nothing will wake it any more
        self.seen = 0  # the user has seen on a screen how it stood then
        self.kept = None  # what state.json says of it, see _keep_state()
        self.jobs, self.jobs_ended, self.timers, self.wakes = [], [], 0, 0  # those that have ended since its last message; how much will still wake it
        self.waking = False  # something does so now
        self.lost = []  # the names of jobs that ended with a process of it; the agent has not read that yet
        self.going, self.half, self.noted = set(), (None, {}), {"busy": False, "blocks": [], "jobs": []}  # ids of blocks that are not through; (id, what has come) of the reply that is streamed; see _note_now()
        self.blocks, self.calls, self.proc, self.writer = {}, {}, None, None
        self.kind = None  # those of the same kind can share memory, see _forked()
        self.pong, self.busy, self.done_at, self.starts, self.closing, self.reported = 0, False, None, [], None, not task
        self.since, self.by_user = time.time(), False
        self.began, self.ended = None, None  # its work, for the clock you see
        self.halt = False  # you hold it back: until it gets a message nothing starts a turn, also in a new process
        self.stopped = False  # you have stopped it, and since then it got no message and began nothing: a new process does not go on either; "paused": with /pause
        self.told = self.heard = 0  # numbers of the last request that may start a turn, and of the last one that `status` has the outcome of
        self.launching = None  # the task that runs the process
        self.unfit, self.data = 0, None  # how often its answer did not fit returns=; the last that did, as JSON
        self.why, self.crash = None, ""  # why lane ended the process, and what the process said last
        self.spoken = False  # somebody has said something in it, though it may be taken back by now
        self.begun = False  # something is in its conversation, so it has its copies of kit.py and so on
        self.unsaved, self.warned = {}, None  # {file: its rows that could not be written yet}, see write(); (the block that says so, why)
        self.commands = None  # the slash commands that its process has, {name: help}
        self.words = {}  # what can follow them, {name: {word: {"takes", "help"}}}
        self.once = []  # what an interface or lane asked of an agent while it had no process: sent once, never again
        self.pending = []  # sent, but not in the conversation yet, see keep()
        if task:
            self.keep("user", task, **({"sender": parent} if parent else {}))
            self.pending[0]["task"] = True  # it goes the way of all messages: not to one that is held back
        self.recalled = set()  # ids of what its process was sent and is not to read any more, see recall()
        self.away = None  # why it had no process, for the one that starts next
        self.left = None  # when it was last seen at work, by a lane that was killed
        self.sent = 0  # messages of the agent that started it
        self.stopping, self.tries = False, 0  # the user pressed stop; how often its process died during this turn
        self.lock = None  # open folder; no other lane uses this conversation as long as we hold it
        self.host = None  # the client this session belongs to: it offers tools, answers questions, and the session ends with it
        self.editor = False  # an editor has opened it, not somebody at a terminal
        self.windows = set()  # ids of the windows and editors that have it open, also of those that have gone without quitting, see Client.do_leave()
        self.held, self.trouble = 0.0, None
        self.settings = None  # those its process was started with
        self.notes = {}  # {block of a reply: why it does not come yet, as sent to the clients}, see _says()
        self.asked, self.cut = {}, set()  # what it was asked to do and has not done yet, see request(); blocks that are no longer in it

    def last(self, usage):
        """What its last request used."""
        read = {k: usage.get(k) or 0 for k in ("input", "cached", "written")}
        if any(read.values()):
            self.context, self.hit = sum(read.values()) + (usage.get("output") or 0), read["cached"] / sum(read.values())

    def window(self, m):
        """How many tokens the model `m` takes: what models.json says, or fewer if the provider has refused so many in this conversation."""
        of, known, n = self.refused or (None, None, None)
        return min(known or n, n) if m and (of, known) == (f"{m['provider']}/{m['id']}", m.get("contextWindow")) else (m or {}).get("contextWindow")

    def public(self):
        from lane.providers import cost, level, levels, rereads

        m = self.sup.find_model(self.model)
        fit, name = levels(m) if m else [], f"{m['provider']}/{m['id']}" if m else self.model
        change = None  # what the next turn changes, or would change at another level
        if m and self.used:
            full, none = "written" if (m.get("cost") or {}).get("cacheWrite") else "input", dict.fromkeys(("input", "cached", "written", "output"), 0)
            again, cheap = (cost(m, {**none, k: self.context}) for k in (full, "cached"))
            change = {
                "from": self.used[1], "tokens": self.context, "cost": again and max(0, again - cheap),
                "rereads": [x for x in fit if self.context and (self.used[0] != name or rereads(m, self.used[1], x))],
            }
        self.clock()
        if self.ended and any(c.shows == self.name for c in self.sup.clients):
            self.seen = self.ended
        return {
            "name": self.name, "status": self.status, "parent": self.parent, "task": (self.task or "")[:200], "root": str(self.root),
            "model": name, "alone": not m or bool(self.sup.fake_model) or self.sup.registry.alone(m), "thinking": level(m, self.thinking) if m else self.thinking, "levels": fit, "change": change, "usage": self.usage, "earlier": self.earlier,
            "screens": len({c.id for c in self.sup.clients if c.shows == self.name}), "context": self.context, "hit": self.hit, "window": self.window(m), "input": (m or {}).get("input") or ["text"], "python": self.python, "jobs": self.jobs, "ended": self.jobs_ended, "timers": self.timers, "waiting": self.waiting_for, "heard": self.heard if self.alive else self.told, "rests": self.rests, "since": self.since, "unread": self.unread,
            "ids": self.ids, "was": self.was, "tags": self.conf.get("tags") or [], "report": (self.report or "")[:300], "began": self.began, "done_at": self.ended, "seen": self.seen, "alive": self.running,
            **({"error": self.report or self.failed or "", "trouble": self.trouble} if self.status == "failed" or self.failed and self.status in ("idle", "starting") else {}),
        }

    def choice(self):
        """What its process has to know about the model and the level."""
        p = self.public()
        return {"config": {"limits": {"model": p["model"], "context": p["window"], "levels": p["levels"], "input": p["input"]}}, "turn": {"model": self.model, "thinking": p["thinking"]}}

    def clock(self):
        """When it began to work and ended. The time between, when it is paused or gets more work later, does not count."""
        now = time.time()
        if self.closing == "closed":  # that is no end of its work
            return
        if not (self.status in ("working", "frozen") or self.status == "idle" and self.waiting_for or self.status == "starting" and self.pending and not self.ended):
            self.ended = self.began and (self.ended or now)
        elif self.began is None or self.ended:
            self.began, self.ended = self.began + now - self.ended if self.began and self.ended else now, None

    @property
    def at_work(self):
        return self.status in ("waiting", "starting", "working", "idle", "frozen")

    @property
    def running(self):
        """Is its process there, or about to be, or not quite gone?"""
        return bool(self.launching and not self.launching.done())

    @property
    def alive(self):
        return bool(self.proc and self.proc.returncode is None)

    @property
    def queue(self):
        """What the user has sent and its process does not have: it waits until the agent has finished, or is held back."""
        return [p for p in self.pending if p["op"] in SENT and not p.get("out")]

    @property
    def calls_for(self):
        """Is there something for which it needs a process now? What only waits for its next turn is none."""
        return bool(self.once or any(p["op"] != "news" or p["kw"]["wake"] for p in self.pending))

    @property
    def waiting_for(self):
        """How much will still begin a turn by itself."""
        due = itertools.takewhile(lambda p: not p["kw"].get("window"), self.queue)  # a command of the interface, and what comes after it, waits for a window
        return self.wakes + (len([*due]) if self.alive and not self.halt else 0)

    @property
    def rests(self):
        """Its work is over: no turn runs, nothing is on the way to it, and nothing that it has started will wake it."""
        return self.status not in ("waiting", "starting", "working", "frozen") and not self.waiting_for and (self.heard == self.told or not self.alive)

    @property
    def halted(self):
        """What it is after a stop. An agent of another one has not reported yet, so it is only paused. A program waits on if somebody has paused its agent."""
        if self.host:
            return "paused" if self.stopped == "paused" else "stopped"
        return "idle" if self.waiting_for and not self.halt else "paused" if self.parent or self.halt else "stopped"

    @property
    def unread(self):
        """What the user has sent and it has not read or run, as blocks; by: a cell or command. The task of an agent is from the one that started it."""
        its = lambda p: {"sender": self.parent} if p.get("task") and self.parent else {}  # noqa: E731
        return [{"id": p["kw"]["id"], "kind": "user", **its(p), **({"by": "user"} if p["op"] != "user" else {}), "text": SENT[p["op"]] + p["text"], "time": p["time"], "window": p.get("by"), "state": "later" if p["kw"].get("later") else "queued"}
                for p in self.pending if p["op"] in SENT and not p.get("runs")]

    def keep(self, op, text, /, **kw):
        """Remember a request until `text` is in the conversation, or runs; each new process gets it again. "news" is what a process has found out
        that the agent has not read yet: the end of a job, a wake(), what the user ran. Then also: out, a process has it,
        or this window, see Supervisor.flow(); shown and block, what the process has made of a message; read: from now on it cannot be taken back;
        runs: it is a cell or command that has begun, and the agent has not heard yet what came of it; ran: its block, if there is one."""
        more = {"from": kw.pop("client", None), "by": kw.pop("by", None)}  # by: the window that has sent it
        if op in SENT:
            self.sup.n += 1
            kw |= {"id": f"sent-{self.sup.run_id}-{self.sup.n}", "line" if op == "command" else "text": text}
        self.pending.append({"op": op, "text": text, "kw": kw, "missing": None, "time": int(time.time()), **more})

    def send(self, op, **kw):
        if op in COUNTED or kw.get("later"):
            self.told += 1
            kw["n"] = self.told
        if self.writer and not self.writer.is_closing():
            self.writer.write((json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
            return True
        return False


class Supervisor:
    def __init__(self, root, given=None, ask_model=None, socket=None, private=False):
        self.root = Path(root).resolve()
        self.home = self.root / ".lane"
        self.real = Path(os.path.realpath(self.home))
        self.user = config.user_dir()
        self.given, self.fake_model = {k: v for k, v in (given or {}).items() if v is not None}, ask_model
        (self.settings, self.notes), self.wrong = config.load(self.root, self.given), []  # `wrong`: what is wrong with the model files
        self.sessions, self.clients, self.asks, self.ui = {}, set(), {}, {}
        self.holders = set()  # connections that only say which windows there are, see Client.do_hold()
        self.updated = False  # whether lane's files are others than those that run
        self.reopening = asyncio.Lock()
        self.run_id = str(time.time_ns() // 10**6)  # block ids start with it, also those that are on disk already
        self.spent, self.reserved, self.capped = 0.0, 0.0, 0  # capped: how many calls wait until you raise the cap
        self.signed = Counter()  # {provider: how often it got another key}
        self.registry, self.read = None, None  # which state of its files the sessions and clients know
        self.mothers, self.old_mothers = {}, []
        self.clean = {self.root} if self.settings["trusted"] else set()  # see trusts()
        self.mcp_wrong = []  # what the user was told of the files that name the MCP servers
        self.mcp, self.mcp_task, self.unsigned, self.once = None, None, [], []  # once: notes for the first interface that comes
        self.tasks, self.n = set(), 0
        self.over = asyncio.Event()
        self.private, self.lock, self.pinned = private, None, {}  # private: belongs to one program and runs beside others here
        self.readonly = self.settings["sandbox"] == "readonly"
        self.boxed, self.submodules = "closed" if self.readonly else self.settings["sandbox"], []
        run = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"lane-{os.getuid()}"
        self.seen = None  # the conversation of the user that a screen showed last
        self.missed, self.wanted = [], None  # conversations for the next lane -c, as they could not be opened or have ended with their window; the one of them that was used last
        self.socket = Path(socket) if socket else run / f"{os.getpid()}-{self.run_id}.sock"

    # -- life ------------------------------------------------------------------------------------------
    async def start(self):
        await asyncio.to_thread(box.check, self)
        now, most = resource.getrlimit(resource.RLIMIT_NOFILE)  # each agent needs four; the usual 1024 are too few for 300
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(now, min(65536, most)), most))  # not more: programs that agents run get it, too
        self.notes += config.sessions(self.root)
        with contextlib.suppress(FileExistsError), open_own(self.home / ".gitignore", "x") as f:
            f.write("s/\ns.*/\ntrees/\n")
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
                    raise RuntimeError(f"a lane already runs in {self.root}; `kill {f.read().strip()}` ends it") from None
            self.lock.truncate(0)
            print(os.getpid(), file=self.lock, flush=True)
        self._settle()
        self.log(f"lane {await asyncio.to_thread(version.version)} starts, Python {sys.version.split()[0]}, {sys.platform}")
        self.load_models()
        if not self.settings["python"] and python_for(self.root, self.settings)[1] == box.NO_UV:
            self.notes.append(f"agents run on {box.NO_UV}")
        await self.listen()
        if not self.private:  # programs that embed an agent connect what it uses
            self.spawn_task(self.start_mcp())
        self.spawn_task(self._watch())
        return self

    async def listen(self):
        self.socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.socket.parent.stat().st_uid != os.getuid():
            raise RuntimeError(f"{self.socket.parent} belongs to somebody else; set XDG_RUNTIME_DIR to a folder of yours")
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()
        self.server = await asyncio.start_unix_server(self._client, str(self.socket), limit=LARGEST)
        os.chmod(self.socket, 0o600)

    def load_models(self):
        from lane.providers import Registry

        if self.registry:  # after /trust
            self.registry.trusted = self.settings["projectPlugins"]
            self.registry.follow()
        else:
            self.registry = Registry(self.user, self.home, self.settings["projectPlugins"])
            self.read, self.wrong = self.registry.seen, self.registry.problems
        kept = sorted(self.key_variables() & set(os.environ))
        if kept:
            self.notes.append(f"agents do not see {', '.join(kept)}; name a variable in passEnv in {self.user / 'settings.json'} if your programs need it")

    def key_variables(self):
        """Environment variables that hold model keys. Sessions do not get them, except those named in passEnv."""
        return (self.registry.variables() if self.registry else set()) - set(self.settings.get("passEnv") or [])

    def shown_settings(self):
        """The settings as sessions and clients may see them."""
        return {k: v for k, v in self.settings.items() if k != "apiKey"}

    def told(self):
        """The settings that every session is told."""
        return {k: v for k, v in self.shown_settings().items() if k in box.SETTINGS or self.boxed != "closed"}

    def tell(self, s):
        """Send a session those settings that count at once."""
        now = {k: v for k, v in self.told().items() if k not in config.SETTINGS or config.SETTINGS[k].counts != config.RESTART}
        s.send("config", config={**now, **s.choice()["config"]}, turn={})

    def save(self, changes, project=False):
        """Store {key: value} for you or for this project. It counts more than what the command line said, but to take one out changes nothing there."""
        new = config.save(changes, self.root if project else None)
        for k, v in changes.items():
            if v is not None:
                self.given.pop(k, None)
        self.read_settings()
        if new:
            self.say_trusted()

    def say_trusted(self):
        """You saved something for a project: then its files count, also those that come later."""
        self.tell_clients("notify", session=None, title="lane", text="this project is trusted from now on; /trust off takes it back", urgent=False)

    def look_at_settings(self):
        """Take over what was saved in another project while nobody was here."""
        with contextlib.suppress(ValueError):  # a mistake in a file; /settings says which
            if not self.private and config.load(self.root, {**self.given, "sandbox": self.settings["sandbox"]})[0] != self.settings:
                self.read_settings()

    def read_settings(self):
        """Take over what the files say now. The sandbox stays as it was at the start."""
        before = self.notes
        self.settings, self.notes = config.load(self.root, {**self.given, "sandbox": self.settings["sandbox"]})
        self.load_models()
        for n in self.notes:
            if n not in before:
                self.tell_clients("notify", session=None, title="lane", text=n, urgent=False)
        self.tell_clients("settings", settings=self.shown_settings())
        for s in self.sessions.values():
            self.tell(s)
            if not s.model and (model := self.default_model()):  # there was none when it began
                s.model = model
                s.send("config", **s.choice())
                self.tell_clients("session", session=s.public())
        self._fill()

    async def close(self):
        """End every agent, job and server started here."""
        if not self.server.is_serving():  # somebody else has asked for it already
            return await self.over.wait()
        self.server.close()
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()  # first, so that nobody joins a lane that is ending, see client.find()
        self.tell_clients("ending")
        for a in list(self.asks.values()):
            if not a["session"] and not a["answer"].done():  # of an MCP server; those of agents end with them
                a["answer"].set_result(None)
        self._closed(self.sessions.values())
        await asyncio.gather(*(self.end(s, "closed") for s in list(self.sessions.values())), return_exceptions=True)
        for s in self.sessions.values():
            self._save(s)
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

    def _closed(self, all):
        """These end with their window; `lane -c` goes on with them."""
        for s in all:
            s.closing = s.closing or "closed"
            if s.began and not s.reported:  # its clock goes on from there
                self._note(s, began=s.began, ended=s.ended or time.time())

    async def quit(self, its):
        """End these conversations as if lane ended, while it goes on for others. `lane -c` opens them again."""
        names, last = [s.name for s in its if self._counts(s)], self.seen
        self._closed([x for s in its for x in self.family(s)])
        async with self.reopening:  # `lane -c` waits until they have ended
            await asyncio.gather(*(self.drop(s, "closed") for s in its))
            self.missed = [*(n for n in self.missed if n not in names), *names]
            self._note_open()
            self.wanted = last if last in names else None

    def spawn_task(self, coro):
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(t)

        def ended(t):
            self.tasks.discard(t)
            if not t.cancelled() and t.exception():
                e = t.exception()
                self.log("the supervisor failed", e)

        t.add_done_callback(ended)
        return t

    def log(self, text, fault=None):
        """A line in lane.log; with a fault, an exception or a traceback as text, also that."""
        if isinstance(fault, BaseException):
            fault = "".join(traceback.format_exception(fault))
        if fault:
            self.look_at_files()
        with contextlib.suppress(OSError), self.file(self.home / "s" / "lane.log") as f:
            f.write(f"{time.strftime('%F %T')} {text}\n" + textwrap.indent(fault or "", "    "))

    def look_at_files(self):
        """Say once that lane was updated while it runs."""
        if not self.updated and version.replaced():
            self.updated = True
            self.log("lane was updated; what runs here goes on as it was")
            self.tell_clients("updated")

    def file(self, path, mode="a"):
        """Open a file in .lane, where agents write too: see open_own."""
        self._make(path.parent)
        return open_own(path, mode, self.real)

    def _make(self, folder):
        """Make a folder in .lane, but not the project: if that was moved or deleted, nothing goes on in its place."""
        if why := box.gone(self.root, self.home):
            raise FileNotFoundError(errno.ENOENT, why)
        folder.mkdir(parents=True, exist_ok=True)

    # -- sessions ------------------------------------------------------------------------------------------
    def _folder(self, name):
        """The folder of a conversation. It is made if there is none."""
        d = self.home / "s" / name
        if os.path.realpath(d) != str(self.real / "s" / name):
            raise RuntimeError(f"{d} leads to another place; remove it")
        self._make(d)
        return d

    def _claim(self, base, fresh):
        """(name, lock) of an empty folder for a new conversation. One that was used before is set aside, but with `fresh`, or if it is
        that of an agent, left alone. None is called "all", which means all of them, or "user"."""
        name, n = base, 2
        while True:
            d = self.home / "s" / name
            if name.lower() not in ("all", "user") and name not in self.sessions and not d.is_symlink() and not ((d / "messages.jsonl").exists() and (fresh or self._an_agents(name))):
                d = self._folder(name)
                lock = _lock(d)
                if lock is not None and not any(d.iterdir()):
                    return name, lock
                if lock is not None:
                    _set_aside(d)
                    os.close(lock)
                    continue
            name, n = f"{base}-{n}", n + 1

    def _an_agents(self, name):
        """Is this the name of an agent that another one has started?"""
        return any(x.get("name") == name for f in (self.home / "s").glob("*/agents.jsonl") for x in self._rows(f.parent.name, f.name))

    def _at(self, name):
        """The folder of a conversation, open or not."""
        return s.dir if (s := self.sessions.get(name)) else self.home / "s" / name

    def _reclaim(self, name):
        """The lock of the folder of a conversation that goes on."""
        if name in self.sessions:
            its = self.top(self.sessions[name])
            raise RuntimeError(f"the conversation {name} is open in " + ("another program" if its.host else "an editor; go on with it there, or close it" if its.editor else "`lane`; go on with it there, or end it with /close"))
        if self._at(name).is_symlink():
            self._settle()
        lock = None if self._at(name).is_symlink() else _lock(d := self._folder(name))
        if lock is None:
            raise RuntimeError(f"the conversation {name} is open in another program")
        old = None if _used(d) else max(filter(_used, d.parent.glob(f"{name}.*")), default=None, key=lambda p: p.name)
        if old and (last := _lock(old)) is not None:  # a lane that was opened and closed again since must not hide it
            _set_aside(d)
            old.rename(d)
            os.close(lock)
            return last
        return lock

    def new(self, name="main", task=None, parent=None, root=None, resume=False, host=None, editor=False, asked=True, **conf):
        """Create an agent and start it when there is room. asked: the model and level of the command line are meant for it."""
        from lane.providers import level

        if conf.get("thinking"):
            level({}, conf["thinking"])  # says so if there is no such level
        name, up = box.plain(name), self.sessions.get(parent)
        if root and self.boxed:
            root = box.inside(root, self.root, "folder")
        for k in ("lib", "fork"):  # the new session copies them itself, in its own sandbox
            if conf.get(k):
                box.inside(conf[k], self.real / "s" / self._at(parent or conf["source"]).name, k)
        name, lock = (name, self._reclaim(name)) if resume else self._claim(name, bool(parent or host or conf.get("source") and not conf.get("aside")))
        self.missed = [n for n in self.missed if n != name]
        s = Session(self, name, root or self.root, parent, task, **conf)
        s.lock, s.host, s.editor = lock, host, editor
        model, thinking, gone = self._last(s) if resume else (None, None, conf.get("gone"))
        if up:
            s.model = model or conf.get("model") or up.model
            s.thinking = thinking or conf.get("thinking") or up.thinking
        else:  # what the command line says counts more than what the conversation had
            my_model, my_level = self.default_model(), self.settings.get("defaultThinkingLevel")
            said = conf.get("model") or asked and self.given.get("defaultModel") and my_model
            s.model = said or model or my_model
            self._gone(s, None if said else gone)
            s.thinking = conf.get("thinking") or asked and self.given.get("defaultThinkingLevel") and my_level or thinking or my_level
        if resume and self._begun(name):
            s.begun, s.spoken, s.away = True, self._begun(name, "user"), "lane was ended and started again"
        if resume and parent:
            s.closing, s.pending = "asleep", [] if s.spoken else s.pending
        s.model = self._whole(s.model)
        if resume and (kept := self._state(s)):
            s.kept, s.used, s.ids = kept, kept["used"], kept["ids"] or name
        if resume and not host:  # a program begins anew
            s.seen = kept["seen"] if kept else time.time()
            if kept and kept["ended"]:
                s.began, s.ended = kept["began"], kept["ended"]
            if kept and kept["failed"] is not None:
                s.failed, s.trouble = kept["failed"], kept["trouble"]
        rows, paid = self._rows(name, "blocks.jsonl") if resume else [], {}
        s.blocks = past.blocks(rows)[0]
        s.blocks |= self._read_pane(s) if resume else {}
        for b in [b for b in s.blocks.values() if "pane" in b and (out := Path(b.get("follows") or "").parent).name == "out" and out.parent.parent == self.home / "s"]:
            self._pin(s, {**b, "state": "gone"})  # of a job, also of one of its agents, which has ended with lane
        for n, r in enumerate(rows):
            i = r.get("id")
            if r.get("of") == s.ids or str(i).startswith(f"{s.ids}-"):  # a copy did not pay for what it copied
                if isinstance(u := r.get("usage"), dict):
                    paid[i or n] = u, r.get("run") == self.run_id or str(i).startswith(f"{s.ids}-{self.run_id}.")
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
        for x in self.sessions.values():
            x.was = [n for n in x.was if n != name]  # from now on that means this one
        if resume:
            self._take_up(s)
        for b in [b for b in s.blocks.values() if b.get("unsaved")]:
            s.away = s.away and f"{s.away}; the end of the conversation before that could not be saved, so you do not have it"
            self.block(s, {"id": b["id"], "unsaved": False, "text": f"the conversation could not be saved: {b['unsaved']}. The agent may not know what follows"})
        if s.away and (s.lost or not parent and (s.dir / "cells.jsonl").exists()):
            self._anew(s)
        if not resume:  # what a closed one of this name has shown
            self.ui = {k: v for k, v in self.ui.items() if not k.startswith(f"{name}:")}
        for b in [b for b in s.blocks.values() if b.get("state") in ("queued", "later")]:  # of an older lane
            self.block(s, {"id": b["id"], "state": "withdrawn"})
        if resume:
            self._keep_again(s)
        for a in self._read(s, "agents.jsonl", "name").values() if resume else ():
            with contextlib.suppress(LookupError, OSError, RuntimeError, TypeError, ValueError):  # deleted, or open elsewhere
                self._bring_back(s, a)
        self._fill()
        self.tell_clients("session", session=s.public())
        return s

    def _say(self, s, text, **more):
        """A notice, unless that is what stands there last: each message to an agent that cannot start tries again."""
        if next(reversed(s.blocks.values()), {}).get("text") != text:
            self.block(s, {"kind": "notice", "text": text, **more})

    def _anew(self, s, why=""):
        """Tell the user that a conversation goes on in a new process: once, as long as nothing happens in between."""
        last, lost = next((b for b in reversed(s.blocks.values()) if "pane" not in b), {}), f" Ended with the old one: {', '.join(s.lost)}." if s.lost else ""
        self.block(s, {**({"id": last["id"]} if last.get("anew") else {}), "kind": "notice", "anew": True, "text": (f"session restarted: {why}. " if why else "")
                       + f"The Python process of {s.name} is a new one: files are as they are, but variables, functions and timers from before are gone.{lost} The agent is told."})

    def _yours(self):
        """The conversations of the user, without those of an editor or a program."""
        return [s for s in self.sessions.values() if not (s.parent or s.host or s.editor)]

    def _touched(self, s):
        """When the user did something last in this conversation or with an agent of it; 0: never."""
        return max((b.get("time") or 0 for x in self.family(s) for b in (*x.blocks.values(), *x.unread) if _by_user(b)), default=0) or int(s.spoken)  # he may have gone back to before all he had said

    @staticmethod
    def at_it(s):
        """Would something of its work be cut off if it ended now?"""
        return s.status in ("working", "frozen") or bool(s.timers or s.calls_for and not s.halt)

    def _counts(self, s):
        """Is this a conversation of the user, or an agent of one, in which he has done something?"""
        return self.top(s) in self._yours() and self._touched(self.top(s))

    def _latest(self):
        """The conversation that the user had on the screen last, also with one of its agents; if he did nothing there, the one in which he did something last."""
        return max(reversed(self._yours()), key=lambda s: (s.name == self.seen and self._touched(s) > 0, self._touched(s)), default=None)

    def on_screen(self):
        """Its name, for a window that opens: this one also if nothing has been done in it yet."""
        return self.seen if self.sessions.get(self.seen) in self._yours() else s.name if (s := self._latest()) else None

    def _note_open(self):
        """Write down which conversations the user has open, for reopen(). One in which he has done nothing yet is left out."""
        self.private or config.sandbox(self.root, self.asked_for())
        self.wanted = None  # by now another one is
        names = [s.name for s in self._yours() if self._touched(s)]
        with contextlib.suppress(OSError):
            self._write_open({"open": [*names, *self.missed], "last": self._latest().name if names else None})

    def _write_open(self, now):
        there = self.home / "s"
        with self.file(there / "open.new", "w") as f:
            json.dump(now, f)
        os.replace(there / "open.new", there / "open.json")

    def reopen(self):
        """lane -c: the conversations that were open when lane ended are open again. Returns the name of the one seen last. In a lane
        that runs only those are tried that could not be opened before, or that ended with their window."""
        here = bool(self._yours())
        names, last = self._were_open() if not here else (self.missed, self.wanted)
        self.missed, why = [], None
        for n in names:
            try:
                if n in self.sessions:  # an editor has opened it
                    self.sessions[n].editor = False
                else:
                    self.new(n, resume=True, asked=n == last or len(names) == 1)
            except Exception as e:  # open in another program, or damaged: the others open all the same
                self.missed, why = [*self.missed, n], e
                self.notes.append(f"the conversation {n} is not open again: {e}")
        self.wanted = last if last in self.missed else None
        self.seen = last if last in self.sessions else next((n for n in reversed(names) if n in self.sessions), self.seen) if here else self.seen
        if not self._yours():
            if why:
                raise why
            self.new()
        return self._latest().name

    def asked_for(self):
        """The sandbox that the command line has asked for, now or, with -c, before; None also for `off`: then the settings count."""
        return kind if (kind := self.given.get("sandbox")) != "off" else None

    def _were_open(self):
        """(names, the one used last) of the conversations that were open when lane ended."""
        try:
            with self.file(self.home / "s" / "open.json", "r") as f:
                kept = json.load(f)
            names, last = [n for n in kept["open"] if re.fullmatch(r"[A-Za-z0-9_-]+", n) and any(d.is_file() for x in ("", ".*") for f in ("blocks.jsonl", "unread.json") for d in (self.home / "s").glob(f"{n}{x}/{f}"))], kept["last"]
            names = names or kept["open"] and ["main"]
        except (OSError, ValueError, TypeError, LookupError, RecursionError):  # none yet, or damaged
            return ["main"], None
        return names, last

    def _rows(self, name, file):
        """The lines of a file of any conversation, also those that could not be written yet."""
        s, out = self.sessions.get(name), []
        late = list(s.unsaved.get(file, ())) if s else ()
        if (self.home / "s" / name / file).exists():
            with self.file(self.home / "s" / name / file, "r") as f:
                out = list(past.rows(f))
        return [*out, *past.rows(late)]

    def _begun(self, name, *roles):
        """Has a conversation any messages, or any of these roles? The log of an older lane may only say which model was chosen."""
        with contextlib.suppress(OSError), self.file(self.home / "s" / name / "messages.jsonl", "r") as f:
            return any("reset" in m or (m.get("role") in roles if roles else "role" in m) for m in past.rows(f))
        return False

    def _ever(self, name):
        """All blocks that a conversation ever had."""
        return past.blocks(self._rows(name, "blocks.jsonl"))[1]

    def _past(self, name, at):
        return past.upto(self._rows(name, "messages.jsonl"), self._rows(name, "blocks.jsonl"), at)

    def rename(self, s, name):
        """Another name for `s`. Its process, its jobs and the sandbox need the folder that they began in, so that stays, and a link with the new name
        leads to it, until nobody has the conversation open: see _settle(). If lane is killed meanwhile, the link says what is so, and all else follows it."""
        new, old, top, there = box.plain(name), s.name, self.top(s), self.home / "s"
        if new == "agent" != name.strip().lower():  # what is left of a text without a letter
            raise ValueError(f"{name!r} is no name: it takes letters, digits, - and _")
        if new.lower() in ("all", "user"):
            raise ValueError(f"no agent can be called {new}: that means {'all of them' if new.lower() == 'all' else 'you'}")
        if new == old:
            raise ValueError(f"{old} has this name already")
        if top.host or top.editor or any(c.editor and c.id in top.windows for c in self.clients):
            raise RuntimeError(f"{old} is open in {'a program' if top.host else 'an editor'}, which knows it by this name")
        if top.closing not in (None, "asleep"):
            raise RuntimeError(f"{old} is being closed")
        if new != s.dir.name:
            self._vacate(new)
            try:
                (there / new).symlink_to(s.dir.name)
            except OSError as e:
                raise RuntimeError(f"{old} cannot be called {new}: {e.strerror}") from None
        put = lambda x: new if x == old else x  # noqa: E731
        self.sessions = {put(n): x for n, x in self.sessions.items()}
        s.name, s.was = new, [n for n in (*s.was, old) if n != new]
        for x in self.sessions.values():
            x.parent, x.was = put(x.parent), [n for n in x.was if n != new]
            if "source" in x.conf:
                x.conf["source"] = put(x.conf["source"])
            for p in x.pending:
                p["kw"] |= {k: put(p["kw"][k]) for k in ("sender", "name") if k in p["kw"]}
                if p["op"] == "agent" and p["kw"]["name"] == new:
                    p["text"] = self._seen(p["kw"])
        for a in self.asks.values():
            a["session"], a["maybe"] = put(a["session"]), [*map(put, a["maybe"])]
        for c in self.clients:
            c.shows = put(c.shows)
        for names in self.mcp.holders.values() if self.mcp else ():
            if old in names:
                names.symmetric_difference_update((old, new))
        self.seen, self.wanted = put(self.seen), put(self.wanted)
        self.ui = {re.sub(rf"\A{old}:", f"{new}:", k): v for k, v in self.ui.items() if k not in (f"{old}:commands:{old}", f"{old}:words:{old}")}
        self.tell_clients("session", session=s.public())  # first, as they learn the name from it
        for x in self.family(s)[1:]:
            if x.parent == new:
                self.tell_clients("session", session=x.public())
        self._commands(s)
        for x in self.known_to(s):
            x.send("renamed", old=old, new=new)
            if card := next((b for b in reversed(x.blocks.values()) if b.get("kind") == "agent" and b.get("name") == old), None):
                self.block(x, {"id": card["id"], "name": new})
        if up := self.sessions.get(s.parent):
            self.write(up, "agents.jsonl", {"name": new, "was": old})
            self._tell_name(up, s, old, "[your agent {old} is called {new} now]")
        self._tell_name(s, s, old, past.NAMED)
        if self._counts(s):
            self._note_open()
        if old != s.dir.name:
            (there / old).unlink(missing_ok=True)
        return new

    def _tell_name(self, to, s, old, text):
        """`to` reads once with its next message that `s` has another name, and nothing if it has the old one again by then."""
        if not (to.begun or to.writer):  # it reads its name when it begins
            return
        for p in [p for p in to.pending if p.get("named") is s]:
            old = p["old"]
            self._arrived(to, lambda q, p=p: q is p)
            to.send("forget", ids=[p["kw"]["id"]])
        if s.name != old:
            self.tell_agent(to, text.format(old=old, new=s.name), about="name()" if to is s else "hold()", named=s, old=old)
        self._note_now(to)

    def _vacate(self, name):
        """Is this name free? A folder that lane has made for it, and in which nobody has said anything, is set aside."""
        d = self.home / "s" / name
        if name in self.sessions:
            raise RuntimeError(f"the name {name} is taken")
        if of := next((x.name for x in self.sessions.values() if x.dir == d), None):
            raise RuntimeError(f"the name {name} is taken until {of} is closed, which was called so before and still has the folder of this name")
        if d.is_symlink() or d.exists() and (_used(d) or self._an_agents(name)):
            raise RuntimeError(f"the name {name} is taken by a conversation in the history")
        if d.exists():
            if (lock := _lock(d)) is None:
                raise RuntimeError(f"the name {name} is taken by a conversation in another program")
            _set_aside(d)
            os.close(lock)

    def _settle(self):
        """Give the folders of renamed conversations their new names, if nobody has them open. lane may be killed at each step: the next one that starts does
        what is left. The link is out of the way first, with a dot before its name, and goes last."""
        there, plain, links = self.home / "s", re.compile(r"\.?[\w-]+", re.A), {}
        for x in [there / x.name for x in os.scandir(there) if x.is_symlink()]:
            if plain.fullmatch(x.name) and plain.fullmatch(os.readlink(x)):
                links.setdefault(os.readlink(x), []).append(x)
        for old, its in links.items():
            d, link = there / old, max(its, key=lambda x: (x.name[0] == ".", x.lstat().st_mtime_ns))  # two if it was killed in rename(): the last one counts
            new = there / link.name.lstrip(".")
            copied = any(not s.begun and str(s.conf.get("lib") or "").startswith(f"{d}/") for s in self.sessions.values())  # a new agent still reads there
            with contextlib.suppress(OSError):
                lock = _lock(d) if d.exists() else None
                try:
                    if d.exists():
                        if lock is None or copied:
                            continue
                        link = link.rename(there / f".{new.name}")
                        d.rename(new)
                    if new.is_dir():
                        self._follow_names(new, {old, *(x.name.lstrip(".") for x in its)} - {new.name})
                finally:
                    lock is None or os.close(lock)
                for x in [x for x in its if x.name.lstrip(".") != new.name] + [link]:
                    x.unlink(missing_ok=True)

    def _follow_names(self, folder, was):
        """What is written down under the names that this conversation had. Most often rename() has done all of it."""
        there, new = folder.parent, folder.name
        with contextlib.suppress(OSError, ValueError, TypeError, LookupError), self.file(there / "open.json", "r") as f:
            kept = json.load(f)
            now = {"open": [new if n in was else n for n in kept["open"]], "last": new if kept["last"] in was else kept["last"]}
            if now != kept:
                self._write_open(now)
        for f in [f for f in there.glob("*/agents.jsonl") if not f.parent.is_symlink()]:
            if (its := self._read(types.SimpleNamespace(dir=f.parent), f.name, "name").keys()) & {new, *was}:  # who has started it
                cards = [{"id": i, "name": new} for i, b in self._ever(f.parent.name).items() if b.get("kind") == "agent" and b.get("name") in was]
                for file, rows in (f, [{"name": new, "was": old} for old in was & its]), (f.with_name("blocks.jsonl"), cards[-1:]):
                    if rows:
                        with self.file(file) as out:
                            out.writelines(json.dumps(x) + "\n" for x in rows)

    def request(self, s, op, **kw):
        """Ask a session to do something for the user. Returns a future, which has what came of it when it is done."""
        self.n += 1
        self.reach(s, op, id=self.n, **kw)
        fut = s.asked[self.n] = asyncio.get_running_loop().create_future()
        return fut

    def on_done(self, s, m):
        if fut := s.asked.pop(m.pop("id"), None):
            fut.set_exception(RuntimeError(m["error"])) if m.get("error") else fut.set_result(m)

    async def on_back(self, s, m):
        """The turn of `s` has ended, and it takes the conversation as it was at a block. What is cut stays in the files."""
        order, at = list(s.blocks), m["block"]
        before = set(order)
        said, rows, text = await asyncio.to_thread(self._past, s.name, at)
        above = set(order[: order.index(at)]) if at in before else ()  # the rows do not have what was not through by then, such as a cell
        stay = {i for i, b in s.blocks.items() if i not in before or "pane" in b or i in above and b.get("kind") != "user"}
        new = past.begun(past.blocks(rows)[0] | {i: b for i, b in s.blocks.items() if i in stay})
        cut = {i: b for i, b in s.blocks.items() if i not in new}
        last, since = past.since(await asyncio.to_thread(self._ever, s.name), new)
        self.write(s, "blocks.jsonl", {"reset": list(new)})
        s.blocks, s.cut = new, (s.cut | set(cut)) - set(new)
        self.tell_clients("blocks", session=s.name, blocks=list(new.values()))
        return {"messages": past.messages(said), "last": last or 0, "since": since or time.time(), "text": text, "cut": list(s.cut)}

    async def fork(self, old, at=None, aside=""):
        """(another agent of the user, text): it has the conversation `old`, open or not, as it was at a block. That one is not touched.
        aside: a question for it. It gets the conversation only, no variables: an agent that works need not stop for that."""
        s, folder = self.sessions.get(old), self._at(old)
        runs = self._runs(s, at) if s else []
        said, rows, text = await asyncio.to_thread(self._past, old, at)
        if not said:
            raise LookupError(f"there is no conversation {old!r}")
        kept, there = past.blocks(rows)
        since = past.since(await asyncio.to_thread(self._ever, old), kept)[1] if at else None
        rows += [b for b in runs if b["id"] not in there]
        has = await self.request(s, "fork") if s and not aside else {"lib": str(folder / "lib"), "fork": str(folder)}
        model, thinking, gone = (s.model, s.thinking, None) if s else self._last(types.SimpleNamespace(name=old, dir=folder))
        old = s.name if s else old  # it may have got another one meanwhile
        name = old.partition(".")[0]
        base = re.sub(r"-\d+$", "", name)  # main of main-2, but lr-3 is a name of its own
        a = self.new("btw" if aside else base if (self.home / "s" / base).exists() else name, root=s and s.root, source=old, aside=bool(aside), runs=bool(runs), since=since, lib=has["lib"], fork=has["fork"], model=model, thinking=thinking, gone=gone)
        for name, lines in (("messages.jsonl", said), ("blocks.jsonl", rows)):  # its process starts after this
            with self.file(a.dir / name, "w") as f:
                f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in lines)
        a.blocks = past.blocks(rows)[0]
        if self._counts(a):
            self._note_open()
        await asyncio.to_thread(self._copy_shown, folder, a)
        self.tell_clients("blocks", session=a.name, blocks=list(a.blocks.values()))
        return a, text

    def _runs(self, s, at):
        """The calls of the answer `at`, or of the last one, that still run, for a copy: they are not on disk before they end."""
        last = next((i for i, b in reversed(s.blocks.items()) if b.get("kind") == "text" and "pane" not in b), None)
        return [{**b, "state": "failed", "output": past.RUNS.format(s.name)} for b in s.blocks.values()
                if at in (None, last) and b.get("kind") == "tool" and b.get("state") == "running" and not _by_user(b)]

    def _copy_shown(self, folder, a):
        """The pane of another conversation and the rows of its tables."""
        src, sha = types.SimpleNamespace(dir=folder), lambda id: hashlib.sha256(id.encode()).hexdigest()[:16]
        for b in self._read_pane(src).values():
            id = f"{a.ids}-pane-{b['pane']}"
            with contextlib.suppress(OSError):
                if b.get("all"):
                    self._copy_rows(folder, b["all"], a.dir, b2 := f"{sha(id)}.json")
                    b = {**b, "all": b2}
            self._pin(a, {**b, "id": id})
        for b in list(a.blocks.values()):
            if b.get("all") and "pane" not in b:
                with contextlib.suppress(OSError):
                    self._copy_rows(folder, b["all"], a.dir, b["all"])

    def _copy_rows(self, folder, name, to, new):
        with self.file(folder / "tables" / Path(name).name, "r") as f, self.file(to / "tables" / Path(new).name, "w") as out:
            shutil.copyfileobj(f, out)

    def history(self, name=None):
        """What was said in one conversation, or in all of this project, also what was cut."""
        every = [*(self.home / "s").iterdir()]
        now = {os.readlink(d): d.name for d in every if d.is_symlink()}  # see rename()
        folders = [name] if name else sorted(now.get(d.name, d.name) for d in every if d.is_dir() and not d.is_symlink())
        kids, out = set(), []
        for n in folders:
            with contextlib.suppress(OSError):
                kids |= self._read(types.SimpleNamespace(dir=self._at(n)), "agents.jsonl", "name").keys()
                shown, every = past.blocks(self._rows(n, "blocks.jsonl"))
                said = [{k: b[k] for k in ("id", "kind", "text", "md", "time", "state") if k in b} | {"cut": i not in shown} for i, b in every.items() if b.get("kind") in ("user", "text")]
                its = self.sessions[n].ids if n in self.sessions else (self._state(types.SimpleNamespace(dir=self._at(n))) or {}).get("ids")
                out.append({"name": n, "ids": its or n, "open": n in self.sessions, "blocks": said})
        return [{**c, "agent": c["name"] in kids} for c in out if c["blocks"]]

    def _read(self, s, name, key):
        """{key: dict} of a file with one dict per line, of which a later one with the same key replaces fields. "news": the reports of
        an agent that `s` was not told yet. "was": it had this name until then."""
        out = {}
        if (s.dir / name).exists():
            for line in self.file(s.dir / name, "r"):
                with contextlib.suppress(ValueError, RecursionError, TypeError, KeyError):  # the agent could have written there
                    x = json.loads(line)
                    if "told" in x:
                        x["news"] = [] if x["told"] else [*out[x[key]].get("news", []), {"status": x["status"], "report": x["report"]}]
                    out[x[key]] = {**(x.get("was") and out.pop(x["was"], None) or out.get(x[key], {})), **x}
        return out

    def _read_pane(self, s):
        """{id: block} of what is in the pane, in the order in which it came there."""
        out = {k: b for f in sorted((s.dir / "pane").glob("*.json")) for k, b in self._read(s, f"pane/{f.name}", "id").items()}
        return dict(sorted(out.items(), key=lambda kb: kb[1]["time"] if isinstance(kb[1].get("time"), (int, float)) else 0))

    def _bring_back(self, s, old):
        """An agent that `s` had when lane ended. It sleeps until it gets a message; `s` reads with its next step what it was not told yet."""
        if not (self.home / "s" / old["name"]).is_dir():
            return
        conf = {"lib": str(s.dir / "lib"), **{k: old.get(k) for k in ("tags", "model", "thinking", "fork", "returns")}}  # copies are made if it had not begun
        if conf["fork"]:
            conf["fork"] = str(s.dir / "fork" / Path(conf["fork"]).name)  # the folder may have got another name
        a = self.new(old["name"], old["task"], s.name, old["root"], resume=True, **conf)
        a.status, a.report, a.data = old.get("status"), old.get("report"), old.get("data")
        times = [b["time"] for b in a.blocks.values() if b.get("time")] + [a.left] * bool(a.left)
        a.began, a.ended = (old.get("began"), old["ended"]) if old.get("ended") else (min(times), max(times)) if times else (None, None)
        if a.status not in ("done", "failed", "stopped"):
            a.status, a.report = "stopped", CUT_OFF
            self._note(a, status=a.status, report=a.report, told=False)
            old["news"] = [*old.get("news", []), {"status": a.status, "report": a.report}]
        a.reported = a.status
        for x in old.get("news", []):
            self._tell_later(s, a, **x)
        self.tell_clients("session", session=a.public())

    def _tell_later(self, s, a, **report):
        """`s`, which has no process now, reads how its agent stands when it works again."""
        news = {**self._news(a), **report}
        s.keep("agent", self._seen(news), by_user=True, **news)

    @staticmethod
    def _seen(news):
        """How these news begin in the conversation of an agent that has read them, see keep()."""
        said = news["report"].strip()[:100]
        return f"[agent {news['name']} {news['status']}]\n{said}" if said or news["status"] != "done" else f"[agent {news['name']} done, without an answer]"

    def _note(self, a, **fields):
        """Keep how an agent stands with the conversation of the one that started it, for _bring_back()."""
        if a.parent in self.sessions:
            self.write(self.sessions[a.parent], "agents.jsonl", {"name": a.name, **fields})

    def _keep_state(self, s):
        """Write down in state.json how a conversation stands, whenever that has changed: the clients hear of each change, and so it passes here.
        Until something was said or chosen in it there is nothing to keep: it goes on with the default of then."""
        if s.kept is None and not (s.begun or s.parent or s.conf.get("source")) and (s.model, s.thinking) == (self._whole(self.default_model()), self.settings.get("defaultThinkingLevel")):
            return
        now = {"model": s.model, "thinking": s.thinking, "used": s.used, "began": s.began, "ended": s.ended, "seen": s.seen,
               "failed": s.failed, "trouble": s.failed and s.trouble, "ids": s.ids}
        if now != s.kept:
            s.kept = now
            self.write(s, "state.json", now)

    def _state(self, s):
        """What _keep_state() has written, or None: there is none, or somebody has damaged it."""
        with contextlib.suppress(OSError, ValueError, TypeError, LookupError, RecursionError), self.file(s.dir / "state.json", "r") as f:
            x = json.load(f)
            for k in "began", "ended", "seen":
                x[k] = x[k] and float(x[k])
            model, level = x["used"] or (None, None)
            return {**x, "ids": x.get("ids") and str(x["ids"]), "used": (model, level) if model else None, "failed": None if x["failed"] is None else str(x["failed"])}

    def _last(self, s):
        """The model and level of a conversation, to go on with them; and that model if there is none like it now."""
        from lane.providers.common import LEVELS

        x = self._state(s) or {}
        for m in () if x else self._rows(s.name, "messages.jsonl"):  # of an older lane
            x |= {k: m[k] for k in ("model", "thinking") if m.get(k) and isinstance(m[k], str) and (k == "model" or m[k] in LEVELS)}
        model, thinking = x.get("model"), x.get("thinking")
        m = self.find_model(model)
        there = m and (self.fake_model or f"{m['provider']}/{m['id']}" == model)
        return model if there else None, thinking if thinking in LEVELS else None, None if there else model

    def _whole(self, model):
        """Its name with the provider: what "glm" means may change while a conversation runs."""
        m = None if self.fake_model else self.find_model(model)
        return f"{m['provider']}/{m['id']}" if m else model

    def _gone(self, s, model):
        """Say that a conversation has another model, as this one is not there any more, or that its own is not there."""
        if s.model and not s.host and not self.find_model(s.model):  # a program hears it with its first message
            self.tell_person("lane", f"{s.name} has no model: {s.model} is not there. /model NAME takes another one, /model NAME! also as the default")
        elif model:
            self.tell_person("lane", f"{s.name} goes on with another model: {model} is not there any more")

    def top(self, s):
        """The agent that a person or program started, from which `s` comes."""
        while s.parent in self.sessions:
            s = self.sessions[s.parent]
        return s

    def family(self, s):
        """`s` and all agents below it."""
        out = [s]
        for x in out:
            out += [c for c in self.sessions.values() if c.parent == x.name]
        return out

    def base(self, s):
        """The project of an agent: its .lane has the libraries, notes, skills and plugins that count for it. Each embedded one can have its own."""
        top = self.top(s)
        return top.root if top.host else self.root

    def trusts(self, base):
        """Do the session plugins of this project load? If they did once, they do until lane ends, as your agents write some there."""
        if self.given.get("trusted", True) and config.trusted(base):
            self.clean.add(base)
        return base in self.clean

    def known_to(self, s):
        """The agents that `s` may know of. Those of an embedded one are strangers to all others: it may serve somebody else."""
        top = self.top(s)
        return self.family(top) if top.host else [x for x in self.sessions.values() if not self.top(x).host]

    def default_model(self):
        return config.model(self.settings, self.find_model)

    def _fill(self):
        """Start waiting agents while there is room. Agents you started yourself never wait, nor one in which you run or look for something, and one that has agents at work takes no room."""
        parents = {s.parent for s in self.sessions.values() if s.at_work}
        working = sum(1 for s in self.sessions.values() if s.parent and s.at_work and s.status != "waiting" and s.name not in parents)
        by_hand = lambda s: s.once or any(p["op"] in ("bash", "python") for p in s.pending)  # noqa: E731
        for s in list(self.sessions.values()):
            if s.status == "waiting" and not s.closing and (not s.parent or by_hand(s) or (most := self.settings["maxAgents"]) is None or working < most):
                working += 1
                s.status = "starting"
                if s.parent in self.sessions and not s.reported:
                    self.sessions[s.parent].send("agent", name=s.name, status="starting")
                self.launch(s, restarted=s.away)

    def launch(self, s, **kw):
        s.writer = None  # nothing more goes to a process that has ended
        s.launching = self.spawn_task(self._launch(s, **kw))

    async def _launch(self, s, restarted=None, resume=False, old=None):
        """Run the process of an agent until it ends, and start another one if it should not have ended."""
        s.starts.append(time.time())
        s.pong = math.inf  # uv may have to make an environment first; set before the watcher can see the process
        if resume and not any(p["text"] == GO_ON for p in s.pending):
            s.keep("message", GO_ON, sender="lane", text=GO_ON)
        self.n += 1
        try:
            first, now, top, s.settings = not s.begun, s.choice(), self.top(s), self.settings
            conf = {
                "ids": s.ids, "run": f"{self.run_id}.{self.n}", "root": str(s.root), "home": str(self.base(s) / ".lane"), "dir": str(s.dir),
                **({"fork": s.conf.get("fork"), "lib": s.conf.get("lib"), "source": s.conf.get("source"), "aside": s.conf.get("aside"), "runs": s.conf.get("runs"), "since": s.conf.get("since")} if first else {"restarted": restarted, "lost": s.lost, "ended": s.jobs_ended, "yours": [b for b in self._going(s) if b.get("job")], "unsaved": [x.decode() for x in s.unsaved.get("messages.jsonl", ())], **(old or {})}),
                "tools": top.conf.get("tools"), "instructions": top.conf.get("instructions"),
                "config": {**self.told(), "trusted": self.trusts(self.base(s)), **now["config"]},
                "turn": now["turn"], "guards": self.guards(),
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
        s.pending = [p for p in s.pending if p["kw"].get("about") != "name()"]  # it looks itself whether the agent knows its name
        s.send("start", **conf, id=s.name, parent=s.parent, python=s.python, halted=s.halt)  # not in the environment, where a long task has no room
        if s.settings is not self.settings:  # you have changed some while the process started
            self.tell(s)
        s.send("config", **s.choice())  # and maybe the model
        self._catch_up(s)
        ready = await self._listen(s, reader)
        code = await proc.wait()
        self._lost(s)
        ready = ready or getattr(proc, "lost", False)  # then it was not its fault
        if code == 2 and not ready and not s.why and not s.closing and shutil.which("uv") in cmd:
            s.why = 'uv could not set up its Python, for which it needs the network the first time. /restart tries again; "Python of the agents" in /settings can name another one'
        self._killpg(proc)
        self._cancel(s)
        self._no_answer(s, f"the process of {s.name} has ended before it was done")
        self._break_off(s, [b for b in self._going(s) if s.closing or self.boxed == "closed" or not b.get("job")])  # a command that the user ran goes on
        if s.closing and s.busy:
            self.block(s, {"kind": "notice", "text": CUT_OFF if s.closing == "closed" else "stopped", "cut": True})
        if not s.closing:
            await self._ended(s, code, ready)

    def _whose(self):
        """Behind what is wrong with the Python of an agent: where you have chosen it."""
        return ' ("Python of the agents" in /settings)' if self.settings["python"] else ""

    def _no_answer(self, s, why):
        s.once = [(op, kw) for op, kw in s.once if kw.get("id") not in s.asked]
        for id in list(s.asked):
            self.on_done(s, {"id": id, "error": why})

    async def _process(self, s, cmd, env, fd):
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
        s.proc = proc
        if s.closing:  # ended while it was starting
            self._killpg(s.proc)
        loop, reader = asyncio.get_running_loop(), asyncio.StreamReader(limit=2**27)
        out, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(r, "rb", 0))
        self.spawn_task(self._reap(s.proc, out))
        transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, os.fdopen(w, "wb", 0))
        s.writer = asyncio.StreamWriter(transport, protocol, None, loop)
        return reader

    async def _alone(self, s, cmd, env, fds, more):
        """Its process, started on its own."""
        its_in, its_out, err = fds
        return await asyncio.create_subprocess_exec(
            *cmd, str(HERE / "core" / "boot.py"), env={**env, "LANE_SESSION": json.dumps([its_in, its_out])}, cwd=self.root if self.boxed else s.root,
            pass_fds=[its_in, its_out, *more], stdin=subprocess.DEVNULL, stdout=err, stderr=err, start_new_session=True,
        )

    async def _forked(self, s, cmd, env, fds, _):
        """Its process, if another agent with the same Python is running: then they share memory, see mother.py. Else None."""
        if sys.platform == "darwin":  # its libraries do not take it well to be forked
            return None
        files = [HERE / "api.py", *HERE.glob("core/*.py"), *HERE.glob("live/*.py")]  # what session.prepare() loads
        for p in (s.root, *s.root.parents):
            if any(x.startswith(f"{p}/.venv/") or x == str(p) for x in cmd):  # .pth: Python reads them only when it starts
                files += [p / ".venv/pyvenv.cfg", *p.glob(".venv/lib/python*/site-packages/*.pth")]
        s.kind = hash(json.dumps([cmd, env, [p.stat().st_mtime_ns for p in files if p.exists()]]))  # changed files make it another one
        if not any(x.kind == s.kind and x is not s and (x.proc is None or x.proc.returncode is None) for x in self.sessions.values()):
            return None
        for kind, task in list(self.mothers.items()):
            if task.done() and (task.exception() or task.result().ended or task.result().hangs):
                self.old_mothers.append(self.mothers.pop(kind))
        if s.kind not in self.mothers:
            log = self.file(self.home / "s" / "mother.log", "w")
            self.mothers[s.kind] = asyncio.create_task(Mother.start([*cmd, str(HERE / "core" / "boot.py")], env, self.root, log))
        try:
            return await (await asyncio.shield(self.mothers[s.kind])).fork(fds)
        except OSError as e:
            self.log(f"{s.name} gets a process of its own: {type(e).__name__}: {e}")

    async def _listen(self, s, reader):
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

    async def _ended(self, s, code, ready):
        """Its process ended, but not because the agent did. Start another one, unless that makes no sense."""
        why, s.why = s.why or f"it ended with code {code}{'' if ready or s.crash else self._whose()}", None
        asked = why == "you asked for it"
        gone = [j for j in s.jobs if j["kind"] != "shell"]  # they have ended with it
        old = {"timers": s.timers, "wake": bool(gone), "ended": [*s.jobs_ended, *({**j, "ended": time.time(), "how": "stopped with the old process"} for j in gone)][-20:]}
        s.lost, s.jobs, s.jobs_ended, s.timers = [*s.lost, *(j["name"] for j in gone)], [j for j in s.jobs if j["kind"] == "shell"], old["ended"], 0
        if not ready and not asked and code >= 0 or sum(t > time.time() - 60 for t in s.starts) > 3:  # below 0 somebody has killed it
            s.busy, tail = False, ""
            with contextlib.suppress(OSError), self.file(s.dir / "start.log", "r") as f:
                tail = f.read().strip()
            if self.boxed == "closed" and code == 97:
                why = "a folder that must not change (.git or lane's own Python) was replaced; restart lane"
            what = f"has ended {sum(t > time.time() - 60 for t in s.starts)} times within a minute" if ready else "does not start"
            self._break_off(s, self._going(s))
            self._say(s, f"session {s.name} {what}: {why}{'. A message or /restart starts it again' * ready}\n{(s.crash or tail)[-1500:]}".rstrip(), level="error")
            last = (s.crash or tail).strip().rpartition("\n")[2]
            s.tries, s.pending = 0, [p for p in s.pending if p["text"] != GO_ON]
            return self._status(s, "failed", f"the session {what}: {why}" + (f"\n{last}" if last else ""))
        if s.status == "done" and not asked:  # it has nothing to do now; a message brings it back
            s.closing = "asleep"
            return self._wake(s) if s.calls_for else None
        self._anew(s, why)
        if self.ui.get(f"{s.name}:status"):  # it told of what ran in the old one
            self.on_ui_set(s, {"name": "status", "value": ""})
        s.halt = s.halt or bool(s.stopped)
        go_on = bool(s.busy and not s.stopping and s.tries < 3 and (s.parent or s.host or not asked))  # somebody waits for what an agent of another one, or of a program, does
        if s.busy and not go_on:
            if s.stopping or asked:
                self.block(s, {"kind": "notice", "text": "stopped"})
                self._status(s, s.halted)
            else:
                self._status(s, "failed", f"its session ended {s.tries + 1} times at the same work: {why}")
        s.tries = s.tries + 1 if go_on else 0
        s.busy, s.stopping, s.status = go_on, False, "starting"
        await self._launch(s, restarted=why, resume=go_on, old=old)

    def _going(self, s):
        """The blocks that are not through, with what has come of them."""
        id, got = s.half
        return [{**b, **({"md": got["text"], "reasoning": got["reasoning"]} if i == id else {})} for i, b in s.blocks.items() if i in s.going]

    def _break_off(self, s, blocks, why=None):
        """These do not go on. What has come of them stays, on the screen and in the conversation, as after a stop."""
        why = why or {"closed": ENDED, "stopped": "stopped"}.get(s.closing, "its process ended before it had finished")
        for b in blocks:
            more = {"text": f"{b.get('text')} not done: its process has ended"} if b["kind"] == "notice" else {}  # that is all one sees of it
            if b["kind"] == "tool" and _by_user(b):
                more = {"output": f"{b.get('output') or ''}\n[{why}]".strip()}
                self._tell_ran(s, {**b, **more})
            self.block(s, {**b, "state": "failed" if b["kind"] == "tool" else "done", **more})
            if b["kind"] == "text" and (b.get("md") or b.get("reasoning")):
                more = {"reasoning_content": b["reasoning"]} if b.get("reasoning") else {}
                self.write(s, "messages.jsonl", {"role": "assistant", "content": b.get("md") or "", **more, "blocks": [b["id"]]})

    def _tell_ran(self, s, b):
        """The agent hears what the user ran, as its process could not say so any more."""
        if not b.get("quiet"):
            self.tell_agent(s, f"[the user ran {b['tool']}]\n{next(iter(b['args'].values()))}\n→ {b['output'][-1500:]}", about=b["id"])

    def _note_now(self, s):
        """Keep in now.json what would be missing if lane were killed: whether it works, the blocks that are not through, the names of its jobs, and
        what it has not read."""
        now = {"busy": s.busy, "blocks": self._going(s) if s.going else [], "jobs": [*s.lost, *(j["name"] for j in s.jobs), *self._questions(s)], "ended": s.jobs_ended, "news": [{**p["kw"]} for p in s.pending if p["op"] == "news"],
               **({"sandbox": box.name(self.settings["sandbox"])} if self.boxed else {})}
        if now != s.noted:
            s.noted = now
            self.write(s, "now.json", now)

    def _take_up(self, s):
        """Go on where now.json says that lane ended."""
        with contextlib.suppress(OSError, ValueError, TypeError, LookupError, RecursionError):  # none, or damaged
            with self.file(s.dir / "now.json", "r") as f:
                now = s.noted = json.load(f)
                s.left = os.fstat(f.fileno()).st_mtime  # see _watch()
            s.lost, s.jobs_ended = [*map(str, now["jobs"])], [j for j in now.get("ended") or () if isinstance(j["ended"], (int, float))]
            s.blocks |= {b["id"]: b for b in now["blocks"]}
            for x in now.get("news") or ():  # it waits until he writes, as looking at a conversation starts nothing
                s.keep("news", x["text"], **{**x, "wake": False})
            self._break_off(s, now["blocks"], ENDED)
            if now["busy"]:
                self.block(s, {"kind": "notice", "text": CUT_OFF, "cut": True})
            was, kind = now.get("sandbox", "off"), box.name(self.settings["sandbox"])
            if not s.parent and box.KINDS.index(was) > box.KINDS.index(kind):
                self.block(s, {"kind": "notice", "text": f"The sandbox of this conversation was {was}, and is {kind} now; `-c --sandbox {was}` goes on with it"})
            self._note_now(s)

    def _lost(self, s):
        """What a process had been sent and had not in its conversation is with the supervisor alone again. A cell or command that has no block
        yet had not begun; what comes of one that still runs, see _break_off()."""
        s.recalled.clear()
        for p in [p for p in s.pending if p.pop("runs", None) and p.get("ran")]:
            s.pending.remove(p)
            if (b := s.blocks.get(p["ran"])) and b["state"] != "running":
                self._tell_ran(s, b)
        for p in s.pending:
            if not p["kw"].get("window"):
                for k in ("shown", "block", "read", "out"):
                    p.pop(k, None)

    async def _reap(self, proc, out):
        """What a session forked keeps its pipes open; without this nobody would notice that the session is gone."""
        await proc.wait()
        self._killpg(proc)
        await asyncio.sleep(0.1)  # what it still sent is read first
        out.close()  # a daemon with a group of its own lives on

    def _catch_up(self, s):
        """Tell a new process of an agent about its agents, and what came before it ran or was lost with the last one."""
        late = {p["kw"]["name"] for p in s.pending if p["op"] == "agent"}
        mine = [c for c in self.sessions.values() if c.parent == s.name]
        for c in mine:
            if c.name not in late:
                s.send("agent", known=True, **self._news(c))
        self._lost(s)
        self._hand(s, [p for p in s.pending if p["op"] not in SENT or self._due(s, p)])  # in this order; the rest is for flow()
        for c in mine:
            if c.name in late:  # what it just heard may be old by now
                s.send("agent", known=True, **self._news(c))
        once, s.once = s.once, []
        for op, kw in once:
            s.send(op, **kw)

    def _command(self, s):
        """(command that starts the session's Python, what that is, its environment, descriptor or None, folder with IPython or None)."""
        if self.boxed == "closed":
            return box.closed(self, s)
        if self.given.get("trusted", True) or self.settings["python"]:
            cmd, what = python_for(s.root, self.settings, fresh_tree=box.worktree(self, s))
        else:  # you were asked and said no: uv would read files of the project, and its Python can be any program
            cmd, what = [sys.executable], box.NO_TRUST
        secret = self.key_variables()
        env = {k: v for k, v in os.environ.items() if k not in secret and k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "LANE_SESSION")}
        return [*(box.writable(self, s) if self.boxed else []), *cmd], what, env, None, None

    def _commands_of(self, s):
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

    def _end_jobs(self, s):
        """End what the session's shell commands left behind. Returns these commands."""
        left = {}
        for p, rec in self._commands_of(s):
            with contextlib.suppress(OSError):
                os.kill(p, signal.SIGKILL)
                left[rec["pid"]] = rec
        return list(left.values())

    def _look_at_jobs(self, s):
        """It has failed, and its commands run on without a process that would see their end. The next one tells the agent."""
        there = {rec["name"] for p, rec in self._commands_of(s) if p == rec["pid"]}
        if over := [j for j in s.jobs if j["name"] not in there]:
            for j in over:
                j |= {"ended": time.time(), "how": "an exit code that is not known"}
                with contextlib.suppress(OSError, ValueError, IndexError), self.file(s.dir / "out" / Path(j["path"]).with_suffix(".code").name, "r") as f:
                    code = int(f.read().split()[0])
                    j |= {"ended": os.fstat(f.fileno()).st_mtime, "how": f"exit {code}" if code else ""}
            s.jobs, s.jobs_ended = [j for j in s.jobs if j not in over], [*s.jobs_ended, *over][-20:]
            self._note_now(s)
            self.tell_clients("session", session=s.public())

    @staticmethod
    def _killpg(proc):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    async def end(self, s, why="stopped"):
        """End an agent's process, and also the agents it started if it does not only go to sleep."""
        s.closing, proc, launching = why, s.proc, s.launching
        over = [j["name"] for j in s.jobs if j["kind"] == "shell" and (s.dir / "out" / Path(j["path"]).with_suffix(".code").name).exists()]  # its process has not said so yet
        below = [c for c in self.sessions.values() if c.parent == s.name and not c.closing and why != "asleep"]
        for c in below:
            c.closing = why  # so that none starts now
        self._cancel(s)
        if proc and proc.returncode is None:
            s.send("ping")  # which jobs end now?
            if not s.send("exit"):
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
        left = self._end_jobs(s)
        await asyncio.gather(*(self.end(c, c.closing) for c in below if c.closing))  # you may have written to one in the meantime
        for c in below:
            if c.status == why == "stopped" != c.reported:  # if `s` comes back, it must not wait for them
                self._status(c, "stopped", f"stopped with {s.name}")
        if s.closing:
            names = [j["name"] for j in s.jobs if j["name"] not in over]
            s.lost += [*names, *(f"`{textwrap.shorten(x['script'], 60, placeholder=' …')}`" for x in left if x["name"] not in names)]
            s.busy, s.jobs, s.timers, s.wakes = False, [], 0, 0
            self._break_off(s, self._going(s))  # it had no process when it was ended
            self._note_now(s)
            if s.at_work or s.status == "paused":
                s.status = "stopped"
            self.tell_clients("session", session=s.public())
        if s.closing == "asleep" and s.calls_for:  # a message came just then
            self._wake(s)
        self._fill()

    async def drop(self, s, why="stopped"):
        """End an agent and those below it, and forget them. The conversation stays on disk."""
        used, host = self._counts(s), self.top(s).host
        await (self.stop_agent(s, "by the user") if s.parent in self.sessions else self.end(s, why))
        while back := [x for x in self.family(s) if x.running]:  # somebody wrote to one in the meantime
            await asyncio.gather(*(self.end(x, why) for x in back))
        for x in self.family(s):
            self._save(x)
            if self.sessions.pop(x.name, None) and x.lock is not None:
                os.close(x.lock)
                if self.mcp:
                    self.mcp.give(x.name, {})
                if host:  # of a program, which may make thousands; one of yours has it again when you open it again
                    self.ui = {k: v for k, v in self.ui.items() if not k.startswith(f"{x.name}:")}
                self.tell_clients("gone", name=x.name, spent=self.cost)
                if x.name != x.dir.name:
                    self._settle()
        if used:
            self._note_open()
        self._fill()

    def restart(self, s, why="you asked for it"):
        if s.proc and s.proc.returncode is None:
            s.why, s.closing, s.starts = why, None, s.starts[-1:]
            self._killpg(s.proc)
        elif s.status != "waiting" and not s.running:  # else it is starting anyway
            s.closing, s.starts, s.busy, s.halt = None, [], False, s.halt or bool(s.stopped)
            if s.begun:
                self._anew(s, why)
            self._status(s, "starting")
            self.launch(s, restarted=why)

    async def _watch(self):
        """Ping sessions, restart frozen ones, let finished agents go to sleep."""
        now = time.monotonic()
        while True:
            await asyncio.sleep(PING)
            self.look_at_files()
            try:
                self.look_at_mcp()
            except Exception as e:  # a damaged file must not end the pings
                self.log("look_at_mcp", e)
            before, now = now, time.monotonic()  # stands still while the computer sleeps
            late = now - before - PING  # if this process itself stood still, their answers are still to be read
            parents = {s.parent for s in self.sessions.values() if s.at_work}
            for s in list(self.sessions.values()):
                if s.unsaved:
                    self._save(s)
                if s.jobs and not s.running:
                    self._look_at_jobs(s)
                if s.proc is None or s.proc.returncode is not None or s.closing:
                    continue
                if s.parent and s.began and not s.ended:  # if lane is killed, one sees there how long it has worked
                    with contextlib.suppress(OSError):
                        os.utime(s.dir / "now.json", follow_symlinks=False)
                s.send("ping")
                s.pong += late
                if s.going:  # a reply may have become longer
                    self._note_now(s)
                if now - s.pong > self.settings["freezeSeconds"]:
                    s.pong = now
                    self._status(s, "frozen")
                    self.restart(s, f"it did not answer for {self.settings['freezeSeconds']} s, probably a long call into C code")
                elif s.reported and s.done_at and now - s.done_at > self.settings["idleAgentSeconds"] and not (s.jobs or s.timers or s.calls_for or s.name in parents):
                    s.done_at = None
                    self.spawn_task(self.end(s, "asleep"))

    def _needed(self, s):
        """There is something for it to do. It gets a process if it has none: as it sleeps, or was paused before it had one. If one ends just now, see _launch()."""
        if not s.running and (s.closing == "asleep" or s.status in ("paused", "waiting")):
            self._wake(s)

    def _wake(self, s):
        """Start an agent that has no process."""
        if s.closing:
            s.away = {"stopped": "it was stopped", "failed": "it had failed"}.get(s.status, "it had finished and went to sleep")
        s.closing, s.status, s.busy = None, "waiting", False
        self._fill()

    # -- messages from sessions ---------------------------------------------------------------------------------
    def _from_session(self, s, m):
        op = m.pop("op")
        handler = getattr(self, "on_" + op.replace(".", "_"), None)
        if handler is None:
            raise LookupError(f"unknown request {op}")
        if "rid" not in m:
            handler(s, m)
            return
        rid = m.pop("rid")

        async def answer():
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

        def never_ran(task):  # cancelled before its first step, so answer() could not say it
            if task.cancelled():
                s.calls.pop(rid, None)
                s.send("answer", rid=rid, **({"message": {"role": "assistant", "content": ""}, "finish": "stopped", "usage": {}} if op == "model" else {"error": "cancelled"}))

        s.calls[rid] = task = self.spawn_task(answer())
        task.set_name("aside" if m.get("aside") else op)
        task.add_done_callback(never_ran)

    def on_began(self, s, m):
        """Its Python runs. What it loads now, such as plugins, may take a while."""
        s.pong = time.monotonic() + 60

    def on_ready(self, s, m):
        s.pong = time.monotonic()
        s.python = f"{m['python']}, {s.python}"
        s.usage.setdefault("cost", 0.0)
        if (copy := Path(s.conf.get("fork") or "")).parent == self._at(s.parent or s.conf.get("source") or "") / "fork":  # it was made for this start
            with contextlib.suppress(OSError):
                at = os.open(copy.parent, os.O_DIRECTORY | os.O_NOFOLLOW)  # an agent writes there and could have made it a link
                shutil.rmtree(copy.name, ignore_errors=True, dir_fd=at)
                os.close(at)
        if s.busy:
            self._status(s, "working")
        else:  # whether an agent has finished shows with its next pong, which knows what it still waits for
            s.status, s.report = s.halted if s.halt else "idle", s.failed or s.report
            s.send("ping")
            if s.parent and s.reported:
                s.status, s.done_at = s.reported, time.monotonic()
            self.tell_clients("session", session=s.public())
            self._fill()
        self.tell_clients("ready", session=s.name)

    def on_crash(self, s, m):
        s.crash, s.why = ("", m["why"]) if m.get("why") else (m["error"], s.why)
        self.log(f"{s.name} crashed", str(m["error"]))

    def on_fault(self, s, m):
        self.log(f"{s.name} failed", str(m["text"])[:50_000])

    def guards(self):
        """{plugin file: the hooks with which it is a guard}, as sessions have last loaded them, also in an earlier lane."""
        try:
            return {str(k): [*map(str, v)] for k, v in config.read_json(config.user_dir() / "guards.json").items()}
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):  # none yet, or damaged
            return {}

    def on_guards(self, s, m):
        with contextlib.suppress(OSError, ValueError):  # for all projects: a plugin of the user is a guard also where it has never loaded
            config.rewrite(config.user_dir() / "guards.json", lambda text: config.put(text, [str(m["file"])], [*map(str, m["names"])] or None), mode=0o600)

    def on_kept(self, s, m):
        """A hook has kept a message from the agent."""
        kept = next((p for p in s.pending if p["op"] in ("user", "message") and p["text"] == m["text"]), None)
        self._arrived(s, lambda p: p is kept)
        if kept and kept["op"] == "user":
            self.unread(s, "user", kept["text"], kept["kw"]["id"])
            self.tell_clients("dropped", session=s.name)
        s.send("ping")  # its state may be the same as before

    def on_pong(self, s, m):
        s.pong = time.monotonic()
        for p in s.pending:  # since when it is neither in the conversation nor waiting to be read; an older copy of live/turn.py does not say what a hook has kept
            there = m["busy"] or p["op"] == "news" or p["kw"].get("name", "") in m["unread"] or p["op"] in SENT and not p.get("out") or p.get("runs") or p["kw"].get("window")
            p["missing"] = None if there else p["missing"] or s.pong
        dropped = [p for p in s.pending if p["missing"] and s.pong - p["missing"] > 2.5 * PING]  # time, as many pongs may come at once
        self._arrived(s, lambda p: p in dropped)
        if any(p["op"] == "user" for p in dropped):
            self.tell_clients("dropped", session=s.name)
        if s.done_at and m.get("quiet"):  # you run something in it
            s.done_at = s.pong
        changed = self._picture(s, m)
        self._note_now(s)
        if s.failed and s.status == "idle" and s.rests:  # nothing came that would have made it go on
            self._status(s, "failed")
        elif s.parent and s.status in ("idle", "done") and s.rests and not s.reported:
            self._status(s, "idle")
        elif s.status in ("paused", "stopped") and s.halted == "idle" and not s.closing:  # a command of yours has started something, which will wake it
            self._status(s, "idle", waiting=s.wakes)
        elif changed:
            self.tell_clients("session", session=s.public())
        self.flow(s)

    def _picture(self, s, m):
        """What its process says of itself. Returns whether that is news."""
        old, s.waking = (s.jobs, s.jobs_ended, s.timers, s.wakes, s.heard), m["waking"]
        s.jobs, s.jobs_ended, s.timers, s.wakes, s.heard = new = m["jobs"], m["ended"], m["timers"], m["waiting"], m["heard"]
        return old != new

    def on_status(self, s, m):
        self._picture(s, m)
        s.busy, s.stopping, s.failed = m["status"] == "working", False, (m.get("report") or "failed") if m["status"] == "failed" else None
        self._note_now(s)
        s.tries = s.tries if s.busy else 0
        status = s.halted if m["status"] == "stopped" else m["status"]
        if s.failed and s.waiting_for and not s.host:  # a program hears of it at once, and says itself what comes next
            status = "idle"
        self._status(s, status, m.get("report"), s.wakes)
        self.flow(s)

    def _status(self, s, status, report=None, waiting=0):
        if status == "idle" and s.parent and s.halt and not s.reported:  # who is held has not finished
            status = s.halted
        if status != s.status:
            s.since = time.time()
        s.status, s.wakes = status, waiting
        if report is not None:
            s.report = report
        if status == "working":
            if s.reported:
                self._note(s, status=status)
            s.reported, s.done_at, s.stopped = False, None, False
        if s.parent and (status in ("failed", "stopped") or status == "idle" and not s.waiting_for) and not s.reported:  # also if a message is on the way: that gets a report of its own
            return self._finished(s, None if status == "idle" else status)
        self.tell_clients("session", session=s.public())
        parent = self.sessions.get(s.parent)
        if parent and status != "idle" and not s.reported:
            parent.send("agent", name=s.name, status=status)
        if status == "paused":
            self._fill()

    def _finished(self, s, status=None):
        if status is None and s.conf.get("returns") is not None and not s.by_user:  # what you ask it yourself needs no form
            from lane.embed import UNFIT, checker

            try:
                s.report = s.data = json.dumps(checker(s.conf["returns"])[1](s.report or ""), ensure_ascii=False)
                s.unfit = 0
            except ValueError as e:
                s.unfit += 1
                if s.unfit < 3:
                    return self._send_message(s, UNFIT.format(e), s.parent)
                status, s.report, s.unfit = "failed", f"its answer does not fit: {e}\n\n{s.report}", 0
        s.status = s.reported = status or "done"
        s.done_at = time.monotonic()
        s.clock()
        self._note(s, status=s.status, report=s.report, data=s.data, told=False, began=s.began, ended=s.ended)
        self.tell_clients("session", session=s.public())
        parent = self.sessions.get(s.parent)
        by_user, s.by_user = s.by_user, False  # what you have stopped, or started yourself after it had reported, does not start a turn of the parent
        if parent and parent.closing in (None, "asleep"):
            news = self._news(s)
            self.post(parent, "agent", self._seen(news), by_user=by_user, **news)
        elif parent:
            self._tell_later(parent, s)
        self._fill()

    def _news(self, s):
        unread = sum(p["op"] == "message" and p["kw"]["sender"] == s.parent for p in s.pending)
        return {"name": s.name, "status": s.at_work and s.reported or s.status, "report": s.report or "", "data": s.data, "task": (s.task or "")[:200], "root": str(s.root), "tags": s.conf.get("tags") or [], "ended": s.ended,
                "sent": s.sent, "read": s.sent - unread}

    def post(self, s, op, text, /, **kw):
        """Send what must not get lost: kept until `text` is in the conversation, and sent again if the session dies before that."""
        was = s.status
        if s.halt and not s.busy and op in SENT and any(p["kw"].get("later") for p in s.queue):  # it goes on, in the order in which all of it was sent
            kw["later"] = True
        if op not in ("agent", "bash", "python") and not kw.get("window"):
            s.halt = s.stopped = False
        if s.halt and not s.busy and not s.queue and not kw.get("window"):  # there is no work to wait for
            kw["later"] = False
        s.keep(op, text, **kw)
        if op in SENT:
            self.flow(s)  # with what was held back until now
        else:
            s.send(op, **s.pending[-1]["kw"])
        self._needed(s)
        if op in SENT:
            self._unread(s)
        elif s.status != was:
            self.tell_clients("session", session=s.public())

    def _unread(self, s):
        """What the user has sent and `s` has not read has changed: on the screens, and on disk for a lane that goes on with the conversation."""
        rows = [{"op": p["op"], "text": p["text"], **{k: v for k, v in p["kw"].items() if k in ("id", "later", "full", "quiet") and v}}
                for p in s.pending if p["op"] in SENT and not (p.get("task") or p.get("runs"))]
        self.write(s, "unread.json", rows)
        if self._counts(s):
            self._note_open()
        self.tell_clients("session", session=s.public())

    def _keep_again(self, s):
        """What the user had sent and `s` had not read when lane ended. The messages wait until he writes to it, as looking at a conversation
        starts nothing; a command that had not begun by then does not run, and a program or an editor does not wait for any of it."""
        rows, yours = [], self.top(s) in self._yours()
        with contextlib.suppress(OSError, ValueError, RecursionError), self.file(s.dir / "unread.json", "r") as f:
            rows = json.load(f)
        with contextlib.suppress(TypeError, KeyError, AttributeError):  # the agent could have written there
            for x in rows:
                op, text, id = x.pop("op"), x.pop("text"), x.pop("id")
                if yours and op == "user":
                    s.keep(op, text, **x)
                    s.halt = True
                else:
                    self.unread(s, op, text, id)
        if rows:
            self._unread(s)

    def unread(self, s, op, text, id):
        """What the user had sent stays in the conversation as something that nobody has read, or that did not run."""
        self.block(s, {"id": id, "kind": "user", "text": SENT[op] + text, "state": "withdrawn", **({"by": "user"} if op != "user" else {})})

    def open(self, s):
        """What the user has sent and `s` has not begun to read, so he can still take it back."""
        return [p for p in s.pending if p["op"] in SENT and not (p.get("task") or p.get("read"))]

    @staticmethod
    def plain(p):
        """Is it a message that can become one with others? What begins with a command would be none any more."""
        return p["op"] == "user" and p["text"][:1] not in ("/", "!", ">")

    def take_back(self, s, its):
        """These, of open(), go back to the user: the text, as he wrote it, and since when he waits."""
        self.recall(s, its)
        s.pending = [p for p in s.pending if p not in its]
        if its:
            self._unread(s)
            self.flow(s)
        return {"text": "\n".join(SENT[p["op"]] + p["text"] for p in its), "time": min((p["time"] for p in its), default=None)}

    def recall(self, s, its):
        """The process of `s` is not to read these any more. What it has made of them by now it asks about before it does, see on_read()."""
        its = [p for p in its if p.get("out")]
        for p in its:
            s.recalled |= {p["kw"]["id"], p.pop("shown", p["kw"]["id"])}
            p.pop("block", None)
            self.n += 1
            p["kw"]["id"], p["out"] = f"sent-{self.run_id}-{self.n}", None
        if its and not any(p.get("out") for p in self.open(s)):  # else those that stay go on waiting there
            s.send("unqueue")

    @staticmethod
    def _due(s, p):
        """Does the process of `s` get this at once, not when the agent has finished or goes on?"""
        return not p["kw"].get("later") and not (s.halt and p["op"] == "user")

    @staticmethod
    def _hand(s, its):
        """Give these to the process of `s`. It reads the messages among them together, as it waits for the last one."""
        last = next((p for p in reversed(its) if p["op"] == "user"), None)
        for p in its:
            sent = s.send(p["op"], **p["kw"], **({"more": True} if p["op"] == "user" and p is not last else {}))
            if p["op"] in SENT:
                p["out"] = sent

    def flow(self, s):
        """Hand on what the user has sent: at once, or, what was sent for later, when the agent has finished: all messages up to the next command, or
        that command. Nothing of it to an agent that is held back. A command of the interface goes to a window that shows the conversation."""
        self._hand(s, [p for p in s.queue if self._due(s, p)])
        if s.halt or s.busy or s.waking or s.stopping or s.closing or s.heard != s.told or not s.alive or s.status in ("waiting", "starting") or any(p.get("out") for p in s.pending):
            return
        if messages := list(itertools.takewhile(lambda p: p["op"] == "user", s.queue)):
            return self._hand(s, messages)
        for p in s.queue[:1]:
            if not p["kw"].get("window"):
                self._hand(s, [p])
            elif there := [c for c in self.clients if c.shows == s.name and c.answers]:
                p["out"] = c = p["from"] if p["from"] in there else there[0]
                p["read"] = True
                c.send("ui.do", session=s.name, command=p["text"], id=p["kw"]["id"])

    def ran(self, s, test, again=False):
        """A window has run a command of its own that had waited, or, again=True, shows something else by now."""
        its = [p for p in s.pending if p["kw"].get("window") and p.get("out") and test(p)]
        for p in its:
            p["out"] = p["read"] = None
        self._arrived(s, lambda p: p in its and not again)
        again or self.flow(s)

    def on_read(self, s, m):
        """It is about to read or run these. Returns which of them were taken back."""
        its = [p for p in s.pending if p.get("shown") in m["ids"] or p["kw"].get("id") in m["ids"]]
        for p in its:
            p["read"], p["runs"] = True, p["op"] in ("bash", "python")
            s.done_at = s.done_at and time.monotonic()  # it rests from the end of this on
        self._arrived(s, lambda p: p in its and p["op"] == "command")  # a message is read when it is in the conversation
        if any(p["runs"] for p in its):
            self._unread(s)
        return {"back": [x for x in m["ids"] if x in s.recalled]}

    def on_message(self, s, m):
        s.begun, s.spoken = True, s.spoken or m["message"].get("role") == "user"
        size = self.write(s, "messages.jsonl", m["message"])
        if "reset" in m["message"]:  # until the provider counts again
            s.context = size // 4
            self.tell_clients("session", session=s.public())
        if s.lost and m["message"].get("role") == "user" and past.LOST in str(m["message"].get("content")):  # it reads there which jobs have ended
            s.lost = []
            self._note_now(s)
        if s.pending and m["message"].get("role") in ("user", "tool"):
            lines, ids = f"\n{m['message'].get('content')}\n", m["message"].get("blocks") or ()
            there = lambda p: p.get("shown") in ids if p["op"] in SENT else p["kw"]["id"] in m["news"] if p["op"] == "news" and "news" in m else f"\n{p['text']}" + "\n" * (p["op"] != "agent") in lines  # noqa: E731
            for p in [p for p in s.pending if p["op"] == "user" and there(p)]:
                self.block(s, {k: v for k, v in p["block"].items() if k != "state"})  # here, where the agent reads it
                parent = self.sessions.get(s.parent)
                if not parent:
                    s.halt = False  # what you had said before the stop is answered after it
                elif not p.get("task"):
                    self._told_too(parent, s, p["text"])
            self._arrived(s, there)

    def on_through(self, s, m):
        """What the user ran is over, or goes on in the background."""
        self._arrived(s, lambda p: p.get("runs") and p["kw"]["id"] == m["id"])

    def on_news(self, s, m):
        """It has something for the agent to read with its next step, or other than before."""
        self._arrived(s, lambda p: p.get("ran") == m["about"])
        if p := next((p for p in s.pending if p["op"] == "news" and p["kw"]["id"] == m["id"]), None):
            p["text"], p["kw"] = m["text"], m
        else:
            s.keep("news", m["text"], **m)
        self._note_now(s)

    def on_forget(self, s, m):
        """The agent has looked at these itself."""
        self._arrived(s, lambda p: p["op"] == "news" and p["kw"]["id"] in m["ids"])
        self._note_now(s)

    def tell_agent(self, s, text, about="hold()", **more):
        """`s` reads this with its next step; it starts no turn."""
        self.n += 1
        s.keep("news", text, id=f"sup-{self.run_id}-{self.n}", text=text, wake=False, later=False, about=about)
        s.pending[-1] |= more
        s.send("news", **s.pending[-1]["kw"])

    def _told_too(self, parent, s, text):
        """The agent that started `s` hears what the user has written to it: once, if he has written it to several of its agents."""
        its = next((p for p in parent.pending if p.get("wrote") == text), {"names": []})
        names = [*its["names"], s.name]
        if its["names"]:
            self._arrived(parent, lambda p: p is its)
            parent.send("forget", ids=[its["kw"]["id"]])
        self.tell_agent(parent, f"[the user wrote to your agent{'s' * (len(names) > 1)} {', '.join(names)}: {text}]", wrote=text, names=names)

    def write(self, s, name, row):
        """Append a row to a file of its conversation; one that is no .jsonl has only this row. What cannot be written, as on a full disk,
        stays in s.unsaved until it can: _watch() tries again. Returns the bytes of the row."""
        rows = s.unsaved.setdefault(name, [])
        if not name.endswith(".jsonl"):
            rows.clear()
        rows.append((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        size = len(rows[-1])
        self._save(s)
        return size

    def _save(self, s):
        """Write what its conversation has new, only whole rows. The user is told once that this does not work, and in the same place when it does again."""
        wrong = None
        for name, rows in list(s.unsaved.items()):
            try:
                with self.file(s.dir / name, "a" if name.endswith(".jsonl") else "w") as f:
                    while rows:
                        size = os.fstat(f.fileno()).st_size
                        if os.write(f.fileno(), rows[0]) < len(rows[0]):
                            os.ftruncate(f.fileno(), size)
                            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                        del rows[0]
                del s.unsaved[name]
            except OSError as e:
                wrong = e.strerror or str(e)
        if wrong and not s.warned:
            self.n += 1
            s.warned = f"sup-{self.run_id}-{self.n}", wrong  # before the block, which has to be written, too
            self.block(s, {"id": s.warned[0], "kind": "notice", "level": "error", "unsaved": wrong, "text": f"the conversation cannot be saved: {wrong}. What follows is lost if it ends before that works again"})
        elif s.warned and not wrong:
            (id, wrong), s.warned = s.warned, None
            self.block(s, {"id": id, "level": None, "unsaved": False, "text": f"the conversation could not be saved for a while: {wrong}. Now all of it is"})
            self._note_open()

    def _arrived(self, s, test):
        """Forget what is pending and passes the test: it is in the conversation, or was dropped."""
        gone, s.pending = [p for p in s.pending if test(p)], [p for p in s.pending if not test(p)]
        for p in gone:
            if p["op"] == "agent" and p["kw"]["name"] in self.sessions:
                self._note(self.sessions[p["kw"]["name"]], told=True)
        if any(p["op"] in SENT for p in gone):
            self._unread(s)

    def on_block(self, s, m):
        b = m["block"]
        sent = b.pop("sent", None)
        for p in s.pending if sent and b.get("by") else ():
            if p["kw"].get("id") == sent:
                p["ran"] = b["id"]
        if sent in s.recalled:
            s.recalled.add(b["id"])
        elif b.get("kind") == "user" and "text" in b and (p := next((p for p in s.pending if p["op"] == "user" and p.get("out") and "shown" not in p and sent == p["kw"]["id"]), None)):
            p["shown"], p["block"] = b["id"], b  # it is shown when it is read, see on_message()
        elif b.get("kind") == "user" and b.get("state") in ("withdrawn", "seen"):
            pass  # that is known here; an older copy of live/turn.py also says when it was seen
        else:
            self.block(s, b)

    def block(self, s, b):
        """Store a block and show it to all clients."""
        b = valid(b)
        if "id" not in b:
            self.n += 1
            b["id"] = f"sup-{self.run_id}-{self.n}"
        if b["id"] in s.cut:  # a call that was cut goes on in the background
            return
        if "pane" in b:  # it is replaced as a whole and often: it has a file of its own
            self._pin(s, b)
        else:
            if new := b["id"] not in s.blocks:
                b = {"time": int(time.time()), **b}
            s.blocks[b["id"]] = {**s.blocks.get(b["id"], {}), **b}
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

    def close_pane(self, s, id, closed=True):
        """The user has closed it, or wants it back."""
        if (b := s.blocks.get(id)) and "pane" in b and b.get("closed", False) != closed:
            self.block(s, {**b, "closed": closed})

    def _pin(self, s, b):
        old = s.blocks.get(b["id"]) or {}
        b.setdefault("time", old.get("time") or time.time())
        if old.get("closed") and "closed" not in b:
            b["closed"] = True  # only something in it has changed; what is shown again says "closed": False
        name = f"pane/{hashlib.sha256(b['id'].encode()).hexdigest()[:16]}.json"
        if b.get("state") == "gone":
            s.blocks.pop(b["id"], None), s.unsaved.pop(name, None)
            with contextlib.suppress(OSError):
                (s.dir / name).unlink(missing_ok=True)
        else:
            s.blocks[b["id"]] = b
            self.write(s, name, b)
            if s.done_at and not b.get("closed"):  # while something goes on in its pane it does not go to sleep
                s.done_at = time.monotonic()

    def on_waited(self, s, m):
        """It has the report of an agent from wait()."""
        self._arrived(s, lambda p: p["text"] == self._seen(m))

    def on_restart(self, s, m):
        self.restart(s, "it asked for it")

    def on_notify(self, s, m):
        about = {"session": s.name, "text": m["text"], "title": m["title"], "urgent": m.get("urgent", False)}
        if self.top(s).host:  # the program hears it
            return self.tell_clients("notify", **about)
        self.tell_person(**about)
        self._desktop(m["title"], m["text"], m.get("urgent"))

    def _desktop(self, title, text, urgent=False):
        """A notification of the system, unless a terminal shows lane, or `lanes` lists it: they tell you themselves."""
        if not any(c.shows or c.tells for c in self.clients) and (cmd := desktop.command(f"{title} · {self.root.name}", text, urgent)):
            self.spawn_task(self._quiet_run(*cmd))

    async def _quiet_run(self, *cmd):
        with contextlib.suppress(OSError, TimeoutError):
            p = await asyncio.create_subprocess_exec(*cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await asyncio.wait_for(p.wait(), 5)

    def on_ui_set(self, s, m):
        if m["name"] in [f"commands:{n}" for n in (s.name, *s.was)]:
            s.commands = m["value"]
            return self._commands(s)
        if m["name"] in [f"words:{n}" for n in (s.name, *s.was)]:  # the commands follow
            s.words = m["value"]
            return None
        self.ui[f"{s.name}:{m['name']}"] = m["value"]
        self.tell_clients("ui.set", session=s.name, name=m["name"], value=m["value"])

    def on_ui_do(self, s, m):
        self.tell_clients("ui.do", session=s.name, command=m["command"])

    async def on_ask(self, s, m):
        try:
            answer = await self.ask(s.name, m["question"], m.get("options") or [], free=True)
        except Declined:
            return {"answer": None, "declined": True}
        if answer is not None and not self.top(s).host:  # the cell that asked may show it nowhere
            self.block(s, {"kind": "notice", "text": f"{m['question']}\n→ {answer}"})
        return {"answer": answer}

    def _questions(self, s):
        """What `s` asks the user now, as something that ends with its process."""
        return [f"the question {textwrap.shorten(a['question'], 80, placeholder=' …')!r}" for a in self.asks.values() if a["session"] == s.name and a["free"] and not a["answer"].done()]

    def _cancel(self, s):
        """Its process ends, and so do its requests."""
        s.lost += self._questions(s)
        for t in list(s.calls.values()):
            t.cancel()

    async def ask(self, session, question, options=(), free=False, form=None, **about):
        """Ask the user, who may come later, or the program an agent is embedded in. None if that takes no questions.
        The question is open until it is answered or this is cancelled, as whoever asks has ended. free: an agent asks, so words of the user's own are an answer, too.
        form: see mcp_host.Form; its fields are one question, which is open until the form is over. about: field, wrong: which one, and whether the last answer to it was refused;
        sign, it is a sign-in, see McpHost.sign_in; server, the MCP server that needs a permission."""
        top = self.top(self.sessions[session]) if session in self.sessions else None
        host = top.host if top else None
        if not (host in self.clients and top.conf.get("answers") if host else not self.private or any(c.answers for c in self.clients)):
            return None
        fut, a = asyncio.get_running_loop().create_future(), next((a for a in self.asks.values() if form and a["form"] is form), None)
        if new := a is None:
            self.n += 1
            a = self.asks[f"ask-{self.n}"] = {"id": f"ask-{self.n}", "session": session, "maybe": [], "free": free, "host": host, "form": form, "early": []}
        a.update(question=question, options=list(options), answer=fut, **about)
        if form:
            a["session"], a["maybe"] = self._callers(form)
            form.changed = lambda: self._form(a)
        self.tell_clients("ask", host, **self.shown_ask(a))
        if new and not host:
            self._desktop(f"{a['session'] or 'lane'} asks", question)
        if about.get("wrong"):
            a["early"].clear()  # they were not for this field
        elif a["early"]:
            fut.set_result(a["early"].pop(0))
        try:
            return await fut
        finally:
            if not form:
                self._asked(a)

    def _asked(self, a):
        self.asks.pop(a["id"], None)
        self.tell_clients("asked", a["host"], id=a["id"])

    @staticmethod
    def shown_ask(a):
        return {k: v for k, v in a.items() if k not in ("answer", "host", "form", "early")}

    def _callers(self, form):
        """(agent, agents): whose question a form of an MCP server is, or whose it may be. Who talks to an embedded agent may be a stranger, so it is not told."""
        its = {*form.calls.values()} - {None}
        mine = [n for n, s in self.sessions.items() if s in its and not self.top(s).host]
        return (mine[0], []) if mine and len(its) == 1 else (None, mine)

    def _form(self, a):
        """A call that this form may be for has ended, or the form."""
        if a["form"].over:
            self._asked(a)
        elif (now := self._callers(a["form"])) != (a["session"], a["maybe"]):
            a["session"], a["maybe"] = now
            self.tell_clients("ask", **self.shown_ask(a))

    def answer(self, a, answer):
        """None: the user declines it; a program that answers for its agent gives it just that. False if it has an answer already."""
        if a["answer"].done():
            if "field" in a:  # typed ahead, for the next one
                a["early"].append(answer or "")
            return "field" in a
        if answer is None and a["free"] and not a["host"]:
            a["answer"].set_exception(Declined())
        else:
            a["answer"].set_result(answer if answer is not None else None if a["options"] or a["free"] else "")  # so that who asked knows that somebody was there
        return True

    async def on_host(self, s, m):
        """An agent calls a function of the program it is embedded in. A client answers with `result`."""
        c = self.top(s).host
        if c not in self.clients:
            raise RuntimeError(f"{m['tool']} is gone: the program that offered it is no longer connected")
        self.n += 1
        cid = f"call-{self.n}"
        c.calls[cid] = fut = asyncio.get_running_loop().create_future()
        c.send("call", id=cid, session=s.name, tool=m["tool"], args=m.get("args") or [], kwargs=m.get("kwargs") or {})
        try:
            return await fut
        except asyncio.CancelledError:
            c.send("call.end", id=cid)
            raise
        finally:
            c.calls.pop(cid, None)

    # -- agents ---------------------------------------------------------------------------------------------------------
    def on_spawn(self, s, m):
        if s.closing or s.stopping:
            raise RuntimeError(f"agent {s.name} is being stopped")
        if m.get("model") and not self.find_model(m["model"]):
            self.registry.find(m["model"])  # says why, and what is close
        root, tags = Path(s.root, m.get("root") or ""), words(m.get("tags"))
        task, returns = m["task"], m.get("returns")
        if returns is not None:  # {} is a schema, too
            from lane.embed import checker, wanted

            checker(returns)  # says what is wrong with it
            task += wanted(returns)
        a = self.new(m["name"], task, s.name, root, tags=tags, returns=returns, **{k: m[k] for k in ("model", "thinking", "lib", "fork") if m.get(k)})
        self.block(s, {"kind": "agent", "name": a.name, "task": m["task"], "tags": tags})
        self._note(a, task=task, tags=tags, root=str(a.root), model=a.model, thinking=a.thinking, **{k: m.get(k) for k in ("fork", "returns")})
        return {"name": a.name, "tags": tags, "status": a.status}

    def on_tell(self, s, m):
        return {"result": self.deliver(self._known(s, m["name"]), s.name, m["text"])}

    def _known(self, s, name):
        known = {x.name: x for x in self.known_to(s)}
        if name not in known:
            raise LookupError(f"no agent {name!r}; there are {', '.join(known)}")
        return known[name]

    def steer(self, s, text, later=False, **more):
        """You write to an agent. One that has ended comes back for it; the agent that started it hears of it when it reads that, see on_message().
        full: what the agent reads in place of the text."""
        if s.reported == "done":
            s.by_user = True  # what it does now is between you and it
        self._again(s)
        self._reopen(s)
        self.post(s, "user", text, later=later, **more)

    def _again(self, s):
        """It gets new work, so its report does not count any more."""
        if s.reported:
            self._note(s, status="working")
        s.reported = False

    def reach(self, s, op, **kw):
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

    def _reopen(self, s):
        """An agent that was stopped, or whose process does not run any more, sleeps from now on: a message brings it back."""
        if s.closing not in (None, "asleep") and not s.parent:
            raise RuntimeError(f"agent {s.name} was ended ({s.closing})")
        if s.closing not in (None, "asleep") or s.status == "failed" and not s.running:
            s.halt = s.halt or s.status == "failed"  # what you look at in it does not make it go on, a message does
            s.closing, s.starts = "asleep", []

    async def stop_turn(self, s, below=False, hold=False, own=True, why="by the user"):
        """Stop the current turn. What the agent has started goes on, and wakes it when it ends. hold=True: only a message does; that is
        also so for a program, which says itself what comes next, unless it has by now, and for an agent that has not begun.
        below=True: also end the agents below it. own=False: not what the user has begun by hand; and with nothing to hold back it is not paused.
        why: what the agent reads behind "stopped"."""
        waits = own or s.waiting_for or s.timers
        s.stopped = "paused" if hold else True
        s.halt = s.halt or hold or bool(s.host and not self.open(s)) or s.status in ("waiting", "starting") and bool(s.parent)
        if s.halt:
            self.recall(s, [p for p in self.open(s) if p["op"] == "user"])
        if s.halt and s.at_work and s.status != "working" and waits:
            self._status(s, s.halted)
        for t in list(s.calls.values()):
            if t.get_name() == "model":
                t.cancel()
        if not s.send("stop", hold=s.halt, own=own, why=why) and s.busy:  # its process has just ended by itself: the next one does not go on with the work
            s.pending, s.busy = [p for p in s.pending if p["text"] != GO_ON], False
        for a in [a for a in self.asks.values() if hold and own and a["session"] == s.name]:  # who is paused does not wait for you, also not with what it runs in the background
            self.answer(a, None)
        s.send("ping")
        s.stopping = s.busy  # until it has, it starts no more agents
        agents = self.family(s)[1:] if below else []
        await asyncio.gather(*(self.stop_agent(c, why) for c in agents))

    async def delete(self, name):
        """End a conversation, if it is open, and set its folder aside."""
        if name in self.sessions:
            await self.drop(self.sessions[name])
        if re.fullmatch(r"[\w-]+", name) and (self.home / "s" / name).is_dir():
            d = self._folder(name)
            if (lock := _lock(d)) is None:
                raise RuntimeError(f"the conversation {name} is open in another program")
            _set_aside(d)
            os.close(lock)

    async def stop_agent(self, s, why):
        """End an agent for good; the one that started it is told. Of what it has not read, only its task and news of its agents wait for it."""
        for p in self.open(s):
            self.unread(s, p["op"], p["text"], p["kw"]["id"])
        s.pending, s.once = [p for p in s.pending if p["op"] in ("agent", "news") or p.get("task")], []
        self._unread(s)
        await self.end(s, "stopped")
        if s.closing != "stopped":  # you wrote to it in the meantime
            return
        if not s.reported:
            s.by_user = s.by_user or why != "by you"  # who has started it hears of that with its next turn: it need not replace what you do not want
            last = next((b["md"] for b in reversed(s.blocks.values()) if b["kind"] == "text" and b.get("md")), "")
            self._status(s, "stopped", f"stopped {why}" + (f"; its last words: {last}" if last else ""))

    def deliver(self, a, sender, text):
        """A message from one agent to another; wakes a sleeping one."""
        if a.closing not in (None, "asleep"):
            raise RuntimeError(f"agent {a.name} was {a.closing}")
        self._again(a)
        if sender == a.parent:
            a.sent, a.by_user = a.sent + 1, False
        self._send_message(a, text, sender)
        return "sent"

    def _send_message(self, a, text, sender):
        self._reopen(a)  # one that failed may have no process any more
        self.post(a, "message", text, sender=sender, text=text)

    async def on_agent_stop(self, s, m):
        a = self.sessions.get(m["name"])
        if a is None or a.parent != s.name:
            raise LookupError(f"{m['name']!r} is not one of your agents")
        await asyncio.shield(self.spawn_task(self.stop_agent(a, "by you")))  # it is finished also if `s` ends or stops waiting
        return {}

    def on_agent_list(self, s, m):
        if name := m.get("name"):  # one, with its whole report
            x = self._known(s, name)
            return {"agents": [{**x.public(), "report": x.report or "", "data": x.data}]}
        if m.get("own"):
            return {"agents": [s.public()]}
        return {"agents": [x.public() for x in self.known_to(s)]}

    # -- models ------------------------------------------------------------------------------------------------------------
    def find_model(self, name):
        if self.fake_model:
            return {"provider": "demo", "id": name or "demo", "contextWindow": 128000, "maxTokens": 8000, "cost": {}}
        from lane.providers import ProviderError

        try:
            return self.registry.find(name) if name and self.registry else None
        except ProviderError:
            return None
        finally:
            if self.registry and self.registry.seen is not self.read:
                self._models_changed()

    def _models_changed(self):
        """models.json counts as soon as it is saved, and so do its mistakes."""
        before, self.read, self.wrong = self.wrong, self.registry.seen, self.registry.problems
        for p in self.wrong:
            if p not in before:
                self.tell_clients("notify", session=None, title="lane", text=p, urgent=False)
        for s in self.sessions.values():
            s.send("config", config=s.choice()["config"], turn={})
            self.tell_clients("session", session=s.public())

    def on_think(self, s, m):
        """The agent asks about its thinking level, or chooses the one of its next turn."""
        if len(s.public()["levels"]) < 2:
            return {"text": "this model has no thinking levels"}
        if m.get("thinking"):
            self.think(s, m["thinking"])
            s.send("config", **s.choice())
            self.block(s, {"kind": "notice", "text": f"the agent chose thinking: {s.public()['thinking']}, from its next turn"})
            self.tell_clients("session", session=s.public())
        p = s.public()
        now, c = p["thinking"], p["change"] or {"from": p["thinking"], "rereads": []}
        text = f"thinking: {now}" + (f" from your next turn, {c['from']} until then" if now != c["from"] else "") + f"; there are {', '.join(p['levels'])}."
        if c["rereads"]:
            what = "This change" if now in c["rereads"] else f"Changing to {', '.join(c['rereads'])}"
            text += f" {what} makes the model read the whole conversation again (about {c['tokens']:,} tokens" + (f", ${c['cost']:.2f})" if c["cost"] else ")")
            text += f"; me.thinking = {c['from']!r} takes it back." if now != c["from"] and now in c["rereads"] else "."
            text += " For one hard question use agent(question, thinking=...): it starts with an empty conversation."
        return {"text": text}

    def on_models(self, s, m):
        """The agent asks which models there are, or chooses its own."""
        if m.get("choose"):
            model = self.find_model(m["choose"]) or self.registry.find(m["choose"])  # the second says why not
            s.model = f"{model['provider']}/{model['id']}"
            s.send("config", **s.choice())
            self.block(s, {"kind": "notice", "text": f"the agent chose the model {s.model}"})
            self.tell_clients("session", session=s.public())
        return {"model": s.model, "models": [f"{x['provider']}/{x['id']}" for x in self.registry.list(available=True)] if self.registry else []}

    def think(self, s, wanted):
        """Set the level of an agent. As long as its model does not offer it, the nearest one counts, see public()."""
        from lane.providers import level

        level({}, wanted)  # says so if there is no such level
        s.thinking = wanted

    def on_cancel(self, s, m):
        t = s.calls.get(m["target"])
        if t:
            t.cancel()

    async def on_model(self, s, m):
        """One model call; if it fails, what kind of trouble it was is kept for the clients."""
        s.trouble = None
        try:
            return await self._model(s, m)
        except Exception as e:
            s.trouble = getattr(e, "kind", None)
            raise

    async def _model(self, s, m):
        """Key, spending cap, retries, streaming to the clients."""
        body, bid, shown = {**m["body"]}, m.get("block"), m.get("block") or m.get("note")  # note: a block that says only why it takes long
        if bid and s.halt:  # its turn began by itself
            return {"message": {"role": "assistant", "content": ""}, "finish": "stopped", "usage": {}}
        name = body.get("model") or s.model
        if not name and not self.fake_model:
            raise Refused("model", "no model is chosen. Use /model to pick one and /login to store a key; without a model you can still work by hand (!command, >python)")
        model = self.find_model(name)
        if model is None:
            self.registry.find(name)  # says why, and what is close
        model = {**model, "contextWindow": s.window(model)}
        got, came = ({"text": "", "reasoning": "", "tool": ""} for _ in range(2))  # of this try; what you see, which stays until another one brings more
        if bid:
            s.half = bid, came

        def emit(kind, text):
            again = any(came.values()) and not any(got.values())
            if again:
                came.update(text="", reasoning="", tool="")
            if kind in got:
                got[kind] += text
                came[kind] += text
            if bid:
                self.delta(s, bid, **({"reset": True} if again else {}), **{kind: text})

        def half():
            """What came of a reply that did not reach its end."""
            return {"role": "assistant", "content": came["text"], **({"reasoning_content": came["reasoning"]} if came["reasoning"] else {})}

        chosen, its = s.model, bool(shown) and body.get("model") in (None, s.model)  # is it a request of the conversation, to the model that is chosen for it?
        moved = lambda: its and s.model != chosen  # noqa: E731 - the user has chosen another one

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
                    self.tell_clients("session", session=s.public())
                seen = s.context if bid and now == before and (model.get("cost") or {}).get("cacheRead") else 0
                reply = await self._attempts(s, model, body, emit, got, seen, shown, moved, once=m.get("once"))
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
            if new and (s.window(new) or math.inf) < (body.get("used") or 0):  # its process shortens the conversation first
                raise error(new, "context", f"it has {body['used']:,} tokens, and {s.window(new):,} fit")
            return await self._model(s, {**m, "body": {**m["body"], "model": s.model}} if its else m)
        usage = reply.get("usage") or {}
        if not usage.get("output") and not self.fake_model:  # the provider did not say; do not count it as free
            m = reply["message"]
            usage = self._guess(model, body, {"text": m.get("content") or "", "reasoning": m.get("reasoning_content") or "", "tool": json.dumps(m.get("tool_calls") or "")}, known=usage)
        self._book(s, usage, body if bid else None)
        if bid and s.refused and s.context > s.refused[2]:  # so it was not the length
            self._fits(s, model, None)
        reply["message"]["model"] = f"{model['provider']}/{model['id']}"
        return reply

    def _image(self, path):
        """Where a picture is now: its name says what is in it, and the folder it is in may have got another name, see rename()."""
        p = Path(path)
        return p if p.exists() else next((self.home / "s").glob(f"*/images/{glob.escape(p.name)}"), p)

    def _with_pictures(self, model, body):
        """The messages name their pictures by path in .lane; the model gets what is in the files, if it reads pictures."""
        out = []
        for m in body["messages"]:
            paths, m = m.get("images") or [], {k: v for k, v in m.items() if k != "images"}
            for p in paths if "image" in (model.get("input") or []) else ():
                try:
                    with self.file(self._image(self.home / p), "rb") as f:
                        data = f.read()
                    m.setdefault("images", []).append({"mime": mimetypes.guess_type(p)[0], "data": base64.b64encode(data).decode()})
                except OSError:
                    m["content"] = f"{m['content']}\n[the picture {p} is gone]"
            out.append(m)
        return {**body, "messages": out}

    def _fits(self, s, model, n):
        """The provider has refused a request of `n` tokens of this conversation, so no more fit; None: it has taken more than that since."""
        s.refused = n and (f"{model['provider']}/{model['id']}", (self.find_model(f"{model['provider']}/{model['id']}") or {}).get("contextWindow"), n)
        s.send("config", config=s.choice()["config"], turn={})  # before the answer, after which its process shortens the conversation
        self.tell_clients("session", session=s.public())

    def delta(self, s, bid, **more):
        """Something has come for a block, or why nothing does; not for one that was cut meanwhile, which the clients no longer have."""
        if bid not in s.cut:
            self.tell_clients("delta", session=s.name, block=bid, **more)

    @contextlib.contextmanager
    def _says(self, s, bid, **why):
        """Tell the clients why a reply does not come yet, also those that come meanwhile, and then that this is over."""
        if bid:
            s.notes[bid] = why
            self.delta(s, bid, **why)
        try:
            yield
        finally:
            if bid:
                s.notes.pop(bid, None)
                self.delta(s, bid)

    async def _wait(self, seconds, sooner):
        """So long, or until sooner() is true."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not sooner():
            await asyncio.sleep(min(left, 0.2))

    async def _room(self, s, model, body, top, shown, moved):
        """Set the worst cost of this call aside, as soon as the caps leave room for it. If only you can make room, by raising the cap, it waits
        for that, too. None if the model is to be looked up again: you chose another one meanwhile, or gave this one a price."""
        waits, name, price = False, f"{model['provider']}/{model['id']}", lambda m: (m.get("cost"), m.get("free"))
        try:
            while True:
                caps, note = self._caps(top), "The spending cap has no room for one more call now. This one waits until a running one has ended."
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
                            self.on_notify(s, {"title": "lane", "text": f"{e}. The agents wait until then.", "urgent": True})
                with self._says(s, shown, note=note):
                    while caps == self._caps(top):
                        await asyncio.sleep(0.2)
                        if moved() or price(self.find_model(name) or model) != price(model):
                            return None
        finally:
            self.capped -= waits

    async def _attempts(self, s, model, body, emit, got, seen, shown, moved, once=False):
        """The reply, or None if it was to be tried again and has to look for room under the cap again, or moved(): the user chose another model for this conversation.
        seen: so many tokens the provider has cached, as far as we know; once: it is not tried again."""
        if self.fake_model:
            return await self.fake_model(s, body, emit)
        from lane.providers import ProviderError, stream

        r, full = self.settings["retry"], await asyncio.to_thread(self._with_pictures, model, body)
        most, tries = r["maxAgentDelayMs"] / 1000, r["maxRetries"] if r["enabled"] and not once else 0
        for n in range(1 + tries):
            signed = self.signed[model["provider"]]
            try:
                key = await asyncio.to_thread(self.registry.key, model)
                return await stream(model, full, key, emit, timeout=self.settings.get("httpIdleTimeoutMs", 600000) / 1000)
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
                            raise Refused("cap", f"spending cap: {used}, too much to try again after: {e}") from None
                if not e.retry or n >= tries or (e.after or 0) > max(most, 60):  # before that it would only refuse again
                    raise
                got.update(text="", reasoning="", tool="")
                wait = e.after if e.after is not None else min(r["baseDelayMs"] / 1000 * 2**n, most)
                wait *= random.uniform(1, 2)  # many agents that were refused together must not come back together
                with self._says(s, shown, note=f"{e.what} Trying again", again=time.time() + wait):
                    await self._wait(wait, lambda was=signed: moved() or self.signed[model["provider"]] != was)  # or there is another key
                if over or moved():
                    return None

    def _caps(self, top=None):
        """[(cap, how much of it is used, how much is set aside, what to do, does somebody sit there who can?)] of this lane and of the agent `top` with all below it."""
        yours = bool(top) and not (top.host or top.editor)
        hint = "Raise it with /cap" if yours or not top else "It is spendingCap in the settings" if self.private else "It is that of the lane that runs in this project; /cap there raises it"
        caps = [(self.settings.get("spendingCap"), self.spent, self.reserved, hint, yours)]
        if top and top.conf.get("cap") is not None:
            caps.append((top.conf["cap"], sum(x.usage["cost"] or 0 for x in self.family(top)), top.held, "It is the limit of this conversation", False))
        return [c for c in caps if c[0] is not None]

    def _reserve(self, model, body, top=None):
        """Refuse a call that could go over the cap of this lane or of the agent `top`; otherwise set its worst cost aside.
        None: there is no room as long as others run, which seldom need what is set aside for them."""
        caps = self._caps(top)
        if not caps or self.fake_model or model.get("free"):
            return 0.0
        cost = model.get("cost") or {}
        if not cost.get("output"):
            raise Refused("cap", f"there is a spending cap, but no price is known for {model['id']}; add its cost to models.json or remove the cap", all(c[4] for c in caps))
        peak, size = (cost.get("peak") or {}).get("factor", 1), _size(body) / 3
        rates = max([cost, *[t for t in cost.get("tiers") or [] if size > t["inputTokensAbove"]]], key=lambda t: t["output"])
        read, price = peak * size * max(rates.get("input") or 0, rates.get("cacheWrite") or 0) / 1e6, peak * rates["output"] / 1e6
        most = max(1, int(min(body.get("max_tokens") or math.inf, model.get("maxTokens") or 16384)))
        left = min(cap - spent - aside for cap, spent, aside, *_ in caps) - read
        out = min(most, max(16000, int(left / 4 / price)))  # a quarter of what is left, so that others can work beside it
        worst = read + out * price
        for cap, spent, _, hint, yours in caps:
            if spent + worst > cap:
                raise Refused("cap", f"spending cap: ${_money(spent)} of ${_money(cap)} used, and this call could cost up to ${_money(worst)}. {hint}", yours)
        if any(spent + aside + worst > cap for cap, spent, aside, *_ in caps):
            return None
        body["max_tokens"] = out
        self.reserved += worst
        if top:
            top.held += worst
        return worst

    def _guess(self, model, body, got, seen=0, known=None):
        """A stopped call reports no usage; estimate it so that the cap stays honest. The input may be `known`, or a part of it `seen` before."""
        from lane.providers import cost

        read = {k: (known or {}).get(k) or 0 for k in ("input", "cached", "written")}
        size = _size(body) // 4
        usage = {**(read if any(read.values()) else {"input": max(0, size - seen), "cached": min(size, seen), "written": 0}), "output": sum(map(len, got.values())) // 4}
        return {**usage, "cost": cost(model, usage)}

    def _book(self, s, u, body):
        for k in ("input", "cached", "written", "output"):
            s.usage[k] += u.get(k) or 0
        s.usage["cost"] = s.usage.get("cost") or 0.0
        s.usage["cost"] += u.get("cost") or 0
        self.spent += u.get("cost") or 0
        if body is not None:
            s.last(u)
        elif u:  # no block of its own has it
            self.write(s, "blocks.jsonl", {"of": s.ids, "run": self.run_id, "usage": u})
        self.tell_clients("session", session=s.public())

    # -- MCP -----------------------------------------------------------------------------------------------------------------
    def mcp_host(self):
        """What connects the MCP servers, to be awaited. Its library takes a second to import, so that waits until somebody needs it."""
        async def make():
            lib = await asyncio.to_thread(importlib.import_module, "lane.core.mcp_host")
            self.mcp = lib.McpHost(self.root, self.user, self._mcp_asks, self.log, hidden=self.key_variables, boxed=bool(self.boxed),
                                   key=lambda provider: self.registry.key({"provider": provider}))
            return self.mcp

        self.mcp_task = self.mcp_task or asyncio.create_task(make())
        return asyncio.shield(self.mcp_task)

    async def _mcp_asks(self, question, options, **about):
        """A server or its permission, in the conversation of the agent that uses it. A sign-in stands below the message box of all, and who
        talks to an embedded agent may be a stranger."""
        s = None if "form" in about else mcp_config.caller.get()
        return await self.ask(s.name if s and self.sessions.get(s.name) is s and not self.top(s).host and "sign" not in about else None, question, options, **about)

    def no_mcp(self):
        """Is there no MCP server, and nothing wrong with the files that would name one?"""
        return not self.mcp_task and not any(mcp_config.load(self.root, self.user))

    async def start_mcp(self):
        """Connect the servers in the background, and say once what needs the user."""
        def tell(lines, sign):
            self.look_at_mcp()
            text = lambda rows: "\n  ".join(["MCP servers need attention:", *rows]) + "\nRun /mcp to fix."  # noqa: E731
            if lines:
                self.tell_person("MCP", text(lines))
            if sign:
                self.tell_clients("notify", session=None, title="MCP", text=text(sign), urgent=False, unsigned=True)

        if not self.no_mcp():
            h = await self.mcp_host()
            self.mcp_wrong = h.load()[1]  # start() says it
            await h.start(tell)
            self.look_at_mcp()

    def look_at_mcp(self):
        """Tell the clients which servers wait for a sign-in, and which commands there are, if that has changed."""
        if self.mcp:
            before, self.mcp_wrong = self.mcp_wrong, self.mcp.load()[1]
            if new := [e for e in self.mcp_wrong if e not in before]:
                self.tell_person("MCP", "\n".join([*new, "Until this is corrected, it counts as it was before."]))
            for name in [n for n, c in self.mcp.conns.items() if c.state == "connected" and c.prompts and not c.fresh]:
                self.spawn_task(self.mcp.tools(name))
            for s in self.sessions.values():
                self._commands(s)
        if self.mcp and (now := self.mcp.unsigned()) != self.unsigned:
            self.unsigned = now
            self.tell_clients("mcp", unsigned=now)

    def _prompts(self, s):
        return {k: p for k, p in self.mcp.prompts(self.top(s).name).items() if self._offered(s, k[0])} if self.mcp and self.mcp.conns else {}

    async def prompts_of(self, s, server):
        """{word: Prompt} of a server, which is connected for it if it is not."""
        if self.no_mcp() or not (found := (await self.mcp_host()).load()[0].get(server)) or not self.mcp.open_to(found, self.top(s).name) or not self._offered(s, server):
            return {}
        await self.mcp.connected(server)
        return {k: p for (name, k), p in self._prompts(s).items() if name == server}

    def _commands(self, s):
        """The slash commands of an agent: those that its process has, and one for each MCP server with prompts, whose names follow it."""
        if s.commands is None:  # its process has not started yet
            return
        prompts = {}
        for (server, k), p in self._prompts(s).items():
            prompts.setdefault(server, {})[k] = {"takes": self.mcp.takes(p), "help": (p.description or p.title or "").strip().split("\n")[0]}
        mine = {server: f"prompts of the MCP server: {', '.join(own)}" for server, own in prompts.items()}
        for name, now in (f"words:{s.name}", {**prompts, **s.words}), (f"commands:{s.name}", {**mine, **s.commands}):
            if now != self.ui.get(f"{s.name}:{name}", {}):
                self.ui[f"{s.name}:{name}"] = now
                self.tell_clients("ui.set", session=s.name, name=name, value=now)

    async def on_mcp_list(self, s, m):
        if self.no_mcp():
            return {"servers": []}
        h, name = await self.mcp_host(), self.top(s).name
        return {"servers": [x for x in h.offered(name) if self._offered(s, x["name"])], "disabled": [x for x in h.disabled(name) if self._offered(s, x)]}

    async def on_mcp_tools(self, s, m):
        server = await self._server(s, m)
        return await self.mcp.tools(server)

    async def on_mcp_call(self, s, m):
        server = await self._server(s, m)
        return {"result": await self.mcp.call(server, m["tool"], m["args"])}

    def _offered(self, s, name):
        """Whoever embeds an agent can say which servers it gets (`mcp` in `new`); they run outside of the sandbox."""
        names = self.top(s).conf.get("mcp")
        return names is None or name in names

    async def _server(self, s, m):
        h, name = await self.mcp_host(), m["server"]
        if not self._offered(s, name) or (found := h.load()[0].get(name)) and not h.open_to(found, self.top(s).name):
            raise PermissionError(f"there is no MCP server {m['server']!r} for you")
        return m["server"]

    def _open_box(self, s):
        if self.boxed == "closed" or self.top(s).conf.get("mcp") is not None:  # who answers questions may be a stranger
            raise PermissionError("not here; MCP servers come from the user's mcp.json")

    async def on_mcp_add(self, s, m):
        self._open_box(s)
        what = m.get("url") or (m["command"] if isinstance(m.get("command"), str) else shlex.join(m.get("command") or []))
        given = [*(m.get("env") or {}), *(m.get("headers") or {})]
        what += f"\nIt gets: {', '.join(given)}" if given else ""
        what += "\nIt is kept for all your projects." if m.get("save") else ""
        what += " It replaces your server of that name." if m.get("save") and m["name"] in mcp_config.entries(mcp_config.user_file(self.user)) else ""
        if await self.ask(s.name, f"Agent {s.name} wants to connect the MCP server {m['name']!r}: {what}", ["yes", "no"]) != "yes":
            raise PermissionError("the user did not allow this server")
        await (await self.mcp_host()).add(m["name"], url=m.get("url"), command=m.get("command"), env=m.get("env"), headers=m.get("headers"), save=m.get("save", False))
        return {}

    async def on_mcp_login(self, s, m):
        self._open_box(s)
        if await self.ask(s.name, f"Agent {s.name} asks you to log in to {m['server']!r} in the browser", ["log in", "not now"]) != "log in":
            raise PermissionError("the user did not want to log in now")
        await (await self.mcp_host()).login(m["server"])
        return {}

    # -- clients ----------------------------------------------------------------------------------------------------------------
    def tell_person(self, title, text, urgent=True, session=None):
        """A note for whoever is there. If that is no window, the first one that comes shows it."""
        self.tell_clients("notify", session=session, title=title, text=text, urgent=urgent)
        if not any(c.window for c in self.clients) and (note := f"{title}: {text}" if session else text) not in self.once:
            self.once.append(note)

    @property
    def cost(self):
        """Dollars: what the cap counts, which is all since lane was started, and what the open conversations had cost before that."""
        return self.spent + sum(s.old for s in self.sessions.values())

    def tell_clients(self, op, only=None, **kw):
        if op == "session":
            kw["spent"] = self.cost
            if s := self.sessions.get(kw["session"]["name"]):
                self._keep_state(s)
        if self.clients:
            data = (json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n").encode("utf-8", "replace")
            for c in list(self.clients):
                if only in (None, c):
                    c.write(data)

    async def _client(self, reader, writer):
        c = Client(self, reader, writer)
        try:
            await c.run()
        except ConnectionError:  # it has gone without a word
            pass
        except ValueError as e:
            self.log(f"a program was cut off, whose message was too long: {e}")
        finally:
            c.close()


async def embedded():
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
