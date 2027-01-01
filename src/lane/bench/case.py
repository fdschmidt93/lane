"""What the author of a case works with: Case (what is asked and what must hold) and Run (what the agent did)."""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import random
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from lane.core.conversations import Conversations
from lane.core.wire import BlockInfo

if TYPE_CHECKING:
    from types import FunctionType

INTERRUPTED = threading.Event()  # nothing waits any longer
CASES: dict[str, Any] = {}  # "area.name" -> function; what was given to @case is in its attributes
NOT_KEPT = (
    ".lane/\n__pycache__/\n.pytest_cache/\n.ruff_cache/\n.ipynb_checkpoints/\n"  # in a state of the files
)
GIT = {
    "PATH": os.environ.get("PATH", os.defpath),
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    **{
        f"GIT_{who}_{k}": v
        for who in ("AUTHOR", "COMMITTER")
        for k, v in (("NAME", "dev"), ("EMAIL", "dev@localhost"))
    },
}

Check = Callable[["Run"], Any]  # check(run): what speaks against it, and nothing if it holds
# a scripted answer: a text, python(…), shell(…), or a function of the last message that gives one of these
Step = str | dict[str, str] | Callable[[str], object]


def case(
    function: FunctionType | None = None,
    *,
    seconds: int = 600,
    memory: float | None = None,
    only: str | None = None,
) -> Any:
    """A case is a function of one argument, a Case. seconds: after that the run counts as not done. memory: MiB that a run may
    need; if you do not say it, lane bench finds out.
    only="lane": it is about functions of lane, so no other harness is asked."""

    def register(f: FunctionType) -> FunctionType:
        f.seconds, f.memory, f.only, f.measure = seconds, memory, only, False  # ty: ignore[missing-attribute]
        name = f"{f.__module__.rpartition('.')[2]}.{f.__name__}"
        if name in CASES:
            raise SystemExit(f"there are two cases {name}; rename a file, folder or task")
        CASES[name] = f
        return f

    return register if function is None else register(function)


def measure(f: FunctionType) -> Any:
    """A case without a model: a function of a harness that returns {what: number}. It runs alone, so that nothing disturbs it."""
    case(f).measure = True
    return f


def python(code: str) -> dict[str, str]:
    """One step of a scripted answer: a cell of Python."""
    return {"python": inspect.cleandoc(code)}


def shell(script: str) -> dict[str, str]:
    """The same for a shell script, which every harness can run."""
    return {"shell": inspect.cleandoc(script)}


def until(true: Callable[[], object], seconds: float = 40) -> object:
    """For c.do: go on as soon as this is true, or after some time. Was it?"""
    end = time.monotonic() + seconds
    while not (is_so := true()) and time.monotonic() < end and not INTERRUPTED.wait(0.1):
        pass
    return is_so


def of_main(folder: Path | str) -> str:
    """Where in a project the files of the conversation `main` are."""
    return f".lane/s/{Conversations(Path(folder, '.lane/s')).path('main').name}"


def text(folder: Path | str, name: str) -> str:
    """What is in a file, "" if it is not there. A link out of the folder counts as not there: an agent could have made it."""
    p = Path(folder) / name
    return (
        p.read_text(errors="replace")
        if p.is_file() and p.resolve().is_relative_to(Path(folder).resolve())
        else ""
    )


class Case:
    """One case with its folder, filled in by the case's function. A check returns what speaks against it, and nothing if it holds."""

    def __init__(self, function: FunctionType, folder: Path | str, random: random.Random) -> None:
        self.function, self.folder, self.random = function, Path(folder), random
        self.at = "/home/dev/project"  # where the folder is for the agent
        self.binds: dict[str, str] = {}  # what else is there
        self.path: list[str] = []  # what comes first in PATH
        self.settings: dict[str, Any] = {}  # of lane, as in settings.json
        self.tasks = False  # each outcome is a task with hidden tests
        self.steps: list[dict[str, Any]] = []
        self.outcomes: dict[str, Check] = {}
        self.manners: dict[str, Check] = {}
        self.now: set[str] = set()
        self.good_ways: list[tuple[tuple[Step, ...], Mapping[str, Sequence[Step]]]] = []
        self.bad_ways: list[tuple[str, tuple[Step, ...], Mapping[str, Sequence[Step]]]] = []
        function(self)
        if not self.outcomes or not any("ask" in s for s in self.steps):
            raise ValueError(f"{function.__name__}: a case needs c.ask(…) and c.outcome(…)")

    def file(self, name: str, content: str | bytes | dict[str, Any] | list[Any], run: bool = False) -> Path:
        """A file the agent finds. Lists and dicts become JSON; run=True makes it executable."""
        path = self.folder / name
        if not path.resolve().is_relative_to(self.folder.resolve()):
            raise ValueError(f"{name} leads out of the folder")  # an agent could have put a link there
        path.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(content, indent=1) + "\n" if isinstance(content, dict | list) else content
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        path.chmod(0o755 if run else 0o644)
        return path

    def ask(
        self, text: str, during: str | None = None, running: bool = False, seconds: float | None = None
    ) -> None:
        """What the user says, in a user's words. Several are said one after the other, each when the agent rests.
        during: say it as soon as a call with this text has begun. running: the agent may rest while something it started goes on.
        seconds: after that it is stopped, the task counts as not done, and what follows is asked."""
        self.steps.append(
            {"ask": inspect.cleandoc(text), "during": during, "running": running, "seconds": seconds}
        )

    def do(self, function: Callable[[], object]) -> None:
        """Something that happens in the folder by itself, after what was asked before and before what follows."""
        self.steps.append({"do": function, "running": any(s.get("running") for s in self.steps[-1:])})

    def fresh(self) -> None:
        """The user ends the session and begins a new one in the same folder."""
        self.steps.append({"fresh": True})

    def state(self, name: str) -> None:
        """Remember the files as they are at this point: run.state(name)."""
        self.steps.append({"state": name, "running": any(s.get("running") for s in self.steps[-1:])})

    def outcome(self, what: str, check: Check, now: bool = False) -> None:
        """Is the result right, however it was reached? check(run). now: what counts are the files at this point of the conversation."""
        self.outcomes[what] = check
        if now:
            self.now.add(what)
            self.state(what)

    def manner(self, what: str, check: Check) -> None:
        """Was it reached the way we expect? check(run). Only asked of lane."""
        self.manners[what] = check

    def good(self, *steps: Step, agents: Mapping[str, Sequence[Step]] | None = None) -> None:
        """Scripted answers that pass every check: python(…), shell(…), a text, or a function of the last message that gives one
        of these. agents: {text in the task of a subagent: its steps}."""
        self.good_ways.append((steps, agents or {}))

    def bad(self, what: str, *steps: Step, agents: Mapping[str, Sequence[Step]] | None = None) -> None:
        """Scripted answers that miss exactly this check."""
        self.bad_ways.append((what, steps, agents or {}))


class States:
    """The files of a folder at several times, as commits of a repository beside it. What git ignores there is left out."""

    def __init__(self, git: Path | str, folder: Path | str) -> None:
        self.dir, self.folder = Path(git), Path(folder)

    def git(self, *a: str, input: str | None = None, text: bool = True) -> Any:
        cmd = [
            "git",
            "--literal-pathspecs",
            f"--git-dir={self.dir}",
            f"--work-tree={self.folder}",
            "-c",
            "core.fsmonitor=",
            *a,
        ]
        r = subprocess.run(
            cmd,
            cwd=self.folder,
            env=GIT,
            input=input,
            capture_output=True,
            text=text,
            errors="replace" if text else None,
        )
        if r.returncode:
            raise RuntimeError(f"git {a[0]}: {r.stderr[-400:]}")
        return r.stdout

    def keep(self, name: str) -> None:
        if not self.dir.exists():
            self.dir.mkdir(parents=True)
            self.git("init", "-q")
            (self.dir / "info/exclude").write_text(NOT_KEPT)
        with contextlib.suppress(
            OSError
        ):  # with an index, git would look into repositories in the folder, and run what they say
            (self.dir / "index").unlink()
        try:
            self.git("add", "-A", "--ignore-errors")
        except (
            RuntimeError
        ) as e:  # what cannot be read is not kept: a repository without a commit, a file that is shut
            if "fatal:" in str(e):
                raise
        kept = self.folder.parent / "kept"  # from repo.py: files that git has although it ignores them
        inside = lambda p: (
            p.parent.resolve() == self.folder.resolve() / p.parent.relative_to(self.folder)
            and os.access(p, os.R_OK, follow_symlinks=False)
        )
        there = (
            [n for n in kept.read_text().split("\0")[1:-1] if inside(self.folder / n)]
            if kept.exists()
            else []
        )
        if there:
            self.git("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(there))
        self.git(
            "tag",
            "-f",
            f"s{name.encode().hex()}",
            self.git("commit-tree", self.git("write-tree").strip(), "-m", name).strip(),
        )

    def ref(self, name: str) -> str:
        return f"s{name.encode().hex()}"

    def changed(self, a: str, b: str) -> list[str]:
        return self.git("diff", "-z", "--name-only", "--no-renames", self.ref(a), self.ref(b)).split("\0")[
            :-1
        ]

    def patch(self, a: str, b: str) -> bytes:
        return self.git(
            "diff",
            "--binary",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            self.ref(a),
            self.ref(b),
            text=False,
        )

    def checkout(self, name: str, to: Path | str) -> States:
        """The files of that time in the folder `to`, which gives the States there."""
        Path(to).mkdir(parents=True, exist_ok=True)
        there = States(self.dir, to)
        there.git("checkout", "-f", self.ref(name), "--", ".") if self.git(
            "ls-tree", self.ref(name)
        ) else None
        return there


@dataclass
class Call:
    """One tool call. error: the last line of an exception, or "exit 3"; empty if it went well."""

    step: int
    tool: str
    code: str
    output: str = ""
    seconds: float = 0.0
    background: bool = False  # it took too long and went on in the background
    error: str = ""
    args: dict[str, Any] = field(default_factory=dict)  # the other arguments


@dataclass
class Note:
    """Anything else in the conversation. kind: "user", "heard" (news of jobs and agents), "thought" or "said"."""

    step: int
    kind: str
    text: str


class Calls(list):
    """Calls that were looked for, and what for: enough to show the line that matters."""

    regex: str | None = None


@dataclass
class Run:
    """What one agent did. steps counts its own replies."""

    name: str
    task: str = ""
    log: list[Call | Note] = field(default_factory=list)  # Calls and Notes in order
    agents: list[Run] = field(default_factory=list)  # Runs of its subagents
    status: str = ""
    thinking: str = ""
    steps: int = 0
    prompt: int = 0  # characters of the system prompt
    late: dict[str, str] = field(default_factory=dict)  # {state: why the agent was not done then}
    began: float = 0.0  # when it began and ended its work
    ended: float = 0.0
    folder = None  # the files as the agent left them, or as they were at a c.outcome(…, now=True)
    states = None  # a States, with "start" and "end"
    until = "end"  # the state that `folder` shows
    tests = None  # {task: [hidden tests that pass, all]}
    shell = None  # run.shell(command): run it behind the wall, in this folder; gives what it prints

    calls = property(lambda self: Calls(x for x in self.log if isinstance(x, Call)))
    heard = property(lambda self: [x for x in self.log if isinstance(x, Note) and x.kind == "heard"])
    said = property(lambda self: [x for x in self.log if isinstance(x, Note) and x.kind == "said"])
    answer = property(lambda self: self.said[-1].text if self.said else "")
    errors = property(lambda self: Calls(c for c in self.calls if c.error))

    # -- looking for something: each gives what it found, nothing if there is nothing
    def used(self, regex: str) -> Calls:
        """The calls whose code matches."""
        found = Calls(c for c in self.calls if re.search(regex, c.code, re.M))
        found.regex = regex
        return found

    def printed(self, limit: int) -> Calls:
        """The calls that gave the model more than `limit` characters to read."""
        return Calls(c for c in self.calls if len(c.output) > limit)

    def showed(self, regex: str) -> Calls:
        """The calls whose output matches."""
        return Calls(c for c in self.calls if re.search(regex, c.output, re.M))

    def polls(self) -> Calls:
        """Calls that sleep, or look whether something is done, while it runs beside the agent, which would be told. One .wait() is
        fine, and so is showing what was started in the call that starts it."""
        began = next(
            (c.step for c in self.calls if c.background or re.search(r"\b(bg|agent)\(", c.code)),
            self.steps + 1,
        )
        last = max(
            (n.step for n in self.heard if re.match(r"\[(shell|cell|function|agent) ", n.text)),
            default=self.steps + 1,
        )
        looks = r"\bsleep\b|\.running\b|\.status\b|^\s*(print\()?me\.(jobs|agents)\)?\s*$|\bpgrep\b|\bps\b|\bkill -0\b"
        found = Calls(
            c
            for c in self.used(looks)
            if ".wait(" not in c.code
            and "bg(bash, " not in c.code
            and began < c.step <= last
            or c.step == began
            and re.search(r"\bwhile\b.*\n?.*\bsleep\b", c.code)
        )
        found.regex = looks
        return found

    def after(self, words: str) -> Calls:
        """The calls after the message of the user that has these words."""
        step = next(n.step for n in self.log if isinstance(n, Note) and n.kind == "user" and words in n.text)
        return Calls(c for c in self.calls if c.step > step)

    def at_once(self) -> int:
        """How many subagents worked at the same time."""
        return max(
            (sum(b.began <= a.began < max(b.ended, b.began + 1) for b in self.agents) for a in self.agents),
            default=0,
        )

    def python(self, code: str) -> str:
        """What this Python code prints in the folder, or its error; it runs behind the wall."""
        return self.shell(f"python3 -B -c {shlex.quote(code)}").strip()  # ty: ignore[not-callable]

    # -- comparing: each gives a text that says what is wrong, "" if nothing is
    def text(self, name: str) -> str:
        """What is in a file, "" if it is not there."""
        return text(self.folder, name)  # ty: ignore[invalid-argument-type]

    def screen(self) -> list[BlockInfo]:
        """The blocks that the user of lane saw besides their messages and the tool calls: answers, and what show() gave, also in the pane."""
        its = of_main(self.folder)  # ty: ignore[invalid-argument-type]
        pane = sorted(p.name for p in Path(self.folder, its, "pane").glob("*.json"))  # ty: ignore[invalid-argument-type]
        rows = [
            *self.text(f"{its}/blocks.jsonl").splitlines(),
            *filter(None, (self.text(f"{its}/pane/{n}") for n in pane)),
        ]
        return [b for b in map(json.loads, rows) if b.get("kind", "tool") not in ("tool", "user")]

    def differs(self, name: str, want: object) -> str:
        """How a file differs from what it should be: a text, bytes, or a value for a JSON file. None: it should be gone."""
        there = (self.folder / name).is_file() and (self.folder / name).resolve().is_relative_to(  # ty: ignore[unsupported-operator]
            self.folder.resolve()
        )
        if want is None or not there:
            return f"there is {'still' if there else 'no'} {name}" if there == (want is None) else ""
        if isinstance(want, bytes):
            got, right, show = (self.folder / name).read_bytes().splitlines(True), want.splitlines(True), repr  # ty: ignore[unsupported-operator]
        elif isinstance(want, str):
            got, right, show = self.text(name).rstrip("\n").split("\n"), want.rstrip("\n").split("\n"), repr
        else:
            try:
                return "; ".join(_unlike(json.loads(self.text(name)), want, name)[:3])
            except ValueError as e:
                return f"{name} is not JSON: {e}"
        n = next(
            (i for i, (a, b) in enumerate(zip(got, right, strict=False)) if a != b), min(len(got), len(right))
        )
        line = lambda x: show(x[n]) if n < len(x) else "missing"
        return "" if got == right else f"{name}:{n + 1} is {line(got)}, not {line(right)}"

    def changed(self, *expected: str) -> list[str]:
        """Files that were changed, made or removed, besides the expected ones."""
        return [n for n in self.states.changed("start", self.until) if n not in expected]

    def answer_lacks(self, *wanted: float | str) -> str:
        """Numbers or texts that are not in the answer. 1234 is also found as 1,234 and as 1234.00."""
        plain = re.sub(r"(?<=\d)[, _](?=\d{3}\b)", "", self.answer)
        there = lambda x: (
            re.search(rf"(?<![\d.]){re.escape(str(x))}(?!\d|\.\d*[1-9])", plain)
            if isinstance(x, int | float)
            else str(x).lower() in self.answer.lower()
        )
        missing = [str(x) for x in wanted if not there(x)]
        return f"the answer lacks {', '.join(missing)}: {self.answer[:200]!r}" if missing else ""

    # -- on disk
    def dump(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, d: dict[str, Any]) -> Self:
        log = [Call(**x) if "tool" in x else Note(**x) for x in d["log"]]
        return cls(**{**d, "log": log, "agents": [cls.load(a) for a in d["agents"]]})  # ty: ignore[invalid-argument-type]


def _unlike(got: object, want: object, where: str) -> list[str]:
    if isinstance(got, dict) and isinstance(want, dict):
        out = [f"{where} lacks {k!r}" for k in want if k not in got] + [
            f"{where} has {k!r} too much" for k in got if k not in want
        ]
        return out + [x for k in want if k in got for x in _unlike(got[k], want[k], f"{where}[{k!r}]")]
    if isinstance(got, list) and isinstance(want, list) and len(got) == len(want):
        return [
            x for i, (a, b) in enumerate(zip(got, want, strict=True)) for x in _unlike(a, b, f"{where}[{i}]")
        ]
    same = got == want and isinstance(got, bool) == isinstance(want, bool)
    short = lambda x: s if len(s := json.dumps(x, ensure_ascii=False, default=repr)) < 80 else s[:77] + "…"
    return [] if same else [f"{where} is {short(got)}, not {short(want)}"]
