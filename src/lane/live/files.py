"""What edit() and write() in kit.py are made of: find a file or lines of it, change it, save it, say what is new."""

from __future__ import annotations

import bisect
import contextlib
import difflib
import fcntl
import functools
import inspect
import itertools
import os
import re
import time
import warnings
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import state, versions

if TYPE_CHECKING:
    from IPython.lib.pretty import RepresentationPrinter

BOM = b"\xef\xbb\xbf"
# about the text of a file that is only looked at
warnings.filterwarnings("ignore", category=SyntaxWarning, module="<unknown>")
Change = tuple[str | re.Pattern[str], str]  # (old, new) of edit()
Hunk = tuple[int, int, int, int]  # (first old line, end, first new line, end), counted from 0
OLD, NEW = ("oldText", "old_string", "old_str", "old"), ("newText", "new_string", "new_str", "new")


class Report(str):
    """A text that a cell shows as it is, without quotes."""

    def _repr_pretty_(self, p: RepresentationPrinter, cycle: bool) -> None:
        p.text(str(self))


# as models know them
NAMES = {
    "path": "file_path",
    "old": "oldText old_string edits",
    "new": "newText new_string",
    "text": "content",
}


def also(fn: Callable[..., Any] | None = None, **names: str) -> Callable[..., Any]:
    """A function that takes its arguments under the names that other harnesses use, too: @also, or @also(old="old_string")."""
    if fn:
        return also(**{k: v for k, v in NAMES.items() if k in inspect.signature(fn).parameters})(fn)  # ty: ignore[invalid-argument-type]
    real = {other: name for name, others in names.items() for other in others.split()}

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        return functools.wraps(fn)(lambda *a, **k: fn(*a, **{real.get(x, x): v for x, v in k.items()}))

    return wrap


class Place:
    """A file, "src/a.py", or lines of it, "src/a.py:10-40"."""

    def __init__(self, path: Path | str, new: bool = False) -> None:
        path = os.path.expanduser(str(path))
        self.file = state.path(path)
        self.part: tuple[int, int] | None = None  # the first line and the last
        if not self.file.exists() and (m := re.search(r":(\d+)(?:-(\d+))?$", path)):
            file = state.path(path[: m.start()])
            if file.is_file() or file.suffix or not new:
                self.file, self.part = file, (int(m[1]), int(m[2] or m[1]))
        self.name = min(state.rel(self.file), str(self.file), key=len)
        if self.file.is_dir():
            raise IsADirectoryError(f"{self.name} is a folder")
        if self.file.is_fifo():
            raise OSError(f"{self.name} is a pipe, which may never end")
        self.exists = self.file.exists()
        if (
            new
            and not self.exists
            and (file := re.split("[:#]", path)[0]) != path
            and state.path(file).is_file()
        ):
            raise LookupError(f"{path} is no place; lines are given as in a.py:10-40")
        if not self.exists and (self.part or not new):
            near = (
                difflib.get_close_matches(self.file.name, os.listdir(self.file.parent), 3)
                if self.file.parent.is_dir()
                else []
            )
            raise FileNotFoundError(
                f"there is no {self.name}" + (f"; beside it: {', '.join(near)}" if near else "")
            )
        with versions.quiet():
            self.data = self.file.read_bytes() if self.exists else b""
        self.text, self.end = self._decode(self.data)
        self.start, self.stop = self._span(self.text)
        self.todo: list[tuple[int, int, str]] = []  # (start, stop, new text)
        self.anew = False  # whether that is all of the place
        self.pairs: list[Change] = []  # what replace() was asked for

    def _decode(self, data: bytes) -> tuple[str, str]:
        """(the text with \\n, the line end that the file has)"""
        try:
            text = data.removeprefix(BOM).decode()
        except UnicodeDecodeError:
            raise ValueError(
                f"{self.name} is not UTF-8 text; change it as bytes, with open(…, 'rb')"
            ) from None
        return (
            (text.replace("\r\n", "\n"), "\r\n")
            if 0 < text.count("\n") == text.count("\r\n")
            else (text, "\n")
        )

    def _span(self, text: str) -> tuple[int, int]:
        """Where the place begins and ends."""
        if self.part is None:
            return 0, len(text)
        a, z = self.part
        n = text.count("\n") + 1 - (text.endswith("\n") or not text)
        if not 1 <= a <= min(z, n):
            raise LookupError(f"{self.name} has {n} lines, so there is no {a}-{z}")
        # a log may have millions
        at = [0, *(m.end() for m in itertools.islice(re.finditer("\n", text), z)), len(text)]
        return at[a - 1], at[min(z, n)]

    # -- changes ---------------------------------------------------------------------------------------------------------
    def replace(self, pairs: Any) -> None:
        """Note changes [(old, new)]. Each `old` is looked for in the text as it is now: a text that is there once, or a compiled
        pattern, of which every match changes. If one is wrong, all are refused."""
        pairs, wrong = [_pair(x) for x in ([pairs] if isinstance(pairs, dict) else pairs)], []
        self.pairs += pairs
        clean = lambda x: x if "\r" in self.text else x.replace("\r\n", "\n")
        for n, (old, new) in enumerate(pairs, 1):
            which = f"change {n}: " if len(pairs) > 1 else ""
            if isinstance(old, re.Pattern):
                found = [
                    (m.start(), m.end(), clean(m.expand(new)))
                    for m in old.finditer(self.text[self.start : self.stop])
                ]
                if not found:
                    wrong.append(f"{which}nothing in {self} matches {old.pattern!r}")
                self.todo += [(self.start + a, self.start + b, to) for a, b, to in found]
                continue
            old, new = clean(old), clean(new)
            # x x is twice in x x x
            spots = (
                [m.start() for m in re.finditer(f"(?={re.escape(old)})", self.text[self.start : self.stop])]
                if old
                else []
            )
            if not old or old == new:
                wrong.append(
                    which
                    + (
                        "the old text is empty; write() replaces a whole place"
                        if not old
                        else "the old and the new text are the same"
                    )
                )
            elif not spots:
                wrong.append(f"{which}the old text is not in {self}; {self._near(old)}")
            elif len(spots) > 1:
                wrong.append(
                    f"{which}the old text is {len(spots)} times in {self}: {self._where(spots)}. Add a line around it, or give re.compile(…) to change every match"
                )
            else:
                self.todo += [(self.start + x, self.start + x + len(old), new) for x in spots]
        self.todo.sort()
        wrong += [
            f"two changes overlap in line {self._line(b[0])}; make them one"
            for a, b in zip(self.todo, self.todo[1:], strict=False)
            if b[0] < a[1]
        ]
        if wrong:
            theirs = self._news()
            raise LookupError("\n".join(wrong) + "\nNothing was changed." + (f"\n{theirs}" if theirs else ""))

    def put(self, text: str) -> None:
        """Note a new text for all of the place."""
        if not isinstance(text, str):
            raise TypeError(f"write() takes a text, not a {type(text).__name__}")
        # its line ends stay; a new file gets those of the text
        if self.text and (self.end == "\r\n" or "\r" not in self.text):
            text = text.replace("\r\n", "\n")
        start, stop = self.start, self.stop
        if self.part is None:
            text += "\n" if text and self.text.endswith("\n") and not text.endswith("\n") else ""
        else:
            text = text and text.removesuffix("\n") + "\n" * (self.text[stop - 1] == "\n")
        self.anew, self.todo = True, [(start, stop, text)]

    def save(self) -> Report:
        """Write the changes, unless they would undo what somebody else has done. Returns the changed lines."""
        whole, file, asked = self.anew and self.part is None, versions.place(self.file), False
        while (text := self._text()) != self.text or not self.exists:
            with versions.quiet():
                if file and not asked:
                    if self.anew and self.part:
                        self._check(file)
                    versions.before_write(file, whole)
                asked, done = True, self._write(file, text, whole)
            if done:
                return self._report(text, whole)
            pairs = self.pairs
            self.__init__(f"{self.file}{self._lines()}")
            self.replace(pairs)
        return Report(f"{self.name}: no change, this is its text already")

    def _text(self) -> str:
        """The text of the whole file with the changes."""
        out, at = [], 0
        for a, b, new in self.todo:
            out += [self.text[at:a], new]
            at = b
        return "".join(out) + self.text[at:]

    def _write(self, file: str | None, text: str, whole: bool) -> bool:
        """False if somebody else has written it since it was read here: a change is then looked for in the text that it has now."""
        theirs, lost = "" if whole else self._news(), ""
        with _alone():
            if self.file.exists() != self.exists or self.exists and self.file.read_bytes() != self.data:
                if self.anew:
                    raise versions.FileChanged(f"{self.name} was changed at this very moment; do it again")
                return False
            bom = BOM if self.data.startswith(BOM) else b""
            state.store(self.file, bom + text.replace("\n", self.end).encode())
            if file:
                lost = versions.wrote(file, whole)
        for x in (theirs, lost if self.anew else ""):  # who names the old text knows what goes
            if x:
                print(x)  # a loop or `x = edit(…)` shows no results
        return True

    def _report(self, text: str, whole: bool) -> Report:
        """Show the user the change, let live code follow it, and say which lines are new."""
        from .display import block
        from .turn import sync

        hunks = _compare(self.text, text) if whole else self._hunks(text)
        old, new = self.text.split("\n"), text.split("\n")
        block(
            "diff",
            title=f"{'edited' if self.exists else 'created'} {self.name}",
            diff=_diff(self.name, old, new, hunks),
        )
        if live := sync(os.path.realpath(self.file)):
            print(live)
        if not self.exists:
            return Report(f"{self.name}: created, {_count(text)}")
        head = (
            f"written, {_count(text)}"
            if whole
            else f"{len(self.todo)} changes"
            if len(self.todo) > 1
            else "changed"
        )
        return Report(f"{self.name}: {head}\n{_changed(new, hunks)}")

    def _check(self, file: str) -> None:
        """Lines are replaced only if they are what this session knows of them. Their numbers count in the text it has read."""
        if not (k := versions.look(file)):
            return
        with contextlib.suppress(LookupError, ValueError):
            text, _ = self._decode(k.seen)
            a, z = self._span(text)
            # what it has changed itself, it knows
            same = text[a:z] == self.text[self.start : self.stop] or k.by != "others"
            moved = any(m - j != n - i and i < self.part[1] for i, n, j, m in _compare(text, self.text))
            if same and not moved:
                return
        raise versions.FileChanged(
            f"{self} is not what you have read, so nothing was written. Since then:\n{versions.difference(k.seen, self.data)}\nRead it again; edit() finds a text wherever it is now."
        )

    def _news(self) -> str:
        """What somebody else has changed in the file since this session read it."""
        file = versions.place(self.file)
        with versions.quiet():
            k = file and versions.look(file)
        return (
            f"[{self.name} was also changed by {k.who} since you read it:\n{versions.difference(k.text, self.data)}]"
            if k and k.by == "others"
            else ""
        )

    # -- what errors and results say -----------------------------------------------------------------------------------------
    def __str__(self) -> str:
        return self.name + self._lines()

    def _lines(self) -> str:
        return f":{'-'.join(map(str, sorted({*self.part})))}" if self.part else ""

    def _line(self, at: int) -> int:
        return self.text.count("\n", 0, at) + 1

    def _where(self, spots: list[int]) -> str:
        return ", ".join(f"line {self._line(self.start + x)}" for x in spots[:8]) + (
            ", …" if len(spots) > 8 else ""
        )

    def _near(self, old: str) -> str:
        """The place that is most like the text, and the first line that differs."""
        want, have = old.split("\n"), self.text[self.start : self.stop].split("\n")
        key = max(range(min(len(want), 20)), key=lambda i: len(want[i].strip()))
        best, like = (0, 0), lambda x: x.strip()[:300]
        for hit in difflib.get_close_matches(like(want[key]), {like(x) for x in have}, 3, 0.6):
            for i in [i for i, x in enumerate(have) if like(x) == hit][:50]:
                i = max(0, i - key)
                best = max(
                    best,
                    (
                        sum(
                            difflib.SequenceMatcher(None, like(a), like(b)).ratio()
                            for a, b in zip(want, have[i : i + 50], strict=False)
                            if a.strip()
                        ),
                        i,
                    ),
                )
        if not best[0]:
            return "nothing in it is similar"
        i, first, end = best[1], self._line(self.start), len(want) - 1
        fits = lambda k, x, there: (
            there.endswith(x) if k == 0 < end else there.startswith(x) if k == end > 0 else there == x
        )
        k = next((k for k, x in enumerate(want) if i + k >= len(have) or not fits(k, x, have[i + k])), 0)
        there = have[i + k] if i + k < len(have) else "has ended"
        # of a long line, the place where it differs
        a = max(0, len(os.path.commonprefix([there, want[k]])) - 100)
        return f"closest is line {first + i}, and line {first + i + k} differs:\n  file: {there[a : a + 200]!r}\n  old:  {want[k][a : a + 200]!r}"

    def _hunks(self, text: str) -> list[Hunk]:
        """[(first old line, end, first new line, end)] of the changes, counted from 0."""
        starts, out, shift = [m.end() for m in re.finditer("\n", self.text)], [], 0
        a, b = self.text.split("\n"), text.split("\n")
        for x, y, new in self.todo:
            i, k = bisect.bisect_right(starts, x), bisect.bisect_right(starts, y) + 1
            j, grown = i + shift, new.count("\n") - self.text.count("\n", x, y)
            shift, m = shift + grown, k + shift + grown
            if out and i < out[-1][1]:  # two changes in one line
                (i, _, j, _) = out.pop()
            out.append((i, k, j, m))
        return [h for h in (_trim(a, b, *h) for h in out) if h[0] < h[1] or h[2] < h[3]]


def _pair(x: Any) -> Change:
    if isinstance(x, dict):
        pick = lambda names: next((x[k] for k in names if k in x), None)
        x = pick(OLD), pick(NEW)
    if (
        not isinstance(x, (tuple, list))
        or len(x) != 2
        or not isinstance(x[0], (str, re.Pattern))
        or not isinstance(x[1], str)
    ):
        raise TypeError(
            "edit() takes edit(path, old, new) or edit(path, [(old, new), …]); old is a text or re.compile(…), new a text"
        )
    if isinstance(x[0], re.Pattern) and not isinstance(x[0].pattern, str):
        raise TypeError("the pattern is for bytes; files are changed as text")
    return tuple(x)  # ty: ignore[invalid-explicit-return]


@contextlib.contextmanager
def _alone() -> Generator[None]:
    """The agents of a project save one after the other, so that no change is lost between looking and writing."""
    with contextlib.ExitStack() as end:
        with contextlib.suppress(OSError):  # a file system that has no locks
            lock = os.open(state.home if state.home.is_dir() else state.root, os.O_RDONLY)
            end.callback(os.close, lock)
            for _ in range(200):  # not for ever: the other one may hang
                with contextlib.suppress(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                time.sleep(0.005)
        yield


def _count(text: str) -> str:
    n = text.count("\n") + (not text.endswith("\n") and text != "")
    return f"{n} line{'s' * (n != 1)}"


# -- the lines that are new ----------------------------------------------------------------------------------------------


def _trim(a: list[str], b: list[str], i: int, k: int, j: int, m: int) -> Hunk:
    """Without equal lines at both ends. An empty text has no line, though split() finds one in it."""
    if a == [""]:
        return 0, 0, 0, len(b) - (not b[-1])
    if b == [""]:
        return 0, len(a) - (not a[-1]), 0, 0
    while i < k and j < m and a[i] == b[j]:
        i, j = i + 1, j + 1
    while i < k and j < m and a[k - 1] == b[m - 1]:
        k, m = k - 1, m - 1
    return i, k, j, m


def _compare(old: str, new: str) -> list[Hunk]:
    """The same as Place._hunks for two texts."""
    a, b = old.split("\n"), new.split("\n")
    i, k, j, m = _trim(a, b, 0, len(a), 0, len(b))
    if (k - i) * (m - j) > 4_000_000:
        return [(i, k, j, m)]
    return [
        (i + w, i + x, j + y, j + z)
        for tag, w, x, y, z in difflib.SequenceMatcher(None, a[i:k], b[j:m], autojunk=False).get_opcodes()
        if tag != "equal"
    ]


def _changed(b: list[str], hunks: list[Hunk], most: int = 1500) -> str:
    """The changed lines with their numbers and one line around them."""
    out, last = [], 0
    for (i, k, j, m), after in zip(hunks, [*hunks[1:], None], strict=False):
        out += [f" {n + 1}: {b[n]}" for n in range(max(last, j - 1), j)]
        out += [f"+{n + 1}: {b[n]}" for n in range(j, m)] or [f"({_count(chr(10) * (k - i))} removed)"]
        out += [f" {m + 1}: {b[m]}"] if m < len(b) - (not b[-1]) and not (after and after[2] == m) else []
        last = m + 1
    text = "\n".join(x[:200] for x in out)
    if len(text) > most:
        text = text[: text.rfind("\n", 0, most) + 1] + f"… {text.count(chr(10), most) + 1} more lines"
    return text


def _diff(name: str, a: list[str], b: list[str], hunks: list[Hunk]) -> str:
    """A unified diff, for the user."""
    out, y = [f"--- {name}", f"+++ {name}"], 0
    for (i, k, j, m), after in zip(hunks, [*hunks[1:], None], strict=False):
        x = max(y, i - 1)
        y = min(max(k, len(a) - (not a[-1])), after[0] if after else k + 1, k + 1)
        out += [
            f"@@ -{x + 1},{y - x} +{j - i + x + 1},{y - k + m - j + i - x} @@",
            *(f" {t}" for t in a[x:i]),
            *(f"-{t}" for t in a[i:k]),
            *(f"+{t}" for t in b[j:m]),
            *(f" {t}" for t in a[k:y]),
        ]
    return "\n".join(out)
