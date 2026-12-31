"""Other agents: each has its own process, interpreter and conversation."""
import dataclasses
import io
import itertools
import json
import re
import shutil
import subprocess
import threading
import time
import types
import typing
import weakref
from pathlib import Path

from lane.core import box

from . import state


class Agents(dict):
    """All agents that it knows by name; `for a in agents` gives them, not their names."""

    def __iter__(self):
        return iter(list(self.values()))

    def __repr__(self):
        return "\n".join(map(repr, self.values())) or "no agents"

    def __missing__(self, name):
        """Any other agent here, as it is now."""
        try:
            x = {x["name"]: x for x in state.call("agent.list", name=name)["agents"]}[name]
        except RuntimeError as e:
            raise KeyError(str(e)) from None
        a = Agent(name, x["task"], x["root"], x["tags"], known=False)
        a.status, a.said, a.value, a.started = x["status"], x["report"], x["data"], x["began"] or a.started
        if a.status in ("done", "failed", "stopped", "idle"):
            a.done.set()
        return a

    def get(self, name, default=None):
        try:
            return self[name]
        except KeyError:
            return default

    def __contains__(self, x):
        return self.get(getattr(x, "name", x)) is not None

    def mine(self, name):
        """The agent of this name that you started, or None."""
        return super().get(name)

    def tagged(self, tag):
        """Those with a tag: for a in agents.tagged("review"): a.tell("…")"""
        return [a for a in self.values() if "-".join(tag.strip("# ").split()) in a.tags]


agents = Agents()
_objects = weakref.WeakValueDictionary()  # every Agent that somebody here holds, also those that others have started


class Agent:
    """An agent. It begins with copies of your kit.py, lib/ and live/.

    Attributes, besides those in kit.py:
        .running: bool
        .tags: list[str]
        .root: str  # the folder it works in; with worktree=True that of its branch, made from the last commit
        .diff() -> str  # what it changed there

    Examples:
        for f in files: agent(f"Find bugs in {f}", model="provider/id", thinking="low", tags=["review"])
        for a in me.agents.tagged("review"): a.tell("Skip the tests.")
    """

    turn = sent = 0  # sent: messages from here
    ended = None  # when it did, for turn.go_back()
    told = True  # False from the moment it is done until that has gone through attention.policy

    def __init__(self, name, task, root=None, tags=(), known=True, turn=0):
        self.name, self.task, self.root, self.tags = name, task, root or state.root, list(tags)
        self.status, self.said, self.started = "starting", "", time.time()  # said: its last message as a text
        self.value = None  # the last message that fits returns=, as JSON, also after the user has asked it something
        self.done, self.quiet = threading.Event(), False
        self.turn = turn  # those started in the same turn report together
        _objects[id(self)] = self
        if known:
            agents[name] = self

    @property
    def running(self):
        return not self.done.is_set()

    @property
    def report(self):
        """Its last message, or the value for returns=. For one that failed or was stopped, why."""
        return self.said if self.value is None or self.status in ("failed", "stopped") else json.loads(self.value)

    def wait(self, timeout=None):
        """Wait until the agent has finished its current work and return its report. Raises if it has failed or was stopped.
        If an agent writes to you meanwhile, this goes on in the background."""
        from . import attention, cells, turn
        from .jobs import Job

        if not agents.mine(self.name):
            raise RuntimeError(f"you did not start {self.name}, so its report does not come to you; ask it with tell(), its answer will wake you")
        end = None if timeout is None else time.monotonic() + timeout
        self.quiet = True  # you get the report here, so you are not told again
        job = cells.owner()
        if isinstance(job, Job):
            job.waits = True
        try:
            while not self.done.wait(0.05):
                self.quiet = True  # also after a tell() from elsewhere
                if attention.asked() and turn.engine["job"] is job:
                    turn.background()
                if end and time.monotonic() > end:
                    raise TimeoutError(f"agent {self.name} still {self.status} after {timeout}s")
        except BaseException:
            self.quiet = False
            if isinstance(job, Job):
                job.cut = True
            raise
        attention.drop(self.name)
        report = {"name": self.name, "status": self.status, "report": self.said}
        if isinstance(job, Job):
            job.reports += (report,)
        else:
            state.send("waited", **report)
        if self.status in ("failed", "stopped"):
            if isinstance(job, Job):
                job.cut = True  # the reports of others that this cell had already are not lost
            raise RuntimeError(f"agent {self.name} {'failed' if self.status == 'failed' else 'was stopped'}: {self.said}".rstrip(": "))
        return self.report

    def again(self):
        """It has new work."""
        from . import attention

        self.done.clear()
        self.quiet, self.ended = False, None
        attention.earlier(self.name)

    def tell(self, text):
        """Send a message. A finished agent starts working again."""
        return tell(self.name, text)

    def stop(self):
        state.call("agent.stop", name=self.name)

    def diff(self):
        """What an agent with its own worktree changed since it began: commits, changes and new files."""
        if why := box.gone(Path(self.root), state.home):
            raise RuntimeError(f"no diff: {why}")
        own = state.home / "trees" in Path(self.root).parents
        r = subprocess.run(["bash", "-c", DIFF, "bash", "own" if own else ""], cwd=self.root, capture_output=True, text=True, errors="replace")
        if r.returncode:
            raise RuntimeError(f"no diff: {r.stderr.strip()}")
        return r.stdout

    def __repr__(self):
        first = (self.said or self.task).strip().splitlines() or [""]
        return f"<agent {' #'.join([self.name, *self.tags])}: {self.status}, {time.time() - self.started:.0f}s: {first[0][:80]}>"


# The index is a copy, so that the agent finds its own as it left it, and what git notes for this goes into a folder that is gone afterwards.
# A worktree's first entry in the log is where it began.
DIFF = """set -e
new=$(mktemp -d); trap 'rm -rf "$new"' EXIT
cp "$(git rev-parse --git-path index)" "$new/index"; export GIT_ALTERNATE_OBJECT_DIRECTORIES=$(cd "$(git rev-parse --git-path objects)" && pwd)
export GIT_INDEX_FILE=$new/index GIT_OBJECT_DIRECTORY=$new
base=HEAD
[ -z "$1" ] || base=$(git log -g --format=%H HEAD | tail -n 1)
git add -AN :/ && git diff --no-ext-diff --no-color "$base"
"""
_n = itertools.count(1)
_starting = threading.Lock()


def _name(task, name):
    base = name or "-".join(re.findall(r"[a-z0-9]+", task.lower())[:3])[:24] or "agent"
    return box.plain(base)


def start(task, name=None, *, tags=None, model=None, thinking=None, worktree=False, cwd=None, fork=False, returns=None):
    """agent() in kit.py. It gets copies of your kit.py, lib/ and live/, and a fork your plugins/, conversation and values, too; what it
    changes in them stays with it. A worktree begins with your last commit, without what is not committed. Tags only group
    agents, for the user and for me.agents.tagged()."""
    if not task.strip():
        raise ValueError("the task is empty")
    from . import turn

    at = root = state.path(cwd) if cwd else Path(state.root)
    with _starting:  # two at once would get the same name
        name = _name(task, name)
        if worktree:
            tree = _worktree(at, name)
            root = tree / _git(at, "rev-parse", "--show-prefix").stdout.strip()  # the project may be a folder in the repository
            root.mkdir(parents=True, exist_ok=True)
        copies = {}
        try:
            tags = tags if isinstance(tags, str) else [*(tags or ())]
            returns = returns and schema(returns)
            copies = _inherit(fork)
            new = state.call("spawn", name=name, task=task, root=str(root), model=model, thinking=thinking, tags=tags, returns=returns, **copies)
        except BaseException:  # it was refused, or returns= is no type
            shutil.rmtree(copies.get("fork", ""), ignore_errors=True)
            if worktree:
                _no_worktree(at, tree)
            raise
        a = Agent(new["name"], task, root, new.get("tags") or (), turn=turn.turns)  # with a number if there is or was one of this name
        a.status = new.get("status", a.status)
        return a


PLAIN = {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null", list: "array", dict: "object"}


def schema(t):
    """The JSON schema of a type; a dict is one already. What only pydantic knows, it is asked for."""
    try:
        return t if isinstance(t, dict) else schema_of(t)
    except (TypeError, IndexError, RecursionError):
        try:
            from pydantic import TypeAdapter
        except ImportError:
            raise TypeError(f"returns= takes a JSON schema or a type such as list[dict], a TypedDict or a dataclass, not {t!r}") from None
        return TypeAdapter(t).json_schema()


def schema_of(t):
    """The same without pydantic; a TypeError if it is none of those types."""
    of, args = typing.get_origin(t), typing.get_args(t)
    if t in PLAIN or t is None:
        return {"type": PLAIN[t or type(None)]}
    if t in (typing.Any, object):
        return {}
    if of is list:
        return {"type": "array", "items": schema_of(args[0])}
    if of is dict:
        return {"type": "object", "additionalProperties": schema_of(args[1])}
    if of is typing.Literal:
        return {"enum": [*args]}
    if of in (typing.Union, types.UnionType):
        return {"anyOf": [schema_of(x) for x in args]}
    if dataclasses.is_dataclass(t):
        need = [f.name for f in dataclasses.fields(t) if f.default is f.default_factory is dataclasses.MISSING]
    elif typing.is_typeddict(t):
        marks = {k: getattr(typing.get_origin(v), "_name", None) for k, v in typing.get_type_hints(t, include_extras=True).items()}  # by name, as Python 3.10 has none
        # __required_keys__ alone does not know the marks if annotations are texts
        need = sorted(k for k, m in marks.items() if m == "Required" or m != "NotRequired" and k in t.__required_keys__)
    else:
        raise TypeError(t)
    return {"type": "object", "properties": {k: schema_of(v) for k, v in typing.get_type_hints(t).items()}, "required": need}


def _git(at, *args):
    return subprocess.run(["git", *args], cwd=at, capture_output=True, text=True)


def _worktree(at, name):
    """A new folder in .lane/trees with a branch of the same name. What an earlier agent of this name did stays."""
    trees, base = state.home / "trees", f"{state.id}-{name}"
    tree, n = base, 2
    while (trees / tree).exists() or not _git(at, "show-ref", "-q", "--verify", f"refs/heads/lane/{tree}").returncode:
        tree, n = f"{base}-{n}", n + 1
    r = _git(at, "worktree", "add", "-q", "-b", f"lane/{tree}", str(trees / tree), "HEAD")
    if r.returncode:  # after a full disk, for example, git leaves the branch
        _no_worktree(at, trees / tree)
        raise RuntimeError(f"no worktree: {r.stderr.strip()}")
    return trees / tree


def _no_worktree(at, tree):
    """Take back what _worktree() has made."""
    _git(at, "worktree", "remove", "--force", str(tree)), _git(at, "branch", "-D", f"lane/{tree.name}")


def _inherit(full):
    """What a new agent gets from this one: always its kit.py, lib/ and live/; in a fork also the conversation and namespace."""
    out = {"lib": str(state.make(state.dir / "lib"))}
    if full:
        from . import cells, turn

        snap = state.dir / "fork" / f"{state.run}.{next(_n)}"  # one that waits for a place may still need that of an earlier run
        snap.mkdir(parents=True)
        turn.save(snap / "messages.jsonl", turn.closed(turn.messages, "[while this ran, the copy was made]"))
        for name in ("cells.jsonl", "known.jsonl", "cwd", "env.sh", "env.json"):
            if (state.dir / name).exists():
                shutil.copy(state.dir / name, snap)
        if source := getattr(cells.owner(), "source", None):  # the cell that runs now
            with open(snap / "cells.jsonl", "a") as f:
                f.write(json.dumps(source) + "\n")
        save_values(snap / "values.pickle")
        out["fork"] = str(snap)
    return out


class Small(io.BytesIO):
    """Refuses what is too large at once, before there is a copy of it in memory."""

    def __init__(self, most):
        super().__init__()
        self.most = most

    def write(self, data):
        if self.tell() + memoryview(data).nbytes > self.most:
            raise ValueError("too large")
        return super().write(data)


def save_values(path, limit=50_000_000):
    """Pickle each value of the namespace on its own, functions and classes as names; skip what cannot travel."""
    import pickle

    out, left = {}, []
    for k, v in list(state.shell.user_ns.items()):
        if k.startswith("_") or k in state.given:
            continue
        try:
            pickle.dump(v, f := Small(limit), 5)
            out[k] = f.getvalue()
        except Exception:
            left.append(k)
    with open(path, "wb") as f:
        pickle.dump({"values": out, "left": left}, f)
    return left


def tell(name, text):
    """Send a message to any agent by name, or to "user"."""
    if name == "user":
        from .display import show

        return show(text)
    a = agents.mine(name) or Agent(name, "", known=False)
    finished, before = a.done.is_set(), a.status
    if finished:
        a.status = "working"
    a.sent += 1
    a.again()
    try:
        return state.call("tell", name=name, text=str(text))["result"]
    except BaseException:
        a.sent -= 1
        if finished:
            a.status = before
            a.done.set()
        raise


def everyone():
    """All agents in this run, not only yours."""
    return state.call("agent.list")["agents"]


def renamed(old, new):
    """The user has given an agent another name: this one, or one that somebody here knows."""
    from . import attention

    state.id, state.parent = (new if x == old else x for x in (state.id, state.parent))
    with _starting:  # perhaps start() is just about to enter it
        a = agents.mine(old)
    if a:  # what the loop still has to tell of it is told before that
        e, end = state.loop.emit("agent.renamed", agent=new, was=old), time.monotonic() + 1
        while not e._given and time.monotonic() < end:
            time.sleep(0.002)
        agents[new] = a
        agents.pop(old, None)
    for x in _objects.valuerefs():
        if (x := x()) and x.name == old:
            x.name = new
    with attention.lock:
        for x in attention.inbox if a else ():
            if type(x["about"]) is str and x["about"] == old:
                x["about"], x["text"] = new, x["text"].replace(f"[agent {old} ", f"[agent {new} ", 1)


def update(msg):
    """The supervisor reports on one of our agents. Returns the event that comes of it."""
    a, its = agents.mine(msg["name"]), None
    if a is None:  # perhaps start() is just about to enter it
        with _starting:
            a = agents.mine(msg["name"])
    if a is None:  # started before this session was restarted
        a = Agent(msg["name"], msg.get("task", ""), msg.get("root"), msg.get("tags") or ())
        a.sent = msg.get("sent", 0)
    from . import attention

    if msg["status"] in ("done", "failed", "stopped") and msg.get("read", a.sent) < a.sent and not msg.get("known"):
        # it had finished before it read your last message, so this is not the answer to that
        state.hold(attention.describe({**msg, "on": "agent.done", "agent": a.name}))
        return None
    a.status = msg["status"]
    if msg.get("report") is not None:
        a.said, a.value = msg["report"], msg.get("data")
    if a.status in ("done", "failed", "stopped"):
        new = not msg.get("known")
        a.told, a.ended = a.told and not new, a.ended or msg.get("ended")
        a.done.set()
        if new:
            a.ended = time.time()
            its = state.loop.emit("agent.done", agent=a.name, status=a.status, report=a.said, by_user=msg.get("by_user", False))
    elif a.status == "working" and a.done.is_set():  # someone gave it new work
        a.again()
    attention.release()
    return its
