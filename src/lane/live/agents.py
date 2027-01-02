"""Other agents: each has its own process, interpreter and conversation."""

from __future__ import annotations

import contextlib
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
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lane.core import box, past
from lane.core.loop import Entry, Event
from lane.core.wire import ChatMessage, Request, SessionInfo

from . import state

if TYPE_CHECKING:
    from _typeshed import ReadableBuffer

    from .cells import Past
    from .jobs import Thread


class Agents(dict):
    """All agents that it knows by name; `for a in agents` gives them, not their names."""

    def __iter__(self) -> Iterator[Agent]:
        return iter(list(self.values()))

    def __repr__(self) -> str:
        return lines(self.values()) or "no agents"

    def __missing__(self, name: str) -> Agent:
        """Any other agent here, as it is now."""
        if name == state.id:
            from .me import Me

            return Me()
        try:
            x = {x["name"]: x for x in state.call("agent.list", name=name)["agents"]}[name]
        except RuntimeError as e:
            raise KeyError(str(e)) from None
        a = _objects.get(name) or Agent(name, x["task"], x["root"], x["tags"], known=False)
        a.started = x["began"] or a.started
        return a

    def get(self, name: str, default: Agent | None = None) -> Agent | None:  # ty: ignore[incompatible-method-override]
        try:
            return self[name]
        except KeyError:
            return default

    def __contains__(self, x: object) -> bool:
        return self.get(getattr(x, "name", x)) is not None  # ty: ignore[invalid-argument-type]

    def mine(self, name: str | None) -> Agent | None:
        """The agent of this name that reports to you, or None."""
        return super().get(name)

    def tagged(self, tag: str) -> list[Agent]:
        """Those with a tag: for a in agents.tagged("review"): a.tell("…")"""
        return [a for a in self.values() if "-".join(tag.strip("# ").split()) in a.tags]


agents = Agents()
# every other Agent that somebody here holds, also those that report to others, so that it is right when it has another parent
_objects: weakref.WeakValueDictionary[str, Agent] = weakref.WeakValueDictionary()
ENDED = "done", "failed", "stopped"


class Agent:
    """An agent: `me`, or another one. One that you start begins with copies of your kit.py, lib/ and live/.

    Attributes, besides those in kit.py:
        .name: str; .task: str; .tags: list[str]; .running: bool
        .context, .window, .tokens: int; .cost: float  # US dollars, without its agents
        .root: str  # the folder it works in; with worktree=True that of its branch, made from the last commit
        .diff() -> str  # what it changed there

    Examples:
        for f in files: agent(f"Find bugs in {f}", model="provider/id", thinking="low", tags=["review"])
        for a in me.agents.tagged("review"): a.tell("Skip the tests.")
    """

    turn, sent = "", 0  # sent: messages from here
    ended: float | None = None  # when it did, for turn.go_back()
    _id: str | None = None  # of its last report, see attention.put()
    told = True  # False from the moment it is done until that has gone through attention.policy

    def __init__(
        self,
        name: str,
        task: str,
        root: Path | str | None = None,
        tags: Iterable[str] = (),
        known: bool = True,
        turn: str = "",
    ) -> None:
        self.name, self.task, self.root, self.tags = name, task, root or state.root, list(tags)
        # _status, _said, _value: what lane has sent of those that report here; all others are asked for each time
        self._status, self._said, self.started = "starting", "", time.time()
        # the last message that fits returns=, as JSON, also after the user has asked it something
        self._value: str | None = None
        self.done, self.quiet = threading.Event(), False
        self.turn = turn  # those started in the same turn report together
        _objects[name] = self
        if known:
            agents[name] = self

    def __reduce__(self) -> tuple[Any, ...]:
        """A copy of the one that holds it, see fork=, has the same agent."""
        return _find, (self.name,)

    def _now(self) -> SessionInfo:
        return state.call("agent.list", name=self.name)["agents"][0]

    @property
    def mine(self) -> bool:
        """Does it report to you?"""
        return agents.mine(self.name) is not None

    @property
    def status(self) -> str:
        if self.mine:
            return self._status
        try:
            x = self._now()
        except RuntimeError:  # its conversation is not open any more
            return "gone"
        return plain(x["status"], x["parent"])

    @property
    def folder(self) -> Path:
        """Its folder: kit.py, lib/, live/ and ui/ are in it."""
        return state.home / "s" / self._now()["folder"]

    model = property(lambda self: self._now()["model"])
    thinking = property(lambda self: self._now()["thinking"])
    context = property(
        lambda self: self._now()["context"], doc="Tokens of its conversation, as of the last step."
    )
    window = property(lambda self: self._now()["window"])
    tokens = property(
        lambda self: sum(self._now()["usage"].get(k, 0) for k in ("input", "cached", "written", "output")),
        doc="All that it has used so far.",
    )
    cost = property(lambda self: self._now()["usage"]["cost"], doc="US dollars so far, without its agents.")
    jobs = property(
        lambda self: {j["name"]: j for j in self._now()["jobs"]},
        doc="What runs in it now. Of others only what lane says of it, as dicts.",
    )

    @property
    def parent(self) -> Agent | None:
        """The agent that gets its report, or None. me.parent.tell(text) reaches it before that."""
        name = self._now()["parent"]
        return agents[name] if name else None

    @parent.setter
    def parent(self, to: Agent) -> None:
        if self._now()["parent"] == to.name:
            return
        new = (a := agents.mine(to.name)) and a.done.is_set()
        with _at_work(a) if new else contextlib.nullcontext():
            state.call("agent.parent", name=self.name, parent=to.name)
        if to.name != state.id:
            left(self.name)  # lane says so, too, but that may come after the answer

    @property
    def agents(self) -> Agents:
        """The agents below it: for a in lead.agents; .tagged(tag) gives some. me.agents["name"] is any agent here."""
        return Agents({x["name"]: agents[x["name"]] for x in everyone() if x["parent"] == self.name})

    @property
    def messages(self) -> list[ChatMessage]:
        """Its conversation as it sees it: dicts with role ("system", "user", "assistant", "tool"), content, and tool_calls."""
        from .turn import NONE, load

        return load(self.folder / "messages.jsonl", "[still running]" if self.running else NONE)

    @property
    def history(self) -> list[ChatMessage]:
        """All messages of its conversation, also those compacted away since."""
        from .compact import history

        return history(self.folder / "messages.jsonl")

    @property
    def cells(self) -> list[Past]:
        """The texts of its earlier cells in order, also from before a restart; c.run() runs one here. One that failed ends before the line that did."""
        from .cells import past

        return past(self.folder / "cells.jsonl")

    @property
    def running(self) -> bool:
        return not self.done.is_set() if self.mine else self.status not in (*ENDED, "idle")

    @property
    def report(self) -> Any:
        """Its last message, or the value for returns=. For one that failed or was stopped, why."""
        over = self.mine and not self.running  # else lane knows what it has said by now
        x = {"status": self._status, "report": self._said, "data": self._value} if over else self._now()
        return (
            x["report"]
            if x.get("data") is None or x["status"] in ("failed", "stopped")
            else json.loads(str(x["data"]))
        )

    def wait(self, timeout: float | None = None) -> Any:
        """Wait until the agent has finished its current work and return its report. Raises if it has failed or was stopped.
        If an agent writes to you meanwhile, this goes on in the background."""
        from . import attention, cells, turn
        from .jobs import Job

        def check() -> None:
            if not self.mine:
                raise RuntimeError(
                    f"{self.name} does not report to you, but to {self._now()['parent'] or 'nobody'}"
                )

        check()
        end = None if timeout is None else time.monotonic() + timeout
        self.quiet = True  # you get the report here, so you are not told again
        job = cells.owner()
        if isinstance(job, Job):
            job.waits = True
        try:
            while not self.done.wait(0.05):
                check()
                self.quiet = True  # also after a tell() from elsewhere
                if attention.asked() and turn.engine["job"] is job:
                    turn.background()
                if end and time.monotonic() > end:
                    raise TimeoutError(f"after {timeout}s still at work: {lines([self])}")
        except BaseException:
            self.quiet = False
            if isinstance(job, Job):
                job.cut = True
            raise
        attention.drop(self, held=True)
        report = {"name": self.name, "status": self._status, "report": self._said, "id": self._id}
        if isinstance(job, Job) and job.running:  # a thread can outlive its cell
            job.reports += ((self, report),)
        else:
            state.send("forget", ids=[self._id])
        if self._status in ("failed", "stopped"):
            if isinstance(job, Job):
                job.cut = True  # the reports of others that this cell had already are not lost
            raise RuntimeError(
                f"agent {self.name} {'failed' if self._status == 'failed' else 'was stopped'}: {self._said}".rstrip(
                    ": "
                )
            )
        return self.report

    def again(self) -> None:
        """It has new work."""
        from . import attention

        self.done.clear()
        self.quiet, self.ended = False, None
        attention.earlier(self)

    def tell(self, text: str) -> str | None:
        """Send a message, which also answers what it has asked you. A finished agent starts working again, and its parent gets a new report."""
        return tell(self.name, text)

    def ask(self, text: str) -> Thread:
        """Ask it something: a job, whose .wait() gives the answer, else that comes as a message. It answers with tell(), or with what it says at
        the end of its turn. If it has reported already, its report stays."""
        from .jobs import Text, Thread

        # sent here, as a tell() answers the oldest question
        said = state.request("question", name=self.name, text=str(text))

        def answer() -> Any:
            x = said()
            if x.get("report"):  # which you read only once
                if job.quiet:
                    return self.wait()
                job.shown = "its report is the answer"
            return Text(x["text"])

        job = Thread(answer, name=f"ask-{self.name}", backgrounded=True)
        return job

    def on(self, event: str, do: Callable[..., object], **fields: Any) -> Entry:
        """Run `do` in your process when something happens in this agent, as loop.on() does for your own events, also for those it makes with emit().
        It gets no message. e.of is its name, and the values are as JSON has them. A process that hangs or has ended says nothing: see .status."""
        rule = state.loop.on(event, do, _of=self.folder.name, **fields)
        rule["whose"] = self.name
        ends = rule["close"]
        rule["close"] = lambda: (ends(), _follow())
        _follow()
        return rule

    def stop(self) -> None:
        """End an agent below you, and all agents below that one. To keep one of those, give it another parent before."""
        state.call("agent.stop", name=self.name)

    def diff(self) -> str:
        """What an agent with its own worktree changed since it began: commits, changes and new files."""
        if why := box.gone(Path(self.root), state.home):
            raise RuntimeError(f"no diff: {why}")
        own = state.home / "trees" in Path(self.root).parents
        r = subprocess.run(
            ["bash", "-c", DIFF, "bash", "own" if own else ""],
            cwd=self.root,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if r.returncode:
            raise RuntimeError(f"no diff: {r.stderr.strip()}")
        return r.stdout

    def __repr__(self) -> str:
        return lines([self])


def _follow() -> None:
    """Tell lane which events of others your rules are for: {folder: names}."""
    its: dict[str, list[str]] = {}
    for r in state.loop.rules.now():
        if r.get("of"):
            its.setdefault(r["of"], []).append(r["on"])
    state.send("follow", of=its)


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


def _name(task: str, name: str | None) -> str:
    base = name or "-".join(re.findall(r"[a-z0-9]+", task.lower())[:3])[:24] or "agent"
    return box.plain(base)


def start(
    task: str,
    name: str | None = None,
    *,
    tags: Iterable[str] | str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    worktree: bool = False,
    cwd: Path | str | None = None,
    fork: Agent | bool | None = None,
    returns: Any = None,
    agents: Iterable[Agent] = (),
) -> Agent:
    """agent() in kit.py. It gets copies of your kit.py, lib/ and live/, and a fork your plugins/, conversation and values, too; what it
    changes in them stays with it. agents: those that report to the new one from now on. fork= another agent: all that is copied is of that one. A worktree begins with your last commit, without what is not committed. Tags only group
    agents, for the user and for me.agents.tagged()."""
    if not task.strip():
        raise ValueError("the task is empty")
    from . import turn

    now = f"{state.run} {turn.turns}"  # a new process counts anew
    mine = not fork or fork is True or fork.name == state.id  # what is copied is of this one
    team = [a.name for a in agents]
    at = root = state.path(cwd) if cwd else Path(state.root if mine else fork.root)
    with _starting:  # two at once would get the same name
        name = _name(task, name)
        if worktree:
            tree = _worktree(at, name)
            # the project may be a folder in the repository
            root = tree / _git(at, "rev-parse", "--show-prefix").stdout.strip()
            root.mkdir(parents=True, exist_ok=True)
        copies: dict[str, str] = {}
        try:
            tags = tags if isinstance(tags, str) else [*(tags or ())]
            returns = returns and schema(returns)
            copies = _inherit(fork) if mine else {"like": fork.name}
            new = state.call(
                "spawn",
                name=name,
                task=task,
                root=str(root),
                model=model,
                thinking=thinking,
                tags=tags,
                returns=returns,
                agents=team,
                turn=now,
                **copies,
            )
        except BaseException:  # it was refused, or returns= is no type
            shutil.rmtree(copies.get("fork", ""), ignore_errors=True)
            if worktree:
                _no_worktree(at, tree)
            raise
        for x in team:
            left(x)
        # with a number if there is or was one of this name
        a = Agent(new["name"], task, root, new.get("tags") or (), turn=now)
        a._status = new.get("status", a._status)
        return a


PLAIN = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    type(None): "null",
    list: "array",
    dict: "object",
}


def schema(t: Any) -> dict[str, Any]:
    """The JSON schema of a type; a dict is one already. What only pydantic knows, it is asked for."""
    try:
        return t if isinstance(t, dict) else schema_of(t)
    except (TypeError, IndexError, RecursionError):
        try:
            from pydantic import TypeAdapter
        except ImportError:
            raise TypeError(
                f"returns= takes a JSON schema or a type such as list[dict], a TypedDict or a dataclass, not {t!r}"
            ) from None
        return TypeAdapter(t).json_schema()


def schema_of(t: Any) -> dict[str, Any]:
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
        need = [
            f.name for f in dataclasses.fields(t) if f.default is f.default_factory is dataclasses.MISSING
        ]
    elif typing.is_typeddict(t):
        # by name, as Python 3.10 has none
        marks = {
            k: getattr(typing.get_origin(v), "_name", None)
            for k, v in typing.get_type_hints(t, include_extras=True).items()
        }
        # __required_keys__ alone does not know the marks if annotations are texts
        need = sorted(
            k for k, m in marks.items() if m == "Required" or m != "NotRequired" and k in t.__required_keys__
        )
    else:
        raise TypeError(t)
    return {
        "type": "object",
        "properties": {k: schema_of(v) for k, v in typing.get_type_hints(t).items()},
        "required": need,
    }


def _git(at: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=at, capture_output=True, text=True)


def _worktree(at: Path, name: str) -> Path:
    """A new folder in .lane/trees with a branch of the same name. What an earlier agent of this name did stays."""
    trees, base = state.home / "trees", f"{state.id}-{name}"
    trees.mkdir(exist_ok=True)
    with contextlib.suppress(FileExistsError), open(trees / ".gitignore", "x") as f:
        f.write("*\n")
    tree, n = base, 2
    while (trees / tree).exists() or not _git(
        at, "show-ref", "-q", "--verify", f"refs/heads/lane/{tree}"
    ).returncode:
        tree, n = f"{base}-{n}", n + 1
    r = _git(at, "worktree", "add", "-q", "-b", f"lane/{tree}", str(trees / tree), "HEAD")
    if r.returncode:  # after a full disk, for example, git leaves the branch
        _no_worktree(at, trees / tree)
        raise RuntimeError(f"no worktree: {r.stderr.strip()}")
    return trees / tree


def _no_worktree(at: Path, tree: Path) -> None:
    """Take back what _worktree() has made."""
    _git(at, "worktree", "remove", "--force", str(tree)), _git(at, "branch", "-D", f"lane/{tree.name}")


def _inherit(full: Agent | bool | None) -> dict[str, str]:
    """What a new agent gets from this one: always its kit.py, lib/ and live/; in a fork also the conversation and namespace."""
    out = {"lib": str(state.make(state.dir / "lib"))}
    if full:
        from . import cells, turn

        # one that waits for a place may still need that of an earlier run
        snap = state.dir / "fork" / f"{state.run}.{next(_n)}"
        snap.mkdir(parents=True)
        with contextlib.suppress(RuntimeError):
            state.call("agent.list", own=True)  # by its answer, all that was said is in the file
        # all of it goes along, also what was shortened away; the reset says what stands now
        said = [m for m in past.read(state.dir / "messages.jsonl") if "role" in m or "reset" in m]
        now = turn.closed(turn.messages, "[while this ran, the copy was made]")
        turn.save(snap / "messages.jsonl", [*said, {"reset": now}])
        for name in ("cells.jsonl", "known.jsonl", "shell.json"):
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

    def __init__(self, most: int) -> None:
        super().__init__()
        self.most = most

    def write(self, data: ReadableBuffer) -> int:
        if self.tell() + memoryview(data).nbytes > self.most:
            raise ValueError("too large")
        return super().write(data)


def save_values(path: Path | str, limit: int = 50_000_000) -> list[str]:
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


def tell(name: str, text: str) -> str | None:
    """Send a message to any agent by name, or to "user"."""
    if name == "user":
        from .display import show

        return show(text)
    if not (a := agents.mine(name)):
        return state.call("tell", name=name, text=str(text))["result"]
    a.sent += 1
    try:
        with _at_work(a):
            return state.call("tell", name=name, text=str(text))["result"]
    except BaseException:
        a.sent -= 1
        raise


@contextlib.contextmanager
def _at_work(a: Agent) -> Generator[None]:
    """What is asked of lane here gives `a` new work, unless it fails. That counts at once: lane's news of it may come after the answer."""
    finished, before = a.done.is_set(), a._status
    if finished:
        a._status = "working"
    a.again()
    try:
        yield
    except BaseException:
        if finished:
            a._status = before
            a.done.set()
        raise


def _find(name: str) -> Agent:
    return agents[name]


def plain(status: str, parent: str | None = "") -> str:
    """The status of an agent as kit.py lists them. One that waits for something of its own, or is about to report, has not finished."""
    at_it = status == "background" or status == "idle" and parent is not None
    return "working" if at_it else status


def everyone() -> list[SessionInfo]:
    """All agents in this run, not only yours."""
    return state.call("agent.list")["agents"]


def lines(them: Iterable[Agent]) -> str:
    """One for each: how it stands, since when, and the first line of what it said last, or of its task."""
    them = list(them)
    now = {x["name"]: x for x in everyone()} if any(a.running or not a.mine for a in them) else {}
    return "\n".join(_line(a, now) for a in them)


def _line(a: Agent, now: Mapping[str, SessionInfo]) -> str:
    x = now.get(a.name)
    status = a._status if a.mine or not x else plain(x["status"], x["parent"])
    words = a._said if a.mine else ""
    if x and status not in ENDED:
        words = x["report"]
        its = [f"job {j['name']} ({j['title'][:40]})" for j in x["jobs"]] + [
            f"agent {y['name']}" for y in now.values() if y["parent"] == a.name and y["status"] not in ENDED
        ]
        its += [f"{x['timers']} timer{'s' * (x['timers'] > 1)}"] * bool(x["timers"])
        if x["status"] == "background" and its:  # its turn has ended
            status = f"answered, still running: {', '.join(its)}"
    first = (str(words) or a.task).strip().splitlines() or [""]
    return (
        f"<agent {' #'.join([a.name, *a.tags])}: {status}, {time.time() - a.started:.0f}s: {first[0][:80]}>"
    )


def watch(seconds: float) -> Entry:
    """Look at your agents every so often, as long as one works. It is a timer of lane's, so you are done without it."""
    t = state.loop.timer(seconds, _look, repeat=True)
    t["src"] = __name__, "watch()"  # or a lead that is done would wait for the next look
    return t


def _look() -> None:
    from . import attention

    if busy := [a for a in agents.values() if a.running]:
        attention.forget(lambda x: x["about"] == "watch()")  # how they stood before
        if any(a._status != "paused" for a in busy):  # else nothing goes on until the user says so
            attention.put(f"[watch(): still at work]\n{lines(busy)}", wake=True, about="watch()")
    elif not isinstance(rule := attention.speaker(), str):
        rule.stop()


def renamed(old: str, new: str) -> None:
    """The user has given an agent another name: this one, or one that somebody here knows."""
    from . import attention

    state.id, state.parent = (new if x == old else x for x in (state.id, state.parent))  # ty: ignore[invalid-assignment]
    with _starting:  # perhaps start() is just about to enter it
        a = agents.mine(old)
    if a:  # what the loop still has to tell of it is told before that
        e, end = state.loop.emit("agent.renamed", agent=new, was=old), time.monotonic() + 1
        while not e._given and time.monotonic() < end:
            time.sleep(0.002)
        agents[new] = a
        agents.pop(old, None)
    if x := _objects.pop(old, None):
        x.name, _objects[new] = new, x
    with attention.lock:
        for x in attention.inbox if a else ():
            if x["about"] is a:
                x["text"] = x["text"].replace(f"[agent {old} ", f"[agent {new} ", 1)


def left(name: str) -> None:
    """One of our agents reports to another one from now on, also what it has reported already and nobody here has read."""
    from . import attention

    if a := agents.pop(name, None):
        a.quiet, a.told = False, True
        attention.forget(lambda x: x["about"] is a)
    attention.release()


def update(msg: Request) -> Event | None:
    """The supervisor reports on one of our agents. Returns the event that comes of it."""
    a, its = agents.mine(msg["name"]), None
    if a is None:  # perhaps start() is just about to enter it
        with _starting:
            a = agents.mine(msg["name"])
    if a is None:  # started before this session was restarted, or by another agent
        if a := _objects.get(msg["name"]):
            agents[a.name] = a
        else:
            a = Agent(msg["name"], msg.get("task", ""), msg.get("root"), msg.get("tags") or ())
        a.sent, a.turn = msg.get("sent", 0), msg.get("turn") or a.turn
    from . import attention

    if (
        msg["status"] in ("done", "failed", "stopped")
        and msg.get("read", a.sent) < a.sent
        and not msg.get("known")
    ):
        # it had finished before it read your last message, so this is not the answer to that
        text = attention.describe({**msg, "on": "agent.done", "agent": a.name})
        attention.put(text, about="hold()", id=msg.get("id"))
        return None
    a._status = plain(msg["status"])
    if msg.get("report") is not None:
        a._said, a._value = msg["report"], msg.get("data")
    if a._status in ENDED:
        new = not msg.get("known")
        a.told, a.ended = a.told and not new, a.ended or msg.get("ended")
        a._id = msg.get("id", a._id)  # before done, as wait() then says that you have it
        a.done.set()
        if new:
            a.ended = time.time()
            its = state.loop.emit(
                "agent.done",
                _id=msg.get("id"),
                agent=a.name,
                status=a._status,
                report=a._said,
                by_user=msg.get("by_user", False),
            )
    elif a.done.is_set():  # someone gave it new work
        a.again()
    attention.release()
    return its
