"""An old copy must not overwrite what somebody else has changed since.

lane knows which text of a file this session has last read or written, with open(), Path, edit(), write() or a command that
printed it, also after a restart; when the user goes back in the conversation, what it knew there.
When a cell opens a file for writing that somebody else has changed since, that is refused before the file is emptied, with
the difference; to read the file again is all it takes. Not refused: files this session never read, changes that its own
cells and commands made, appending, what git ignores, binary and large files, files outside the project, files that were
renamed with mv or deleted. After a restart the last 2000 files are known.
Whose change was it? That of another agent if this has noted it as its own, with edit(), write() or open(). Else that of this session if a cell or
command of it ran at that time and took less than 10 s. That may be wrong, so if such a change is lost, that is told afterwards.
A script in bash writes unseen, so nothing refuses that.
"""

from __future__ import annotations

import collections
import contextlib
import difflib
import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from types import CodeType
from typing import Any

from lane.core import procs
from lane.core.box import open_own

from . import hooks, state

MOST, ROOM = 1_000_000, 100_000_000  # bytes of one file, and of all that are kept
SKIP = {".git", ".venv", "node_modules", "__pycache__"}
OTHERS = "somebody else (or a job of yours)"
CUT = "you or somebody else, in the part of the conversation that was cut,"
LOST = b"(what you had read is not known any more)"
Stamp = tuple[int, int, int]  # of a file: when it was changed, its size and its number
known: dict[str, Known] = {}  # path -> Known, the newest last
texts: dict[str, bytes] = {}  # hash -> what this process has read or written, for when the user goes back
# path -> (text before, thread and line of code that opened it, stamp before): what is being written with open()
writing: dict[str, tuple[bytes | None, tuple[threading.Thread, CodeType, int], Stamp | None]] = {}
told: list[str] = []  # what the next one who asks should know about that
commands: list[tuple[float, float]] = []  # (began, ended) of the commands that this session waited for
_here = threading.local()
_follower: threading.Thread | None = None


class FileChanged(Exception):
    """Somebody else has changed the file since you read it."""


class FileEmptied(ValueError):
    """The file was opened for writing before it was read."""


class Known:
    def __init__(self, text: bytes, stamp: Stamp | None, by: str = "") -> None:
        # as this session last read or wrote it, or its own commands have made it
        self.text, self.stamp = text, stamp
        self.seen = text  # as it last read it, or wrote it with write(): line numbers count in this
        self.by = by  # who has changed it since: "own" commands or "others"
        self.who = OTHERS  # these, as the agent reads it
        # (before, after) of the last such change, to notice if it is taken back
        self.change: tuple[bytes, bytes] | None = None


@contextlib.contextmanager
def quiet() -> Generator[None]:
    """What lane itself opens here is no business of the session."""
    was, _here.quiet = getattr(_here, "quiet", False), True
    try:
        yield
    finally:
        _here.quiet = was


# -- the files that count ---------------------------------------------------------------------------------------------


def place(file: Path | str) -> str | None:
    """Its real path, or None if it is not in the project or belongs to lane's records."""
    try:
        root, p = os.path.realpath(state.root), os.path.abspath(os.fsdecode(file))
    except FileNotFoundError:  # a name without a folder, in a folder that is gone
        return None
    if not p.startswith((f"{root}/", f"{state.root}/")):
        return None
    p = os.path.realpath(p)
    return p if p.startswith(f"{root}/") and not p.startswith(f"{root}/.lane/s/") else None


def _name(file: str) -> str:
    return os.path.relpath(file, os.path.realpath(state.root))


def _skip(file: str) -> bool:
    return not SKIP.isdisjoint(_name(file).split("/"))


def _stamp(file: str) -> Stamp | None:
    try:
        s = os.stat(file)
        return s.st_ctime_ns, s.st_size, s.st_ino
    except OSError:
        return None


def _text(file: str) -> bytes | None:
    """Its bytes, or None if it is gone, binary or large."""
    with contextlib.suppress(OSError):
        s = os.stat(file)
        if stat.S_ISREG(s.st_mode) and s.st_size <= MOST:
            with open(file, "rb") as f:
                data = f.read()
            return None if b"\0" in data else data
    return None


def _ignored(name: str) -> bool:
    """Generated files and logs, which git does not track. What lies in .lane is written by hand."""
    if name.startswith(".lane/"):
        return False
    with contextlib.suppress(OSError):
        return (
            subprocess.run(
                ["git", "check-ignore", "-q", "--", name], cwd=state.root, capture_output=True
            ).returncode
            == 0
        )
    return False


# -- what others have changed -------------------------------------------------------------------------------------------


def _own(at: float) -> bool:
    """Did a cell or command of this session run at this time? What ran for long proves nothing. Functions change files with
    open() or bash(), so lane knows of that anyway."""
    from .jobs import jobs

    spans = [
        *commands,
        *((j.started, j.ended or time.time()) for j in jobs if j.kind != "function"),
    ]
    # the clock of the file system is a little behind
    return any(a - 0.005 <= at <= b and b - a < 10 for a, b in spans)


# {known.jsonl of another agent: (how much of it was read, {(file, when it has written it)})}
_noted: dict[Path, tuple[int, set[tuple[str, int]]]] = {}
_began = time.time()


def _of_another(file: str, at: int) -> bool:
    """Has another agent here written this file at that very time? In a closed sandbox one cannot see that."""
    for log in state.dir.parent.glob("*/known.jsonl"):
        if log.parent == state.dir:
            continue
        with contextlib.suppress(OSError):
            (begin, wrote), s = _noted.get(log, (0, set())), log.stat()
            if s.st_size < begin:  # it has gone back in its conversation
                begin, wrote = 0, set()
            if s.st_size > begin and s.st_mtime > _began:
                with open(log, "rb") as f:
                    f.seek(begin)
                    data = f.read()
                data = data[: data.rfind(b"\n") + 1]
                for line in data.splitlines():
                    with contextlib.suppress(ValueError, TypeError):
                        if len(row := json.loads(line)) > 3:
                            wrote.add((row[0], row[3]))
                _noted[log] = begin + len(data), wrote
            if (file, at) in wrote:
                return True
    return False


def look(file: str) -> Known | None:
    """What is known of this file, after a look at the disk; None if nothing is."""
    k = known.get(file)
    if k is None or file in writing or (stamp := _stamp(file)) == k.stamp:
        return k
    k.stamp, now = stamp, _text(file)
    if now is None or now == k.text:
        k.by, k.change = "", None
    else:
        k.change = (k.text, now)
        if k.by == "others" or not _own(stamp[0] / 1e9) or _of_another(file, stamp[0]):
            k.by, k.who = "others", k.who if k.by == "others" else OTHERS
        else:
            k.by, k.text = "own", now
            _note(file, now)
    return k


def check(file: str) -> None:
    """Raise FileChanged if a new text for the whole file would undo what somebody else has changed."""
    k = look(file)
    if k and k.by == "others" and not _ignored(_name(file)):
        raise FileChanged(
            f"{_name(file)} was changed by {k.who} after you had read it, so nothing was written. The change:\n"
            f"{difference(k.text, _text(file) or b'')}\nRead the file again and make your change in the text it has now."
        )


# -- reading and writing --------------------------------------------------------------------------------------------------


def read(file: str) -> None:
    """This session gets to see the file as it is now."""
    k, stamp = look(file), _stamp(file)
    if k and not k.by and k.stamp == stamp:
        k.seen = k.text
        return
    text = _text(file)
    known.pop(file, None)
    if text is None:
        return
    new = known[file] = Known(text, stamp)
    new.change = k.change if k and k.by == "others" else None  # it may still write its old text
    _note(file, text)
    _fit(known, lambda k: len(k.text))


def wrote(file: str, whole: bool) -> str:
    """The file is now what this session wants it to be. `whole`: it has given all of the text, so it knows the line numbers.
    Returns what it should know about that, or ""."""
    k, now = known.get(file), _text(file)
    known.pop(file, None)
    if now is None:
        return ""
    new = known[file] = Known(now, _stamp(file))
    _note(file, now, *(new.stamp or ())[:1])
    if k:
        new.seen, new.change = now if whole else k.seen, k.change
        if k.change and (lost := _undone(*k.change, now)):
            new.change = None
            return f"[{_name(file)}: this took back a change that {OTHERS} had made:\n{lost}]"
    return ""


def _note(file: str, text: bytes, *how: int) -> None:
    """What this session knows of a file and since when, for its next process and for going back, and when it wrote it, for other agents."""
    mark = hashlib.md5(text).hexdigest()
    texts.pop(mark, None)
    texts[mark] = text
    _fit(texts, len)
    with contextlib.suppress(OSError), open_own(state.dir / "known.jsonl", "a") as f:
        f.write(json.dumps([file, mark, time.time(), *how]) + "\n")


def _fit(kept: dict[str, Any], size: Callable[[Any], int]) -> None:
    """The oldest go if all of them take too much room."""
    much = sum(map(size, list(kept.values()))) if len(kept) % 100 == 0 else 0
    while much > ROOM:
        much -= size(kept.pop(next(iter(kept))))


def restore(source: Path, before: float | None = None) -> None:
    """The conversation goes on in a new process, or from an earlier place: there it knows nothing that it has read or written since `before`.
    A file that has another text by now is one that somebody else has changed, or if it had this text then, the part that is cut."""
    marks, later = {}, set()
    with contextlib.suppress(OSError), open(source, errors="replace") as f:
        for line in f:
            with contextlib.suppress(ValueError, TypeError):  # a line that was cut off
                file, mark, at = json.loads(line)[:3]  # and how
                if not before or at < before:
                    marks.pop(file, None)
                    marks[file] = mark, at
                else:
                    later.add((file, mark))
    if before:
        known.clear()
        with contextlib.suppress(OSError), open_own(state.dir / "known.jsonl", "w") as f:
            f.writelines(json.dumps([file, *x]) + "\n" for file, x in marks.items())
    with quiet():
        for file, (mark, _) in list(marks.items())[-2000:]:
            if (text := _text(file)) is not None:
                now = hashlib.md5(text).hexdigest()
                k = known[file] = (
                    Known(text, _stamp(file))
                    if now == mark
                    else Known(texts.get(mark, LOST), _stamp(file), "others")
                )
                k.who = CUT if (file, now) in later else OTHERS


# -- open() in a cell -----------------------------------------------------------------------------------------------------


def opened(event: str, args: tuple[Any, ...]) -> None:
    """Python opens or replaces a file (called by the audit hook in core/session.py). A fault in here must not stop that."""
    try:
        _opened(event, args)
    except (FileChanged, FileEmptied, hooks.Block):
        raise
    except Exception as e:
        state.hold(
            f"[lane could not look whether {args[0]!r} was changed by somebody else: {type(e).__name__}: {e}]"
        )


def _opened(event: str, args: tuple[Any, ...]) -> None:
    if (
        getattr(_here, "quiet", False)
        or (name := threading.current_thread().name).startswith("lane-")
        and name != "lane-handler"
    ):
        return  # lane's own work, not that of a function of the loop
    file, flags = (args[0], args[2]) if event == "open" else (args[1], os.O_WRONLY | os.O_TRUNC)
    if isinstance(file, int) or not (file := place(file)):
        return
    at = sys._getframe(3)
    # with Path it is the same line for all, so the thread counts, too
    by = (threading.current_thread(), at.f_code, at.f_lineno)
    with quiet():
        if flags & os.O_ACCMODE:
            before_write(file, bool(flags & os.O_TRUNC), by)
            if not flags & (os.O_TRUNC | os.O_APPEND):  # "r+"
                read(file)
        elif _skip(file) or at.f_code.co_filename.endswith(("/tokenize.py", "_bootstrap_external>")):
            pass  # an import or a traceback, which shows the file to nobody
        elif (
            (w := writing.get(file))
            and w[0]
            and w[1] == by
            and not os.stat(file).st_size
            and file in procs.open_files()
        ):
            with open(file, "wb") as f:
                f.write(w[0])
            raise FileEmptied(
                f"open({_name(file)!r}, 'w') in this line had emptied the file before it was read; now it has its text again. "
                f"Read it first: text = open({_name(file)!r}).read()"
            )
        else:
            read(file)


def before_write(file: str, whole: bool, by: tuple[threading.Thread, CodeType, int] | None = None) -> None:
    """A cell is about to write. `whole`: what is in the file now will be gone. `by`: the thread and the line with open()."""
    global _follower
    hooks.run("write", file)
    if _skip(file):
        return
    check(file) if whole else look(file)
    if by:
        writing[file] = (writing[file][0] if file in writing else _text(file), by, _stamp(file))
        if not (_follower and _follower.is_alive()):
            _follower = threading.Thread(target=_follow, daemon=True, name="lane-files")
            _follower.start()


def _follow() -> None:
    """Note what open() has written soon after the file is closed: a change that comes later is not its work."""
    while writing:
        time.sleep(0.1)
        _closed()


def _closed(ended: bool = False, failed: bool = False) -> None:
    """Note what was written to the files that are closed by now. Until the cell has ended, one that is empty or as before may be
    about to be written."""
    with quiet():
        rows = [(file, was, _stamp(file)) for file, was in list(writing.items())]
        # after the stamps: what had changed by then and is not open now is complete
        still = procs.open_files()
        for file, was, stamp in rows:
            if file in still or not ended and (stamp in (None, was[2]) or not stamp[1]):
                continue
            # not what a job of yours has emptied
            if failed and was[0] and was[1][0] is threading.current_thread() and _text(file) == b"":
                with open(file, "wb") as f:
                    f.write(was[0])
                told.append(f"[{_name(file)} has its text again: the cell had emptied it and then failed]")
            k = known.get(file)
            if k and k.by == "others":  # something was added at its end, the rest is still unread
                k.stamp = _stamp(file)
            elif lost := wrote(file, whole=False):
                told.append(lost)
            if writing.get(file) is was:  # else it was opened again meanwhile
                del writing[file]


def settle(failed: bool = False) -> None:
    """A cell or command begins or has ended: note what was written, say what is to know about that, and look at all files, as
    only the last change of each can be seen later."""
    from .cells import sink

    if writing:
        _closed(True, failed)
    with contextlib.suppress(IndexError):  # another cell has said it
        while told:
            (print if sink() else state.hold)(told.pop(0))
    with quiet():
        for file in list(known)[-2000:]:
            look(file)


# -- differences ----------------------------------------------------------------------------------------------------------


def _undone(before: bytes, after: bytes, now: bytes) -> str:
    """The lines of a change that are gone again, as a difference; "" if it is still there."""
    a, b, c = (collections.Counter(x.splitlines()) for x in (before, after, now))
    if a == b:  # it has only moved lines
        return difference(after, now) if now == before else ""
    gone = [x for x in b - a if c[x] < b[x]]
    back = [x for x in a - b if c[x] > b[x]]
    if (gone or not b - a) and (back or not a - b):
        return _short(
            [f"{sign}{x.decode(errors='replace')}" for sign, xs in (("-", gone), ("+", back)) for x in xs]
        )
    return ""


def difference(a: bytes, b: bytes) -> str:
    if a == LOST:
        return LOST.decode()
    a, b = (x.decode(errors="replace").splitlines() for x in (a, b))  # ty: ignore[invalid-assignment]
    return _short([*difflib.unified_diff(a, b, n=0, lineterm="")][2:])  # ty: ignore[invalid-argument-type]


def _short(rows: list[str], most: int = 20) -> str:
    rows = [x[:200] for x in rows]
    return "\n".join(rows[:most] + ([f"… {len(rows) - most} more lines"] if len(rows) > most else []))


# -- what bash prints ---------------------------------------------------------------------------------------------------------


def shown(script: str, names: dict[str, list[str]], folder: Path, output: Path) -> None:
    """A script has ended. It has read the files that it names and has printed a line of; one that others have changed only if it
    has printed all new lines. A line in the script itself counts, too: it may have written it. `names`: what "$1" stands for."""
    lines = lambda text: {x.strip() for x in text.splitlines()} - {b""}
    with quiet(), contextlib.suppress(OSError, ValueError):
        with open(output, "rb") as f:
            text = os.fsencode(script) + b"\n" + f.read(MOST)
        # after "a.py:12:", or "+" of a diff
        came = lines(text) | lines(re.sub(rb"(?m)^(?:[^\s:]+:)?(?:[ \t]*\d+[:\t-])?\+?", b"", text))
        words = {
            *re.split(r"""[\s'"`;|&<>(){}=,]+""", script)[:5000],
            *(x for value in names.values() for x in value[:200]),
        } - {""}
        folders = [folder, *(os.path.join(folder, d) for d in re.findall(r"\bcd +([\w./-]+)", script))]
        paths = [
            p
            for d in folders
            for x in words
            for p in (glob.glob(os.path.join(d, x))[:200] if re.search(r"[*?[]", x) else [os.path.join(d, x)])
        ]
        files: set[str] = {place(p) for p in paths if os.path.isfile(p)} - {None}  # ty: ignore[invalid-assignment]
        files |= {
            f for f, k in list(known.items()) if k.by == "others" and os.fsencode(os.path.basename(f)) in text
        }
        for file in files:
            if not _skip(file):
                k, now = look(file), lines(_text(file) or b"")
                if (now - lines(k.text) or now) <= came if k and k.by == "others" else now & came:
                    read(file)
