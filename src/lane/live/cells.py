"""Python cells in the one IPython namespace: output capture, short errors, moving slow cells to the background."""

from __future__ import annotations

import ast
import builtins
import codecs
import contextlib
import contextvars
import importlib
import io
import itertools
import json
import os
import re
import sys
import textwrap
import threading
import time
import tokenize
import traceback
import warnings
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lane.core.box import open_own
from lane.core.code import defines, reads
from lane.core.loop import Entry, Stop, let_go

from . import hints, libs, state, versions
from .jobs import Code, _first, bash, place, unseen

if TYPE_CHECKING:
    from IPython.core.interactiveshell import ExecutionResult, InteractiveShell

    class Sink(io.TextIOWrapper):
        """The file of a cell or job, which knows it, see capture()."""

        job: Code


_sink: contextvars.ContextVar[Sink | None] = contextvars.ContextVar("lane_sink", default=None)
_sinks: dict[int, Sink] = {}  # thread id -> file
_latest: list[Sink] = []
_ids = itertools.count(1)
warnings.filterwarnings("ignore", "To exit: use")  # IPython's advice after sys.exit()


class Out(io.TextIOBase):
    """sys.stdout and sys.stderr: what a cell or job prints goes to that cell's or job's file."""

    encoding, errors = "utf-8", "replace"
    buffer = property(lambda self: _file().buffer.raw)  # ty: ignore[missing-attribute]

    def __init__(self, stream: str) -> None:
        self.stream, self.name = stream, f"<{stream}>"

    def reconfigure(self, **options: Any) -> None:
        pass

    def write(self, s: str) -> int:
        if to := into(self.stream):
            return to[-1].write(s) if to[-1] else len(s)  # redirect_stdout(None)
        f = sink()
        if not f and (job := _before()):
            _late_print(job, s)
            return len(s)
        f = f or _file()
        try:
            f.write(s)
            f.flush()
        except OSError as e:
            if job := getattr(f, "job", None):
                job.lost = f"[output is missing: {e.strerror}]"
        except ValueError:  # its cell has ended just now
            return self.write(s)
        return len(s)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return 1 if self.stream == "stdout" else 2

    def writable(self) -> bool:
        return True


# always these: print() in older Pythons crashes if sys.stdout is freed while it writes
OUT, ERR = Out("stdout"), Out("stderr")


def sink() -> Sink | None:
    """The file of the cell or function that runs in this thread or has started it, None if that has ended."""
    f = (
        _sinks.get(threading.get_ident())
        or _sink.get()
        or getattr(threading.current_thread(), "lane_sink", None)
    )
    return f if f and not f.closed else None


def into(stream: str) -> list[Any] | None:
    """What takes the "stdout", "stderr" or "display" of the cell or function that this thread belongs to, the last one first; None outside of them.
    See Session.own_output()."""
    f = sink()
    return f.job.into[stream] if f else None


def _before() -> Code | None:
    """The cell or function that has started this thread and has ended since."""
    f = _sink.get() or getattr(threading.current_thread(), "lane_sink", None)
    return f.job if f and f.closed else None


_late: set[Code] = set()  # those of which a thread has printed since they ended


def _late_print(job: Code, s: str) -> None:
    with (
        contextlib.suppress(OSError),
        versions.quiet(),
        open(job.path, "a", encoding="utf-8", errors="replace") as f,
    ):
        f.write(s)
    if job.theirs and job not in _late:
        from .display import notice

        notice(f"{job.name} has ended, but a thread of it still prints: {state.rel(job.path)}")
    _late.add(job)


def late() -> None:
    """You read with your next step what threads of yours have printed after their cell had ended."""
    from . import attention, turn

    for job in [j for j in list(_late) if not j.theirs]:
        _late.remove(job)
        text = turn.view(job.fresh(), job, 2000).strip()
        attention.put(
            f"[{job.kind} {job.name} has ended, but a thread of it has printed:]\n{text}", about=job
        )


def quiet() -> bool:
    """Does the cell of this thread end with `;`, so that its value is not shown?"""
    job = owner()
    if not isinstance(job, Cell):
        return False
    skip = tokenize.ENDMARKER, tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT
    code = io.StringIO(state.shell.transform_cell(job.source))
    return [t.string for t in tokenize.generate_tokens(code.readline) if t.type not in skip][-1:] == [";"]


def _file() -> io.TextIOWrapper:
    return sink() or _newest() or _stray()


def _newest() -> Sink | None:
    files = _latest[::-1]
    return next((f for f in files if f.job.kind == "cell"), files[0] if files else None)


def _stray() -> io.TextIOWrapper:
    global _stray_file
    if _stray_file is None:
        _stray_file = open(state.make(state.dir / "out") / "stray.txt", "a")
    return _stray_file


_stray_file: io.TextIOWrapper | None = None


def owner(guess: bool = False) -> Entry | Code | None:
    """The cell or function that this thread runs or was started by, or the rule (a dict) whose handler it runs. If that has
    ended there is none; `guess` gives the newest cell for it."""
    f = sink() or (_newest() if guess else None)
    return getattr(state.loop.local, "rule", None) or getattr(f, "job", None)


def capture(job: Code, fn: Callable[[], object]) -> None:
    """Run fn() with this thread's output going to the job's file."""
    from . import turn

    me = threading.get_ident()
    turn.yours.set(job.theirs or False)
    try:
        f: Sink = open(job.path, "a", encoding="utf-8", errors="replace")  # ty: ignore[invalid-assignment]
    except OSError as e:  # too many open files, for example; who waits for the job must hear of it
        return job.finish(1, e)
    with f:
        f.job = job
        job.into = {"stdout": [], "stderr": [], "display": []}
        _sinks[me] = f
        _sink.set(f)
        _latest.append(f)
        try:
            fn()
        finally:
            _sinks.pop(me, None)
            _latest.remove(f)
            with contextlib.suppress(OSError):  # a full disk; job.lost says so
                f.close()


def pump(fd: int) -> None:
    """Output written straight to file descriptor 1 (subprocess.run, C code) goes to the newest cell."""
    chars = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        try:
            data = os.read(fd, 65536)
        except OSError:
            return
        if not data:
            return
        with contextlib.suppress(ValueError, OSError):  # if this thread ended, every writer would block
            f = _newest() or _stray()
            f.write(chars.decode(data))
            f.flush()


_shared = threading.Lock()  # who has it uses the loop of all cells


def run_async(coro: Coroutine[Any, Any, Any], own: bool = False) -> Any:
    """Top-level await, on one loop for all cells. A loop of its `own` for a function beside them, and while another cell uses that one."""
    import asyncio

    from IPython.core.async_helpers import get_asyncio_loop

    loop = get_asyncio_loop()
    own = own or not _shared.acquire(blocking=False)
    if own:
        loop = asyncio.new_event_loop()
    before = asyncio.all_tasks(loop)
    task = loop.create_task(coro)

    def tick() -> None:  # a Stop can only hit a loop that does something
        nonlocal beat
        beat = loop.call_later(0.2, tick)

    beat = loop.call_soon(tick)
    try:
        value = loop.run_until_complete(task)
        if left := len(asyncio.all_tasks(loop) - before):
            print(f"[asyncio tasks that have not ended: {left}. They go on only while a cell awaits]")
        return value
    except BaseException:
        if not task.done():  # stopped: it must not go on in the next cell that awaits
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                loop.run_until_complete(task)
        raise
    finally:
        beat.cancel()
        if own:
            loop.close()
        else:
            _shared.release()


def explain(e: BaseException) -> str:
    """A short traceback: only frames of your own code and the project, then the error."""
    if isinstance(e, SyntaxError):
        text = "".join(traceback.format_exception_only(type(e), e)).rstrip()
        if sys.version_info < (3, 14) and _tstring(e):
            text += f"\nt-strings need Python 3.14, this is {sys.version_info[0]}.{sys.version_info[1]}. Pass values as arguments: bash('rg \"$1\"', pat)"
        return text
    rows: list[str] = []
    frames = traceback.extract_tb(e.__traceback__)
    lanes = [
        any(s in f.filename for s in ("/IPython/", "/lane/core/", "/lane/live/", "<frozen importlib"))
        for f in frames
    ]
    for i, f in enumerate(frames):
        # kit.py only handed it on
        if lanes[i] or f.filename == str(state.dir / "kit.py") and True in lanes[i + 1 :]:
            continue
        short = (
            "cell"
            if f.filename.startswith("<ipython")
            else f.filename
            if f.filename.startswith("<")
            else min(state.rel(f.filename), f.filename, key=len)
        )
        rows.append(f"  {short}:{f.lineno} in {f.name}: {f.line or ''}".rstrip(": "))
    if len(rows) > 6:
        rows = [*rows[:2], f"  … {len(rows) - 5} more", *rows[-3:]]
    head = "".join(traceback.format_exception_only(type(e), e)).strip()
    cause = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
    tail = (
        "\ncaused by " + "".join(traceback.format_exception_only(type(cause), cause)).strip()
        if cause is not None
        else ""
    )
    group = isinstance(e, getattr(builtins, "BaseExceptionGroup", ()))  # not in Python 3.10
    inside = [textwrap.indent(explain(x), "  ") for x in e.exceptions] if group else []
    more: str | None = None
    with contextlib.suppress(Exception):  # the text of an error may be an error itself
        more = hints.hint(e)
    return "\n".join([*rows, head, *inside]) + tail + (f"\n[{more}]" if more else "")


def failed(e: BaseException | None) -> None:
    """IPython reports errors here, also those in a __repr__ or a %run. These do not end the cell, but it has not worked either."""
    if e is not None and isinstance(job := owner(), Cell):
        job.errors.append(e)


def _tstring(e: SyntaxError) -> bool:
    return bool(re.search(r"""\b[rR]?[tT][rR]?["']""", e.text or ""))


_open: dict[str, Cell] = {}  # name -> a cell that runs now


def _follow(name: str) -> None:
    if cell := _open.get(name):
        cell.follow()


class Between(ast.NodeTransformer):
    """Puts __follow__() after each statement that may have written a file."""

    def visit(self, tree: ast.Module) -> ast.Module:  # ty: ignore[incompatible-method-override]
        out: list[ast.stmt] = []
        for i, node in enumerate(tree.body):
            out.append(node)
            calls = not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)
            ) and any(isinstance(n, ast.Call) for n in ast.walk(node))
            if calls and i < len(tree.body) - 1:
                out.append(
                    ast.fix_missing_locations(
                        ast.copy_location(
                            ast.Expr(
                                ast.Call(
                                    ast.Name("__follow__", ast.Load()),
                                    [ast.Constant(state.live.current[1])],  # ty: ignore[invalid-argument-type]
                                    [],
                                )
                            ),
                            node,
                        )
                    )
                )
        tree.body = out
        return tree


class Cell(Code):
    kind = "cell"

    def __init__(self, code: str, name: str | None = None) -> None:
        d, n = place("c", ids=_ids)
        versions.settle()
        super().__init__(name or f"c{n}", d / f"c{n}.txt")
        self.source = code
        self.errors: list[BaseException] = []
        self._begin()

    def _exec(self) -> ExecutionResult:
        for name, f in libs.shown.items():  # after `%reset` or `del bash`
            state.shell.user_ns.setdefault(name, f)
        before = dict(state.shell.user_ns)
        state.live.current = ("__main__", self.name)
        importlib.invalidate_caches()  # files written a moment ago must be importable
        self.unloaded, builtins.__follow__, state.shell.ast_transformers[:] = {}, _follow, [Between()]  # ty: ignore[missing-attribute]
        _open[self.name] = self
        try:
            res = state.shell.run_cell(self.source, store_history=True)
        finally:
            _open.pop(self.name, None)
        # without magics
        state.live.cell(before, "" if res.error_before_exec else state.shell.transform_cell(self.source))
        return res

    def follow(self) -> None:
        """Between two statements: load what the one before has written, by whatever means."""
        if not state.live.lock.acquire(blocking=False):  # another thread loads something, perhaps for long
            return
        state.live.lock.release()
        done, failed = libs.sync()
        self.unloaded |= failed  # perhaps the next statement writes the other half
        for m in done:
            self.unloaded.pop(m, None)
        importlib.invalidate_caches()  # also a first file in a new folder
        if done:
            print(libs.told(done, {}))

    def _run(self) -> None:
        # an earlier cell may have set something else, as `sys.stdout = sys.__stdout__` does
        sys.stdout, sys.stderr = OUT, ERR
        res, error = self.guard.run(self._exec)
        sys.stdout, sys.stderr = OUT, ERR  # so that you see its errors
        if error is None:
            error = res.error_in_exec if res.error_before_exec is None else res.error_before_exec
        code = 0 if error is None else 130 if isinstance(error, (Stop, KeyboardInterrupt)) else 1
        odd = bool(self.errors)
        try:
            for e in self.errors if code != 130 else ():
                if e is not error:
                    print(explain(e))
            if code:
                print(f"[{self.cause or 'stopped'}]" if code == 130 else explain(error))
            if still := {m: e for m, e in getattr(self, "unloaded", {}).items() if m in state.live.errors}:
                print(libs.told({}, still))
            for x in unseen(self.failures):
                print(f"[{x}]")
            versions.settle(failed=bool(code))
            time.sleep(0.01)  # let output from child processes arrive
            remember(self.source, error)
        finally:
            for e in (error, *self.errors):
                let_go(e)
            self.errors.clear()
            self.finish(code or int(odd), how=self.cause or "stopped" if code == 130 else None)

    def _what(self) -> str:
        lines = self.source.strip().splitlines()
        # what it does, not what it needs
        begin = next(
            (i for i, x in enumerate(lines) if x.strip() and not re.match(r"(from\s+\S+\s+)?import\s", x)), 0
        )
        return f" `{_first(chr(10).join(lines[begin:]))}`"

    def _at(self) -> str:
        lines, at, f = len(self.source.rstrip().splitlines()), 0, sys._current_frames().get(self.thread.ident)
        while f:  # the outermost one is the cell itself, the others are functions of cells
            at, f = f.f_lineno if f.f_code.co_filename.startswith("<ipython") else at, f.f_back
        return f", at line {at} of {lines}" if at and lines > 1 else ""


def bang(shell: InteractiveShell) -> None:
    """!cmd and x = !cmd run our bash(). IPython fills in $x and {x}."""

    def system(cmd: str) -> None:
        print(bash(shell.var_expand(cmd, depth=1)).shown())

    def getoutput(cmd: str, split: bool = True, depth: int = 0) -> list[str]:
        return bash(shell.var_expand(cmd, depth=depth + 1)).lines

    shell.system, shell.getoutput = system, getoutput


def remember(source: dict[str, str] | str, error: BaseException | None = None) -> None:
    """Keep cells, so definitions can be rebuilt after a restart or in a fork; of one that failed the statements before that."""
    with contextlib.suppress(OSError, SyntaxError):
        if error is not None:
            source = state.shell.transform_cell(source)
            failed = next(
                (
                    f.lineno
                    for f in traceback.extract_tb(error.__traceback__)
                    if f.filename.startswith("<ipython")
                ),
                0,
            )
            done = [n.end_lineno for n in ast.parse(source).body if n.end_lineno < failed]
            source = "\n".join(source.split("\n")[: max(done, default=0)])
        with open_own(state.dir / "cells.jsonl", "a") as f:
            f.write(json.dumps(source) + "\n")


def moved(name: str, module: str) -> None:
    """A function of a cell now stands in a file, from where it also comes after a restart."""
    remember(f"from {module} import {name}")


def dropped(name: str) -> None:
    """A hook or rule of a cell was taken back: after a restart its function is there without the decorator that made it one."""
    if name.isidentifier():
        remember(f"# dropped {name}")


state.live.moved, state.live.dropped = moved, dropped
NEW = "# a new process"  # in cells.jsonl: nothing before this line has been run in the process that goes on
DROPPED = re.compile(r"# dropped (\w+)")  # there, too: see dropped()


def definitions(path: Path, every: bool = False) -> list[str]:
    """The imports, functions, named lambdas and classes of the cells of this process, or of every one: latest version of each, as source."""
    keep: dict[str | tuple[str, ...], str] = {}
    with contextlib.suppress(OSError):
        for line in open(path):
            try:
                src = json.loads(line)
                src = src["again"] if isinstance(src, dict) else src
                if src == NEW and not every:
                    keep.clear()
                src = state.shell.transform_cell(src)  # without magics
                tree = ast.parse(src)
            except (ValueError, SyntaxError):
                continue
            gone = DROPPED.fullmatch(src.strip())
            for key in [k for k in keep if gone and isinstance(k, tuple) and k[0] == gone[1]]:
                keep[key] = keep[key][re.search(r"^(async def|def|class) ", keep[key], re.M).start() :]
            for n in tree.body:
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    names = {a.asname or a.name for a in n.names}
                    # also a function that moved to a file
                    for key in [
                        k for k in keep if k == ast.dump(n) or isinstance(k, tuple) and k[0] in names
                    ]:
                        del keep[key]
                    keep[ast.dump(n)] = ast.unparse(n)
                elif (
                    isinstance(n, ast.Assign)
                    and isinstance(n.value, ast.Lambda)
                    and isinstance(n.targets[0], ast.Name)
                ):
                    keep.pop(key := ast.dump(n.targets[0]), None)
                    keep[key] = ast.unparse(n)
                elif isinstance(n, (ast.Assign, ast.Delete)):
                    # the name means something else now, or nothing; but `f = cache(f)` needs f
                    for x in defines(n) - reads(n):
                        # one with a decorator may still be at work as a hook
                        keep.pop((x,), None), keep.pop(ast.dump(ast.Name(x, ast.Store())), None)
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first = min([n.lineno, *[d.lineno for d in n.decorator_list]])
                    # `@on("a") def _` and `@on("b") def _` are two
                    key = (n.name, *map(ast.dump, n.decorator_list))
                    keep.pop(key, None)
                    keep[key] = "\n".join(src.split("\n")[first - 1 : n.end_lineno])
    return list(keep.values())


def rebuild(path: Path) -> list[str]:
    """Run those definitions one by one; returns the ones that failed."""
    failed: list[str] = []
    for src in definitions(path):
        try:
            before = dict(state.shell.user_ns)
            exec(compile(src, "<earlier cell>", "exec"), state.shell.user_ns)
            state.live.cell(before, src)
        except Exception as e:
            failed.append(f"{src.splitlines()[0]}: {type(e).__name__}: {e}")
    return failed


class Past(str):
    """The text of an earlier cell, which can run again."""

    __slots__ = ()

    def __repr__(self) -> str:
        return str(self)

    def _repr_markdown_(self) -> str:
        return f"```python\n{self}\n```"

    def run(self) -> None:
        """Run it as the cell it was, also from within a function or another thread. Raises what it raises.
        One of %%bash starts in the folder that Python is in."""
        from .turn import SHELL

        if script := SHELL.match(self):
            return print(bash(self[script.end() :]).shown())
        shell, before = state.shell, dict(state.shell.user_ns)
        res = shell.run_cell(str(self), store_history=False)
        if error := res.error_before_exec or res.error_in_exec:
            if isinstance(job := owner(), Cell):  # it is raised here, so it need not be told as well
                job.errors[:] = [e for e in job.errors if e is not error]
            raise error
        state.live.cell(before, shell.transform_cell(str(self)))
        remember({"again": str(self)})


def past(path: Path) -> list[Past]:
    """The cells of this conversation in order, whichever process ran them, each once. Without those that use me.cells: they would run themselves."""
    out: list[Past] = []
    with contextlib.suppress(OSError):
        for line in open(path):
            with contextlib.suppress(ValueError):
                if (
                    isinstance(src := json.loads(line), str)
                    and src.strip()
                    and src != NEW
                    and not DROPPED.fullmatch(src)
                    and "me.cells" not in src
                ):
                    out.append(Past(src))
    return out


def anew(why: str) -> str:
    """What you are told when your conversation goes on in a new process."""
    kinds = ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assign  # the last is a named lambda
    path, files = state.dir / "cells.jsonl", libs.index([state.dir / "lib"])
    made = [
        n for source in definitions(path, every=True) if isinstance(n := ast.parse(source).body[0], kinds)
    ]
    some = next((n.name for n in reversed(made) if not isinstance(n, ast.Assign)), "load")
    again = "Your plugins are loaded again. " * any((state.dir / "plugins").glob("*.py"))
    rows = [
        f"[your Python process is a new one: {why}. Nothing above has been run in it: variables, imports, functions, and the hooks, timers and rules of your cells are gone. {again}Files are as they are now.",
        "Make again what you need, and only that. Read results from files where you can, rather than compute them twice.",
    ]
    if past(path):
        rows += [
            "me.cells has the text of your earlier cells, in order. Look at those that mention a name:",
            f'  cells = [c for c in me.cells if "{some}" in c]; print(*cells, sep="\\n\\n")',
            "Once you have read one, cells[0].run() runs it again as a whole, also what it writes, starts and prints. If it does more than you want now, define only the part you need.",
        ]
    if made:
        rows += [
            "Functions and classes in them:",
            *(f"  {libs.line(n)}" for n in made[-40:]),
            *([f"  and {len(made) - 40} older ones"] if len(made) > 40 else []),
        ]
    if files:
        rows += ["In your files, to import:", *(f"  {x}" for x in files.split("\n"))]
    remember(NEW)
    return "\n".join(rows) + "]"
