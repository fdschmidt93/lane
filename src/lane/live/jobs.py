"""Work that takes time: shell commands, cells and background functions. All are Jobs."""

from __future__ import annotations

import codecs
import contextlib
import copy
import inspect
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from concurrent.futures import CancelledError
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn

from lane.core import procs
from lane.core.box import open_own
from lane.core.loop import Entry, Guard, Stop, force, let_go, name_of

from . import attention, hints, hooks, state, versions

if TYPE_CHECKING:
    from string.templatelib import Interpolation, Template  # ty: ignore[import-not-found]

    from IPython.lib.pretty import RepresentationPrinter

    from .agents import Agent
    from .turn import Yours

# The state is saved when the script has run, and on `exit` by the trap, which the script may replace by its own.
# It is whole if the last `echo` could be written: `declare` does not say that the disk is full.
# The RETURN trap runs when the script (or one in it) has ended without `exit`: it notes the codes of the last pipeline.
PRELUDE = """__env=$1; __cwd=$2; __code=$3; __script=$4; __vars=$5; __keep=$6; shift 6
[ -r "$__env" ] && { __here=$PWD; . "$__env"; PWD=$__here; }
__saved=
__save() {
  __c=$?; set +xa; [ -z "$__saved" ] || return "$__c"; __saved=1
  if [ -n "$__keep" ]; then
    (umask 077; unset __c __pipe LANE_JOB; pwd >"$__cwd.$$" && declare -px >"$__env.$$.new" && echo >>"$__env.$$.new") && command -p mv -f "$__env.$$.new" "$__env.$$"
  fi
  echo "$__c" "$@" >"$__code"
}
trap '{ __save; } 2>/dev/null' EXIT
. "$__vars"
__pipe=; trap '{ __pipe=("${PIPESTATUS[@]}"); } 2>/dev/null' RETURN
. "$__script" "$@"
{ __save "${__pipe[@]}"; } 2>/dev/null
exit $__c
"""
# bash refuses to set these, or does it itself; the last one marks our processes
SPECIAL = {"BASHOPTS", "SHELLOPTS", "EUID", "PPID", "UID", "PWD", "LANE_JOB"}
# exit 1 of these is an answer
ANSWERS = {"grep", "egrep", "fgrep", "rg", "test", "[", "[[", "diff", "cmp", "pgrep", "git"}


class Text(str):
    """What a job has printed."""

    @property
    def lines(self) -> list[str]:
        return [x.removesuffix("\r") for x in self.removesuffix("\n").split("\n")] if len(self) else []

    @property
    def out(self) -> Text:
        """The text itself: a job has .out, too."""
        return Text(self)

    stdout = out


class Output(Text):
    """What bash() returns: stdout without the newline at its end, an ordinary str. Also .lines (a list) .ok .returncode .stderr .stdout."""

    HINTS = hints.table(
        {
            "output text": "it is the text itself; .stdout is the same with the newline at its end",
            "err error": "use .stderr",
            "code exit_code exitcode": "use .returncode",
            "json": "use json.loads(x)",
            "grep head tail sub": 'filter in bash, or in Python: [l for l in x.lines if "a" in l], x.lines[-20:]',
            "wait result": "bash() has waited already and returned the output itself; bg(bash, script) gives a job, which has .wait()",
            "stop kill on_line running name path again": "bash() has ended; bg(bash, script) gives a job that runs beside you",
        }
    )
    _data, _err, _code, _how, _minor, _seen, _script = b"", "", 0, "", False, False, ""

    def __new__(cls, text: str = "", **fields: Any) -> Output:
        x = super().__new__(cls, text)
        x.__dict__.update(fields)
        return x

    @property
    def ok(self) -> bool:
        """Did it end with exit 0, and the commands before a pipe too?"""
        self._seen = True
        return not self._how

    @property
    def returncode(self) -> int:
        self._seen = True
        return self._code

    @property
    def stderr(self) -> str:
        self._seen = True
        return self._err

    @property
    def stdout(self) -> Text:
        return Text(self._data, "utf-8", "replace")

    def __iter__(self) -> NoReturn:
        raise TypeError("this is one string: iterate .lines")

    def __getattr__(self, name: str) -> NoReturn:
        raise AttributeError(
            self.HINTS.get(name)
            or f"no {name!r}: what bash() returns is a str with .lines .ok .returncode .stderr .stdout"
        )

    def shown(self) -> str:
        self._seen = True
        return "\n".join(x for x in (str(self), self._err.rstrip("\n"), self._how and f"[{self._how}]") if x)

    def _repr_pretty_(self, p: RepresentationPrinter, cycle: bool) -> None:
        p.text(self.shown() if len(p.stack) == 1 else repr(self))

    def complaint(self) -> str:
        """What to say if nobody looked at a failure."""
        if self._seen or not self._how or self._minor and not len(self) and not self._err:
            return ""
        from .turn import view

        why = view(self._err.strip(), limit=1000) or (self.lines or [""])[-1][-200:]
        return f"`{_first(self._script)}` ended with {self._how}{why and ': '}{why}"


def _first(script: str) -> str:
    line = " ".join(script.split())
    return f"{line[:60]}{'…' if len(line) > 60 else ''}"


def _commands(script: str) -> list[list[str]]:
    """The words of each command in the last pipeline. A guess: whoever uses it compares the number with bash's."""
    out, cur, inside = [], [], False
    last = re.sub(r"\\\n|(?<=\|)[ \t]*\n", " ", script).strip().rpartition("\n")[2]
    lex = shlex.shlex(last[:10_000], posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        for t in lex:
            inside = t == "[[" or inside and t != "]]"
            if not inside and t in ("|", "|&"):
                out, cur = [*out, cur], []
            elif not inside and re.fullmatch(r"[;&|]+", t):
                out, cur = [], []
            elif cur or not re.fullmatch(r"\w+=.*|!|[(){}]+|then|do|if|command|sudo", t):
                cur.append(t)
    except ValueError:
        return []
    return [*out, cur]


def _judge(code: int, pipe: list[int], script: str) -> tuple[str, bool]:
    """How a script failed ("" if it did not), and whether that may be a mere "no"."""

    def answer(x: int, cmd: list[str]) -> bool:
        return (
            x == 1
            and not ANSWERS.isdisjoint(cmd[:1])
            or x in (1, 123)
            and cmd[:1] == ["xargs"]
            and not ANSWERS.isdisjoint(cmd)
        )

    cmds = _commands(script)
    # 141 before a pipe: the next command had read enough, as in `yes | head -1`; with pipefail it is the code of the script
    known = cmds if len(cmds) == len(pipe) else [[]] * len(pipe)
    bad = [x for x, cmd in zip(pipe[:-1], known, strict=False) if x not in (0, 141) and not answer(x, cmd)]
    if code and not (code == 141 and pipe[-1:] == [0]):
        return f"exit {code}", not bad and bool(cmds) and answer(code, cmds[-1])
    return f"exit {bad[0]} before the pipe" if bad else "", False


def unseen(failures: list[Output]) -> list[str]:
    """Lines about failed commands whose result nobody looked at; forgets them."""
    rows = list(dict.fromkeys(x for x in map(Output.complaint, failures) if x))
    for x in failures:
        x._seen = True
    failures.clear()
    return rows[:3] + ([f"{len(rows) - 3} more commands failed"] if len(rows) > 3 else [])


def _note(out: Output) -> None:
    """Give a failed result to the cell, function or rule that got it. It reports what nobody has looked at when it ends."""
    from . import cells

    by = cells.owner(guess=True)
    if out._how and by is not None:
        (by.setdefault("failures", []) if isinstance(by, dict) else by.failures).append(out)


def _inside(who: str, failures: list[Output]) -> str:
    return "\n".join(f"[in {who}: {x}]" for x in unseen(failures))


def _handled(rule: Entry) -> None:
    """The handler of a rule has run. If the same command fails every time, that is told once."""
    attention.once(rule, _inside(name_of(rule["do"]), rule.get("failures", [])))


state.loop.ran = lambda rule: _handled(rule)


class Jobs(dict):
    """All jobs by name; `jobs` prints the ones that matter, `for j in jobs` gives them, not their names."""

    def __iter__(self) -> Iterator[Job]:  # a copy: jobs begin and end meanwhile
        return iter(list(self.values()))

    def __missing__(self, name: str) -> NoReturn:
        raise KeyError(f"no {name!r}; the latest are {', '.join(list(self.keys())[-8:])}")

    def running(self) -> list[Job]:
        return [j for j in self if j.running]

    def beside(self) -> list[Job]:
        """Those that run now, without the cell that asks and what has started that."""
        from . import cells

        by, asks = cells.owner(), []
        while isinstance(by, Job):
            asks, by = [*asks, by], by.starter
        return [j for j in self.running() if not any(j is x for x in asks)]

    def __repr__(self) -> str:
        rows = [*self.beside(), *[j for j in self if j.backgrounded and not j.running][-8:]]
        return "\n".join(map(repr, rows)) or "no jobs"


jobs = Jobs()
state.live.entries[__name__] = lambda: [x for j in list(jobs) for x in list(j.watches.values())]
_ids = itertools.count(1)
_unsaved: list[str] = []  # rows of jobs.jsonl that the disk had no room for


def _record(rec: dict[str, Any]) -> None:
    """A line of jobs.jsonl, from which the next process takes over; the last one of a job counts."""
    _unsaved.append(json.dumps(rec) + "\n")
    with contextlib.suppress(OSError):  # a full disk: with the next one
        with open_own(state.dir / "jobs.jsonl", "a") as f:
            f.writelines(_unsaved)
        _unsaved.clear()


class NotRun(RuntimeError):
    """What was asked for has not begun; the text says all about it."""


def place(letter: str, end: str = ".txt", ids: Iterator[int] = _ids) -> tuple[Path, int]:
    """The folder and a number for the files of a new job; those of an earlier process of this session stay."""
    try:
        d = state.make(state.dir / "out")
        probe = d / ".probe"
        probe.write_bytes(b"\n")  # also a full disk shows here, before anything runs
        probe.unlink(missing_ok=True)
    except OSError as e:
        why = f"the folder of this conversation cannot be written ({e.strerror})" if e.strerror else e
        raise NotRun(f"not run: {why}") from None
    return d, next(n for n in ids if not (d / f"{letter}{n}{end}").exists())


class Job:
    """What runs in the background: see bg() in kit.py.

    Attributes, besides those there:
        .running: bool
        .name: str
        .path: Path  # the file with its output
        .done: threading.Event  # .done.wait(5) waits, but takes no result and does not raise
    """

    HINTS = hints.table(
        {
            "report result text output stdout last_text answer": "use .out for what there is so far, .wait() for the result",
            "kill cancel terminate": "use .stop()",
            "lines grep tail peek": 'use .out.lines: j.out.lines[-20:], [l for l in j.out.lines if "a" in l]',
            "ok state": "use .status, .running or .returncode; for the end r = j.wait(), then r.ok",
            "stderr err": "use .out, which has both; of a script also .wait().stderr",
            "again": "start it again with bg(bash, script)",
        }
    )
    kind, how, minor = "job", "", False
    away = False  # it has ended while lane was gone
    into: dict[str, list[Any]]  # what it prints and shows goes there, see cells.into()
    thread: threading.Thread | None = None
    guard: Guard | None = None
    shown = ""  # the value of a function, as text
    whole: int | None = None  # how many bytes of the file are lines that stay as they are; None: all of it
    # why output is missing, and what stopped it: a time limit, the user, a failed input=
    lost, cause = "", ""
    told = False  # its end has gone through attention.policy
    block: str | None = None  # the command of the user that it is, on the screen
    theirs: Yours | None = None  # the one that it belongs to, see turn.by_user()
    # those that it has from wait() of agents; if this process dies before its end, you are told of them again
    reports: tuple[tuple[Agent, dict[str, Any]], ...] = ()
    cut = False  # whether such a wait() was broken off
    waits = False  # whether it has waited for a job or an agent
    # commands whose result it has from wait(); if this process dies before its end, the next one tells of them, see adopt()
    had: tuple[Job, ...] = ()

    starter: Code | None
    rule: Entry | None

    def __init__(self, name: str, path: Path | str, backgrounded: bool = False) -> None:
        from . import cells, turn

        base, n = name, itertools.count(2)
        while name in jobs and jobs[name].running:
            name = f"{base}-{next(n)}"
        self.name, self.path = name, Path(path)
        self.returncode: int | None = None  # while it runs
        self.error: BaseException | None = None
        self.started = time.time()
        self.ended: float | None = None
        # backgrounded: its end is told, unless it is quiet because somebody waits for it or stopped it
        self.seen, self.skipped, self.quiet, self.backgrounded = 0, 0, False, backgrounded
        self.done = threading.Event()
        self.failures: list[Output] = []
        self.watches: dict[re.Pattern[str], dict[str, Any]] = {}  # see on_line()
        self.block, self.theirs = (getattr(turn.hand, "block", None) or {}).get("id"), turn.by_user()
        if self.theirs:
            self.theirs.jobs.append(self)
        by = cells.owner()
        self.starter, self.rule = (None, by) if isinstance(by, dict) else (by, by and by.rule)  # ty: ignore[invalid-assignment]
        jobs.pop(name, None)
        jobs[name] = self

    def __getattr__(self, name: str) -> NoReturn:
        raise AttributeError(
            self.HINTS.get(name)
            or f"a job has no {name!r}; it has .out .wait() .stop() .on_line(pattern, do) .name .running"
        )

    # -- output -----------------------------------------------------------------------------------
    @property
    def out(self) -> Text:
        """What it has printed so far."""
        data = b""
        with contextlib.suppress(OSError):
            data = self.path.read_bytes()
        return Text(data, "utf-8", "replace")

    def fresh(self, most: int = 1_000_000) -> str:
        """Output since the last look; if that is a flood, only its beginning and its end."""
        with contextlib.suppress(OSError), open(self.path, "rb") as f:
            size = max(self.seen, f.seek(0, os.SEEK_END))
            self.skipped = max(0, size - self.seen - 2 * most)
            f.seek(self.seen)
            data = f.read(most if self.skipped else size - self.seen)
            if self.skipped:
                f.seek(size - most)
                data += b"\n" + f.read(most)
            chars = codecs.getincrementaldecoder("utf-8")("replace")
            text = chars.decode(data, final=not self.running)
            # the first bytes of a character that is not complete yet
            self.seen = size - len(chars.getstate()[0])
            return text if self.running else text + self.lost
        return "" if self.running else self.lost

    # -- control -----------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return not self.done.is_set()

    def wait(self, timeout: float | None = None) -> Any:
        """Wait for the end and return the result: of a script the same as bash(), of a function its value or its exception,
        of a cell what it has printed.
        After `timeout` only the waiting ends, with a TimeoutError; the job goes on."""
        from . import cells

        if self.thread is threading.current_thread():
            raise RuntimeError("this would wait for itself")
        end = None if timeout is None else time.monotonic() + seconds(timeout)
        self.quiet = True  # you get the result here, so you are not told again
        if isinstance(by := cells.owner(), Job):
            by.waits = True
            by.had += (self,) * (self.kind == "shell")
        try:
            while not self.done.wait(0.05):
                self.quiet = True  # also after another wait() has given up
                if end and time.monotonic() > end:
                    raise TimeoutError(
                        f"{self.name} still runs after {_span(timeout)}; only the waiting has ended. .out has its output so far"
                    )
        except BaseException:
            self.quiet = False
            if isinstance(by, Job):
                by.had = tuple(j for j in by.had if j is not self)
            raise
        attention.drop(self)
        return self._result()

    def _result(self) -> Any:
        return self.out

    def on_line(self, pattern: str | re.Pattern[str], do: Callable[[str], object] | None) -> Job:
        """Call do(line) for each output line that matches, also for those already there. For the same pattern the last `do` counts; None ends it."""
        if do is not None and not callable(do):
            raise TypeError(
                f"on_line() takes a pattern and a function that gets the line, such as wake, not {do!r}"
            )
        watch = re.compile(pattern)
        if old := self.watches.pop(watch, None):
            state.loop.halt(old)
        if do:
            rule = self.watches[watch] = {"on": f"line {pattern}", "do": do, "off": False}
            threading.Thread(target=self._follow, args=(watch, rule), daemon=True).start()
        if rec := getattr(
            self, "rec", None
        ):  # the next process cannot call them, but can say that they are gone
            _record({**rec, "watches": [w.pattern for w in self.watches]})
        return self

    def _follow(self, pattern: re.Pattern[str], rule: dict[str, Any]) -> None:
        pos, rest = 0, b""
        while not rule.get("gone"):
            ended, whole, data = self.done.is_set(), self.whole, b""
            with contextlib.suppress(OSError), open(self.path, "rb") as f:
                f.seek(pos)
                data = f.read(1_000_000 if whole is None else min(1_000_000, whole - pos))
                pos += len(data)
                *full, rest = (rest + data).split(b"\n")
                if ended and not data and rest:
                    full.append(rest)
                for raw in full:
                    line = raw.decode("utf-8", "replace")
                    if pattern.search(line):
                        state.loop.queue(rule, line)
            if data:
                continue
            if ended:
                return
            self.done.wait(0.05)

    def finish(self, code: int, error: BaseException | None = None, how: str | None = None) -> None:
        self.returncode, self.error, self.ended = code, error, self.ended or time.time()
        self.how = how if how is not None else f"exit {code}" if code else ""
        # a command has deleted .lane, such as `git clean -dfx`
        if not self.path.exists() and self.kind != "shell":
            self.lost = "[output is missing: its file was deleted]"
        try:
            for a, r in self.reports:
                # nobody has seen it
                if self.how and (self.cut or code == 130) and f"{r['report']}\n" not in self.out:
                    text = attention.describe({**r, "on": "agent.done", "agent": a.name})
                    attention.put(text, about=a, id=r["id"])
                else:
                    state.send("forget", ids=[r["id"]])
        finally:  # describe() may be the agent's own, and wrong
            for j in self.had:
                j.told and j.path.with_suffix(".vars").unlink(missing_ok=True)
            self.done.set()
            with attention.lock:
                waiting = bool(attention.held)
            # not for what was waited for: a handler that calls bash() would start itself again for ever
            if self.backgrounded:
                # for a handler e.job is this job itself, e["job"] its name
                state.loop.emit(
                    "job.exit", self.rule, self, job=self.name, kind=self.kind, code=code, ok=not self.how
                )
            elif waiting:
                state.loop.emit("cell.end", job=self.name)

    def stop(self, grace: float = 2.0, quiet: bool = True) -> Job:
        """End it and everything it started. You are not told about an end that you caused; quiet=False is for the user."""
        self.quiet = self.quiet or quiet
        if self.running:
            self.cause = self.cause or ("stopped" if quiet else _stopped())
        self._end(grace)
        return self

    def _end(self, grace: float) -> None:
        raise NotImplementedError

    @property
    def status(self) -> str:
        """A word, as with an agent: running, ok, stopped, exit 3."""
        return "running" if self.running else self.how or "ok"

    def __repr__(self) -> str:
        t = (self.ended or time.time()) - self.started
        n = 0
        with contextlib.suppress(OSError):
            n = self.path.stat().st_size
        return f"<{self.kind} {self.name}: {self.status}, {t:.1f}s, {n} bytes in {state.rel(self.path)}{self._what()}>"

    def __format__(self, spec: str) -> str:  # f"{e.job} failed"
        return format(self.name, spec)

    # e.job == "build", e.job in ("a", "b"), results[e.job]: its name does, too
    def __eq__(self, other: object) -> bool:
        return self is other or isinstance(other, str) and other == self.name

    def __hash__(self) -> int:
        return hash(self.name)

    def _what(self) -> str:
        return ""

    def _at(self) -> str:
        """Where it is, for one that moves to the background."""
        return ""

    def brief(self) -> dict[str, Any]:
        """What the interface shows of it."""
        return {
            "name": self.name,
            "kind": self.kind,
            "title": self._what().strip(" `"),
            "since": self.started,
            "path": str(self.path),
            "ended": self.ended,
            "how": self.how,
        }


def seconds(t: float | str) -> float:
    """30, "30s", "5m", "1h30m", "2d" → seconds."""
    if isinstance(t, (int, float)):
        return float(t)
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", t)
    if not parts or re.sub(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)|\s", "", t):
        raise ValueError(f"not a duration: {t!r} (try 30, '30s', '5m', '1h30m')")
    return sum(float(n) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}[u] for n, u in parts)


def _span(t: float | str | None) -> str:
    return f"{t:g}s" if isinstance(t, (int, float)) else str(t)


def _venv() -> dict[str, str]:
    """The project's .venv as if activated, so that python, pytest and the like are the project's."""
    own = os.path.join(sys.prefix, "bin")  # may be uv's temporary environment around the project's
    path = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p != own]
    for d in [state.root, *Path(state.root).parents]:
        if (Path(d) / ".venv/bin/python").exists():
            return {
                "PATH": os.pathsep.join([str(Path(d) / ".venv/bin"), *path]),
                "VIRTUAL_ENV": str(Path(d) / ".venv"),
            }
        if (Path(d) / "pyproject.toml").exists() or (Path(d) / ".git").exists():
            break
    return {}


def _stopped() -> str:
    """How a job ends that was stopped, but not by you."""
    from .turn import engine

    return f"stopped {engine.get('why', 'by the user')}"  # an agent may have an older copy of turn.py


class Shell(Job):
    kind = "shell"
    proc: subprocess.Popen[bytes] | None = None
    timer: threading.Timer | None = None
    _got: Output | None = None
    broken: BaseException | None = None  # the exception of input=, if that was why lane stopped it
    forgot = False  # its folder and variables could not be saved

    def __init__(
        self,
        script: str | Template,
        args: tuple[object, ...] = (),
        name: str | None = None,
        cwd: Path | str | None = None,
        keep: bool = False,
        input: Any = None,
        timeout: float | str | None = None,
        split: bool = False,
        backgrounded: bool = False,
    ) -> None:
        """keep: the tool, whose folder and variables carry over. split: stdout and stderr go to files of their own; for a
        job that runs beside you they are also brought together in `path`."""
        from . import turn

        script, vars = _template(script) if type(script).__module__ == "string.templatelib" else (script, {})
        if not isinstance(script, str):
            raise TypeError(f"a script is text, not a {type(script).__name__}: bash('ls \"$1\"', folder)")
        # a sourced file gets them, too
        if args and "$" not in script and not re.search(r"(^|[;&|(\n])\s*(source|\.)\s", script):
            raise TypeError("the script does not use its arguments")
        if isinstance(input, dict):
            raise TypeError("use input=json.dumps(x)")
        script = hooks.run("shell", script, [*map(str, args), *vars.values()])
        limit = None if timeout is None else seconds(timeout)
        d, n = place("b", ".sh")
        versions.settle()  # what changes from now on may be the work of this command
        path = d / f"b{n}.txt"
        self.script, self.keep = script, keep
        self.names = (
            {f"${i}": [str(x)] for i, x in enumerate(args, 1)}
            | {"$@": [*map(str, args)]}
            | {f"${{{k}}}": [v] for k, v in vars.items()}
        )
        self.outfile, self.errfile = d / f"b{n}.out" if split and backgrounded else path, d / f"b{n}.err"
        self.codefile = d / f"b{n}.code"
        self.shell_env, self.shell_cwd = state.dir / "env.sh", state.dir / "cwd"
        self.shell_base = state.dir / "env.json"
        self.last = self._last()
        self.folder, at = self._start() if keep else (state.path(cwd or ""), None)
        self.env = {
            **os.environ,
            **_venv(),
            "PWD": str(at),
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "TERM": "dumb",
            "PYTHONUNBUFFERED": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LANE_JOB": str(state.dir),
        }
        self.before = self._kept()
        super().__init__(name or f"b{n}", path, backgrounded)  # from here on it is in `jobs`
        # of the user: if this process ends, it goes on as theirs in the next one, see Session.by_hand()
        if shown := getattr(turn.hand, "block", None):
            turn.block("tool", **shown, job=self.name)
        stdin, held = None, []
        try:
            source = _source(d / f"b{n}.sh", script if script.endswith("\n") else script + "\n", held)
            env, changes = self._since_last()
            # shell variables, not exported ones: big values are fine and children do not see them
            varsfile = d / f"b{n}.vars"
            given = _source(
                varsfile,
                "\n".join([*changes, *(f"{k}={shlex.quote(v)}" for k, v in vars.items())]) + "\n",
                held,
            )
            files = [self.shell_env, self.shell_cwd if keep else "", self.codefile, source, given]
            stdin, feed = _stdin(input, d)
            with (
                open(self.outfile, "wb") as out,
                open(self.errfile if split else os.devnull, "wb") as err,
                versions.quiet(),
            ):
                self.proc = self._popen(
                    [
                        shutil.which("bash") or "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        PRELUDE,
                        "bash",
                        *map(str, files),
                        "1" if keep else "",
                        *map(str, args),
                    ],
                    stdin=stdin or subprocess.PIPE,
                    stdout=out,
                    stderr=err if split else subprocess.STDOUT,
                    start_new_session=True,
                    env={**env, "PWD": str(self.folder)},
                    pass_fds=held,
                )
                self.pid = self.proc.pid
            rec = {
                "name": self.name,
                "pid": self.pid,
                # in the folder of the conversation, which may get another name
                "path": self.path.relative_to(state.dir).as_posix(),
                "code": self.codefile.relative_to(state.dir).as_posix(),
                "script": script,
                "folder": str(self.folder),
                "lane": _lane(),
                "born": procs.born(self.pid),
                "since": self.started,
            }
            if limit is not None:
                rec["until"] = time.time() + limit, f"stopped after {_span(timeout)}"
            self.rec = rec
            _record(rec)
            self._limit(rec)
            threading.Thread(target=self._watch, daemon=True).start()
            if feed:
                threading.Thread(target=self._feed, args=(feed,), daemon=True).start()
        except BaseException:  # nothing would ever tell that it ended
            if self.proc:
                self._signal(signal.SIGKILL)
            self._forget()
            raise
        finally:
            if stdin:
                stdin.close()
            for fd in held:
                os.close(fd)

    def _feed(self, items: Iterator[Any]) -> None:
        """input= from an iterable: one item per line, as they come."""
        try:
            with self.proc.stdin as pipe:  # ty: ignore[invalid-context-manager]
                try:
                    for x in items:
                        pipe.write(x if isinstance(x, bytes) else _bytes(str(x).removesuffix("\n") + "\n"))
                        pipe.flush()
                except BrokenPipeError:
                    raise
                except BaseException as e:
                    # while the pipe is open: its end would look like the end of the input
                    self.broken = e
                    self._expire(f"stopped because input= raised {type(e).__name__}: {e}")
        except BrokenPipeError:
            pass  # the command had read enough

    def _limit(self, rec: dict[str, Any]) -> None:
        if "until" in rec:
            end, cause = rec["until"]
            self.timer = threading.Timer(
                min(max(0, end - time.time()), threading.TIMEOUT_MAX), self._expire, (cause,)
            )
            self.timer.daemon = True
            self.timer.start()

    def _expire(self, cause: str) -> None:
        if self.running:
            self.cause = cause
            self.stop(quiet=False)

    def _last(self) -> dict[str, str] | None:
        """The variables and the folder ("PWD") that Python had when the last %%bash cell ended, or None."""
        with contextlib.suppress(OSError, ValueError):
            return json.loads(self.shell_base.read_text()) if self.shell_env.exists() else None

    def _start(self) -> tuple[Path, str]:
        """(where a %%bash cell starts, where Python is). As with variables, what Python has changed since the last cell counts, else what that left."""
        was = (self.last or {}).get("PWD")
        try:
            at = str(state.here())
        except FileNotFoundError:
            if not was:
                raise
            at = was
        if at == was and self.shell_cwd.exists():
            return Path(os.fsdecode(self.shell_cwd.read_bytes()).removesuffix("\n")), at
        return state.here(), at

    def _popen(self, command: list[str], **options: Any) -> subprocess.Popen[bytes]:
        """Start it in its folder, or not at all if that is gone: `rm -rf *` was meant for that one."""
        state.standing(self.folder)
        try:
            return subprocess.Popen(command, cwd=self.folder, **options)  # ty: ignore[invalid-explicit-return]
        except FileNotFoundError:
            if self.folder.is_dir():
                raise
            if self.keep:
                self.shell_cwd.unlink(missing_ok=True)
            raise FileNotFoundError(
                f"the folder {self.folder} is gone. Nothing was run; the next one starts in {state.here()}"
                if self.keep
                else f"there is no folder {self.folder}"
            ) from None

    def _since_last(self) -> tuple[dict[str, str], list[str]]:
        """(environment to start with, lines that set what Python changed). Bash's own saved state supplies the rest,
        so that a variable which the last script changed or unset does not come back."""
        last = self.last
        if last is None:
            return self.env, []
        plain = {k for k in {*self.env, *last} if re.fullmatch(r"[A-Za-z_]\w*", k, re.A) and k not in SPECIAL}
        lines = [
            f"export {k}={shlex.quote(v)}" for k, v in self.env.items() if k in plain and last.get(k) != v
        ]
        lines += [f"unset -v {k}" for k in last if k in plain and k not in self.env]
        return {k: v for k, v in self.env.items() if k not in plain}, lines

    def _kept(self) -> list[bytes]:
        """Folder and variables that %%bash cells hand on."""
        return [
            f.read_bytes() if f.exists() else first
            for f, first in ((self.shell_cwd, os.fsencode(f"{state.root}\n")), (self.shell_env, b""))
        ]

    def _over(self) -> bool:
        return self.proc.poll() is not None

    def _watch(self) -> None:
        """Wait for the end. Whatever goes wrong meanwhile, such as a full disk: who waits for the command must hear of it."""
        try:
            self._reap()
        except Exception as e:
            why = f"lane could not keep all of its result: {type(e).__name__}: {e}"
            if self.done.is_set():
                return state.hold(f"[{self.name}: {why}]")
            while not self._over():
                time.sleep(0.05)
            code = self.proc.returncode if self.proc else -1
            self.finish(code if code >= 0 else 128 - code, how=f"exit {code}; {why}")

    def _merge(self) -> None:
        """Bring the two streams together in `path`, line by line as they arrive, for .out and .on_line. Lines that have not ended, such as a
        progress bar or a question, stand at the end of the file until they do."""
        rest, shown, pause, self.whole = [b"", b""], b"", 0.002, 0
        with open(self.path, "wb") as to, open(self.outfile, "rb") as out, open(self.errfile, "rb") as err:
            while True:
                ended, more, new = self._over(), False, b""
                for i, f in enumerate((out, err)):
                    data = f.read(1_000_000)
                    more = more or len(data) == 1_000_000
                    full, newline, part = (rest[i] + data).rpartition(b"\n")
                    if len(part) > 1_000_000:  # too long to wait for its end
                        full, newline, part = full + newline + part, b"", b""
                    new += full + newline
                    rest[i] = part
                tail = b"".join(rest)
                if (new + tail).startswith(shown):
                    to.write((new + tail)[len(shown) :])
                else:
                    to.seek(self.whole)
                    to.write(new + tail)
                    to.truncate()
                to.flush()
                self.whole, shown = self.whole + len(new), tail
                if more:
                    continue
                if ended:
                    self.whole = None
                    return
                time.sleep(pause)
                pause = min(2 * pause, 0.05)

    def _reap(self) -> None:
        if self.outfile != self.path:
            self._merge()
        code = self.proc.wait()
        folder, env = self._kept()
        new = {f: f"{f}.{self.pid}" for f in (self.shell_cwd, self.shell_env, self.shell_base)}
        # else another command has changed them meanwhile, or it was killed
        if (
            self.keep
            and folder == self.before[0]
            and self.before[1] in (b"", env)
            and os.path.exists(new[self.shell_cwd])
        ):
            try:  # all three or none
                os.stat(new[self.shell_env])
                with open(
                    os.open(new[self.shell_base], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
                ) as f:
                    json.dump(self.env, f)
                for f in new:
                    os.replace(new[f], f)
            except OSError:
                self.forgot = True
        for f in (*new.values(), f"{new[self.shell_env]}.new"):
            with contextlib.suppress(OSError):
                os.unlink(f)
        self._ended(code if code >= 0 else 128 - code)

    def _ended(self, code: int, how: str | None = None) -> None:
        if self.timer:
            self.timer.cancel()
        said: list[int] = []
        with contextlib.suppress(OSError, ValueError):
            said = [int(x) for x in self.codefile.read_text().split()]
        how, self.minor = (how, False) if how else _judge(code, said[1:], self.script)
        gone: list[str] = []
        if not said:  # not even its code: was it killed, or is the disk full?
            test = self.path.with_suffix(".try")
            try:
                test.write_text("\n")
            except OSError as e:
                gone = [
                    f"{'some of its output may be' if self.path.exists() else 'its output is'} missing: {e.strerror}"
                ]
            with contextlib.suppress(OSError):
                test.unlink()
        if not self.backgrounded:
            # else when its end has been told, see adopt()
            self.path.with_suffix(".vars").unlink(missing_ok=True)
        if self.forgot:
            gone.append("folder and variables stay as they were before it")
        if gone:
            how, self.minor = "; ".join([how or "exit 0", *gone]), False
        if not self.backgrounded:
            versions.commands.append((self.started, time.time()))
            versions.shown(self.script, self.names, self.folder, self.outfile)
        self.finish(code, how=self.cause or how)

    def _output(self) -> Output:
        """What bash() returns."""
        data = err = b""
        with contextlib.suppress(OSError):
            data = self.outfile.read_bytes()
        with contextlib.suppress(OSError):
            err = self.errfile.read_bytes()
        return Output(
            data.decode("utf-8", "replace").rstrip("\n"),
            _data=data,
            _err=err.decode("utf-8", "replace"),
            _code=self.returncode,
            _how=self.how,
            _minor=self.minor,
            _script=self.script,
            _seen=self.cause == "stopped",
        )

    def _result(self) -> Output:
        if self.broken:
            raise self.broken
        if self._got is None:  # always the same one, so that looking at it once is enough
            self._got = self._output()
            _note(self._got)
        return self._got

    def drop(self) -> None:
        """Forget the command and its files, after stopping it if it still runs."""
        if self.running:
            self.stop()
        self._forget()

    def _forget(self) -> None:
        if jobs.get(self.name) is self:
            jobs.pop(self.name)
        for x in (".sh", ".vars", ".code", ".txt", ".out", ".err"):
            with contextlib.suppress(OSError):
                os.unlink(self.path.with_suffix(x))

    def _end(self, grace: float) -> None:
        for sig, t in ((signal.SIGINT, grace / 2), (signal.SIGTERM, grace / 2), (signal.SIGKILL, 1)):
            self._signal(sig)
            if self.done.wait(t):
                break
        self._signal(signal.SIGKILL)

    def _signal(self, sig: signal.Signals) -> None:
        """To all of its session: `timeout` and `set -m` make process groups of their own."""
        groups = {self.pid}
        for pid in procs.of_session({self.pid}):
            with contextlib.suppress(OSError):
                groups.add(os.getpgid(pid))
        for g in groups:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(g, sig)

    def _what(self) -> str:
        return f" `{_first(self.script)}`"


class Adopted(Shell):
    """A shell job that outlived its session, or that has ended meanwhile: its pid may be another program's by now."""

    def __init__(self, rec: dict[str, Any], block: str | None = None) -> None:
        Job.__init__(self, rec["name"], state.dir / rec["path"], backgrounded=not block)
        self.block, self.names, self.folder = block, {}, Path(rec.get("folder", state.root))
        self.rec, self.pid, self.codefile = rec, rec["pid"], state.dir / rec["code"]
        self.script, self.started = rec["script"], rec.get("since", self.started)
        out = self.path.with_suffix(".out")
        self.outfile, self.errfile = out if out.exists() else self.path, self.path.with_suffix(".err")
        over = self._over()
        self.away = over and rec.get("lane") != _lane()
        if not over:
            self._limit(rec)
        threading.Thread(target=self._watch, daemon=True).start()

    def _over(self) -> bool:
        return not _ours(self.rec)

    def _reap(self) -> None:
        if self.outfile != self.path:
            self._merge()
        while not self._over():
            time.sleep(0.2)
        with contextlib.suppress(OSError):
            self.ended = self.codefile.stat().st_mtime  # perhaps before this process began
        try:
            self._ended(int(self.codefile.read_text().split()[0]))
        except (OSError, ValueError, IndexError):
            # it was killed, ended with `exec` or had an EXIT trap of its own
            self._ended(-1, "an exit code that is not known")


def adopt(yours: Mapping[str, str] | tuple[()] = (), lost: Collection[str] = ()) -> list[Adopted]:
    """Take back shell jobs that are still running. Those that have ended without a word are told as well, but not the `lost`, which lane has ended.
    yours: {name: block} of the commands that the user waits for; they come back also if they have ended."""
    out, recs, log = [], {}, state.dir / "jobs.jsonl"
    for line in log.read_text(errors="replace").splitlines() if log.exists() else []:
        with contextlib.suppress(ValueError):
            rec = json.loads(line)
            recs[rec["path"]] = rec  # the last one, as the number of a job that left no files is used again
    for rec in recs.values():
        # it is there until a process of lane has told the end
        untold = (state.dir / rec["path"]).with_suffix(".vars")
        if block := dict(yours).get(rec["name"]):
            out.append(Adopted(rec, block))
        elif not untold.exists():
            continue
        elif _ours(rec):
            out.append(Adopted(rec))
        elif rec.get("lane") == _lane() or rec["name"] not in lost and (state.dir / rec["code"]).exists():
            Adopted(rec)
        else:
            untold.unlink(missing_ok=True)
    return out


def _lane() -> str:
    """The run of lane that this process belongs to."""
    return state.run.partition(".")[0]


def _ours(rec: dict[str, Any]) -> bool:
    """Does the command still run, or is this another program by now?"""
    pid = rec["pid"]
    try:
        return (
            procs.born(pid) is not None
            and os.getsid(pid) == pid
            and procs.ours(pid, pid, f"LANE_JOB={state.dir}", rec.get("born"))
        )
    except OSError:
        return False


class Code(Job):
    """Python code on a thread of its own: a cell or a function."""

    def _begin(self) -> None:
        from . import cells

        self.guard, self.parts = Guard(), []  # parts: the guards of its tasks that run in pools
        self.thread = threading.Thread(
            target=cells.capture, args=(self, self._run), daemon=True, name=self.name
        )
        try:
            self.path.write_text("")
            self.thread.start()
        except BaseException:  # nothing would ever tell that it ended
            jobs.pop(self.name)
            raise

    def part(self, fn: Callable[[], Any]) -> Any:
        """Run a task that it gave to a pool. It ends with an ordinary exception if this code is stopped: a later cell may ask for its result."""
        guard, value, e = Guard(), None, None
        self.parts.append(guard)
        try:
            if not self.guard.tries:
                value, e = guard.run(fn)
        finally:
            self.parts.remove(guard)
        if self.guard.tries:
            raise CancelledError(f"{self.name} was stopped")
        if e is not None:
            raise e
        return value

    def _end(self, grace: float) -> None:
        """Raise Stop in the code and in its tasks in pools, and end the processes that it has started; its own threads only if it
        does not end otherwise, as a library may need them later. If it sits in a long C call, it is left behind and reported."""
        if not self.running:
            return
        below, hit, fresh = set(), set(), {}

        def threads() -> list[threading.Thread]:
            return [
                t
                for t in threading.enumerate()
                if getattr(getattr(t, "lane_sink", None), "job", None) is self
            ]

        # its processes that are still there; they are found only as long as a thread of it runs
        def left() -> list[int]:
            alone = not any(j is not self and j.running and isinstance(j, Code) for j in [*jobs.values()])
            for p in {p for t in (self.thread, *threads()) for p in procs.below(t.native_id, alone)} - below:
                fresh.setdefault(p, time.monotonic())
            # one with a session of its own begins in ours
            for p in [p for p, since in fresh.items() if time.monotonic() - since > 0.05]:
                del fresh[p]
                if procs.beside(p):
                    below.add(p)
            return [p for p in below if procs.born(p)]

        left()
        for part, sig in ((6, signal.SIGINT), (6, signal.SIGINT), (6, signal.SIGTERM), (2, signal.SIGKILL)):
            for guard in (self.guard, *self.parts):
                guard.press()
            for t in threads() if self.running and self.guard.tries > 2 else ():  # it seems to wait for them
                if getattr(getattr(t, "_target", None), "__module__", "") not in (
                    "concurrent.futures.thread",
                    "multiprocessing.pool",
                ):
                    # a worker of a pool that ends like that is missed for ever
                    force.interrupt(t.ident, t.is_alive, SystemExit)  # ty: ignore[invalid-argument-type]
            end = time.monotonic() + grace / part
            # again and again: a list of commands in a C function starts the next one
            while time.monotonic() < end:
                pids = left()
                if not pids and not fresh and not self.parts and not self.running:
                    return
                for pid in pids:
                    if (pid, sig) not in hit:
                        hit.add((pid, sig))
                        with contextlib.suppress(OSError):
                            os.kill(pid, sig)
                time.sleep(0.02)
        _unlock_pool(self.thread)  # ty: ignore[invalid-argument-type]
        self.done.wait(grace / 4)
        if self.running:
            attention.put(
                f"[{self.name} is inside a long C call and did not stop yet; it will when the call returns]",
                about=self,
            )


def _unlock_pool(thread: threading.Thread) -> None:
    """multiprocessing.Pool, as it ends, waits for a lock that one of its workers holds: for ever, if that one was killed with it."""
    frame = sys._current_frames().get(thread.ident)
    while frame:
        if frame.f_code.co_name == "_help_stuff_finish":
            with contextlib.suppress(KeyError, AttributeError, ValueError):
                frame.f_locals["inqueue"]._rlock.release()
        frame = frame.f_back


class Thread(Code):
    """Python code running beside everything else."""

    kind = "function"

    def __init__(
        self,
        fn: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        name: str | None = None,
        backgrounded: bool = False,
    ) -> None:
        d, n = place("t")
        super().__init__(name or getattr(fn, "__name__", "bg").strip("<>"), d / f"t{n}.txt", backgrounded)
        self.fn, self.args, self.kwargs, self.value = fn, args, kwargs or {}, None
        self._begin()

    def _run(self) -> None:
        from . import cells

        def run() -> Any:
            value = self.fn(*self.args, **self.kwargs)  # ty: ignore[not-callable, not-iterable, invalid-argument-type]
            value = cells.run_async(value, own=True) if inspect.iscoroutine(value) else value
            if self.backgrounded and value is not None:
                self.shown = self.shown or _pretty(value)
            return value

        self.value, e = self.guard.run(run)
        self.fn = self.args = self.kwargs = None  # the job is kept, what it worked on need not be
        try:
            if e is not None and not isinstance(e, Stop):
                print(cells.explain(e), file=cells.OUT)  # it may have replaced sys.stdout
            let_go(e)
            # a failed Output that it returns is shown with its end, or is up to whoever waits for it
            if text := _inside(self.name, [x for x in self.failures if x is not self.value]):
                state.hold(text)
        finally:
            self.finish(
                *(
                    (0, None)
                    if e is None
                    else (130, RuntimeError(f"{self.name} was stopped"), self.cause or "stopped")
                    if isinstance(e, Stop)
                    else (1, e)
                )
            )

    def _result(self) -> Any:
        if self.error is not None:
            raise self.error
        if isinstance(self.value, Output):
            _note(self.value)
        return self.value


def _stdin(input: Any, folder: Path) -> tuple[IO[bytes] | None, Iterator[Any] | None]:
    """(the file that a command reads, None), or (None, items to send it line by line)."""
    if input is None or isinstance(input, os.PathLike):
        return open(os.devnull if input is None else state.path(input), "rb"), None
    if not isinstance(input, (str, bytes)):
        return None, iter(input)
    f = tempfile.TemporaryFile(dir=folder)
    f.write(_bytes(input)), f.seek(0)
    return f, None


def _source(path: Path, text: str, held: list[int]) -> Path | str:
    """Write what bash is to read, and return its path. On a full disk that is a file in memory (Linux), so that `rm` still runs; its descriptor goes to `held`."""
    try:
        path.write_bytes(_bytes(text))
        return path
    except OSError:
        if not hasattr(os, "memfd_create"):
            raise
        held.append(os.memfd_create(path.name))
        with open(held[-1], "wb", closefd=False) as f:
            f.write(_bytes(text))
        return f"/dev/fd/{held[-1]}"


def _bytes(x: bytes | str) -> bytes:
    """What input=x sends; of an Output exactly what the command had written."""
    return (
        x
        if isinstance(x, bytes)
        else x._data
        if isinstance(x, Output)
        else x.encode("utf-8", "surrogateescape")
    )


def _pretty(value: Any) -> str:
    from IPython.lib.pretty import pretty

    try:  # a copy, as nobody has looked at it yet
        return pretty(copy.copy(value) if isinstance(value, Output) else value, max_seq_length=100)
    except Exception as e:
        return f"[a {type(value).__name__} that cannot be shown: {type(e).__name__}: {e}]"


def _parts(t: Template) -> Iterator[str | Interpolation]:
    """What a t-string consists of; one inside it is part of the script."""
    for x in t:
        yield from [x] if isinstance(x, str) or type(x.value) is not type(t) else _parts(x.value)


def _words(part: Interpolation) -> list[str]:
    """The values of {part}, each as text."""
    several = (
        isinstance(part.value, Iterable)
        and not isinstance(part.value, (str, bytes, dict))
        and not part.conversion
    )
    convert = {"r": repr, "a": ascii}.get(part.conversion, lambda x: x)
    return [format(convert(x), part.format_spec) for x in (part.value if several else [part.value])]


# What matters inside each kind of quotes ("<<" is the text after <<EOF, "<<'" that after <<'EOF'). A \0 stands for a value.
INSIDE = {
    q: re.compile(pattern, re.S)
    for q, pattern in {
        "": r"""\\.|\$?'|["()\n\0]|(?<![^\s;&|()])#|(?<!<)<<-?[ \t]*(['"\\]?)([A-Za-z_][\w.-]*)(?:\1)?""",
        '"': r"""\\.|\$\(|["\0]""",
        "'": r"""['\0]""",
        "$'": r"""\\.|['\0]""",
        "#": r"""[\n\0]""",
        "<<": r"""\\.|\$\(|\0""",
        "<<'": r"""\0""",
    }.items()
}


def _template(t: Template) -> tuple[str, dict[str, str]]:
    """A t-string (Python 3.14+) as (script, variables): each value is one word or a part of one, a list is several words.
    The values go to variables, so that none of them can run as code, not even where this misjudges the quotes."""
    parts = list(_parts(t))
    script = "".join(x if isinstance(x, str) else "\0" for x in parts)
    values = (x for x in parts if not isinstance(x, str))
    out: list[str] = []
    vars: dict[str, str] = {}
    # (kind, end) of those that begin after this line, as in <<EOF
    texts: list[tuple[str, re.Pattern[str]]] = []
    pos = 0
    # the quotes and brackets that are open here, and where each of them ends at the latest
    within = [("", len(script))]
    while within:
        q, stop = within[-1]
        m = INSIDE[q].search(script, pos, stop)
        out.append(script[pos : m.start() if m else stop])
        if not m:
            within.pop()
            pos = stop
            continue
        token, pos = m[0], m.end()
        if token == "\0":
            words = _words(next(values))
            if q == "<<'":  # bash replaces nothing here
                out.append(" ".join(words))
                if (end := script[stop:].partition("\n")[0].lstrip("\t")) in [
                    x.lstrip("\t") for x in out[-1].split("\n")
                ]:
                    raise ValueError(
                        f"a value has the line {end}, which would end the text after <<'{end}'; use another word"
                    )
                continue
            names = [f"__{len(vars) + i}" for i in range(1, len(words) + 1)]
            vars.update(zip(names, words, strict=True))
            # numbers: bash 3.2 takes no quotes in $((…))
            bare = q in ('"', "<<") or not q and all(re.fullmatch(r"-?\d+", x) for x in words)
            text = (" " if q or bare else '" "').join(f"${{{n}}}" for n in names)
            out.append(text if bare else f'\'"{text}"{q}' if q else text and f'"{text}"')
            continue
        out.append(token)
        if token == "\n":
            if q == "#":
                within.pop()
            if texts:
                kind, end = texts.pop(0)
                within.append((kind, m.start() if (m := end.search(script, pos)) else stop))
        elif token[:2] == "<<":
            end = re.compile(rf"^\t*{re.escape(m[2])}$", re.M)
            if end.search(script, pos):  # else it is a shift, as in $((x << y))
                texts.append(("<<'" if m[1] else "<<", end))
        elif token in ("(", "$("):
            within.append(("", stop))
        elif token == ")":
            if len(within) > 1:
                within.pop()
        elif token == q[-1:]:
            within.pop()
        elif token[0] != "\\":
            within.append((token, stop))
    return "".join(out), vars


def _go_on() -> None:
    """Not in a thread of a cell that was stopped: it may have a long list still to do."""
    by = getattr(threading.current_thread(), "lane_sink", None)
    # later cells may use its pool again
    if by and by.job.guard.tries and (by.job.running or time.time() - by.job.ended < 2):
        raise SystemExit


def bash(
    script: str | Template,
    /,
    *args: object,
    input: Any = None,
    cwd: Path | str | None = None,
    timeout: float | str | None = None,
) -> Output:
    """See kit.py. args are "$1", "$2", … or "$@"; on Python 3.14+ also bash(t"rg -l {pattern} src"). input= is text, lines or
    a Path. It starts in the folder that Python is in, or in cwd=. timeout=5 or "5m" stops it with a TimeoutError."""
    _go_on()
    job = Shell(script, args, None, cwd, input=input, timeout=timeout, split=True)
    try:
        job.quiet = True
        while not job.done.wait(0.05):
            _go_on()
        if job.cause not in ("", "stopped") and not job.broken:
            out = job._output()
            raise TimeoutError(f"{job.cause}: {f'{out}{chr(10)}{out.stderr}'.strip()[-300:] or 'no output'}")
        out = job._result()
    except BaseException:  # also when the cell is stopped
        threading.Thread(target=job.drop, daemon=True).start()
        raise
    job.drop()
    return out


def bg(do: Callable[..., Any], /, *args: Any, name: str | None = None, **kw: Any) -> Shell | Thread:
    """See kit.py. With `bash` the script itself is the job: you see its output as it comes, and it outlives a restart.
    You are not told the end of what you waited for."""
    if not callable(do):
        raise TypeError(f"{type(do).__name__!r} object is not callable")  # now, not in the background
    if do is bash or (getattr(do, "__module__", None), getattr(do, "__name__", None)) == (state.kit, "bash"):
        if wrong := kw.keys() - {"input", "cwd", "timeout"}:
            raise TypeError(f"bash() got an unexpected keyword argument {min(wrong)!r}")
        job = Shell(*args[:1], args[1:], name, **kw, split=True, backgrounded=True)
    else:
        job = Thread(do, args, kw, name, backgrounded=True)
    if name and job.name != name:
        print(f"[{name} still runs; the new job is {job.name}]")
    return job
