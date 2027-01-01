"""Pictures in the terminal, by kitty's graphics protocol. The terminal gets a picture once; where it stands is said by placeholder
characters, so for the interface it is text: it scrolls, folds and is cut off like any other."""

from __future__ import annotations

import base64
import fcntl
import os
import struct
import sys
import termios
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from rich.console import Console, ConsoleOptions
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from ..core.wire import BlockInfo

if TYPE_CHECKING:
    from lane.ui.api import _App
    from lane.ui.app import LaneApp

HOLDER, HIGH = "\U0010eeee", 24  # lines, at most
# The combining characters that stand for 0, 1, 2 …: rowcolumn-diacritics.txt of kitty
MARKS = [
    chr(c)
    for p in """305 30d 30e 310 312 33d-33f 346 34a-34c 350-352 357 35b 363-36f 483-487 592-595 597-599 59c-5a1 5a8 5a9 5ab 5ac 5af 5c4
610-617 657-65b 65d 65e 6d6-6dc 6df-6e2 6e4 6e7 6e8 6eb 6ec 730 732 733 735 736 73a 73d 73f-741 743 745 747 749 74a 7eb-7f1 7f3 816-819 81b-823
825-827 829-82d 951 953 954 f82 f83 f86 f87 135d-135f 17dd 193a 1a17 1a75-1a7c 1b6b 1b6d-1b73 1cd0-1cd2 1cda 1cdb 1ce0 1dc0 1dc1 1dc3-1dc9 1dcb
1dcc 1dd1-1de6 1dfe 20d0 20d1 20d4-20d7 20db 20dc 20e1 20e7 20e9 20f0 2cef-2cf1 2de0-2dff a66f a67c a67d a6f0 a6f1 a8e0-a8f1 aab0 aab2 aab3 aab7
aab8 aabe aabf aac1 fe20-fe26 10a0f 10a38 1d185-1d189 1d1aa-1d1ad 1d242-1d244""".split()
    for a, _, b in [p.partition("-")]
    for c in range(int(a, 16), int(b or a, 16) + 1)
]


def drawable() -> bool:
    """Does this terminal know the placeholders? herdr draws what they stand for, tmux and screen do not hand them on."""
    e = os.environ
    return (
        not e.get("TMUX")
        and ("KITTY_WINDOW_ID" in e or "HERDR_ENV" in e or e.get("TERM") in ("xterm-kitty", "xterm-ghostty"))
        and "STY" not in e
    )


def cell() -> tuple[float, float]:
    """Pixels of one character: (width, height)"""
    try:
        rows, cols, x, y = struct.unpack(
            "HHHH", fcntl.ioctl(sys.__stdout__.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
        )
        return (x / cols, y / rows) if x and y else (9, 18)
    except (OSError, ValueError, ZeroDivisionError):
        return 9, 18


def fit(width: int, height: int, room: int, high: int = HIGH) -> tuple[int, int]:
    """(columns, lines) for so many pixels: as large as it is, or smaller."""
    w, h = cell()
    scale = min(1, room * w / width, high * h / height, len(MARKS) * w / width)
    return max(1, round(width * scale / w)), max(1, round(height * scale / h))


class Picture:
    """For Rich. b: path, width and height of a PNG file, title."""

    def __init__(self, b: BlockInfo, app: LaneApp | _App, high: int = HIGH) -> None:
        self.b, self.app, self.high = b, app, high

    room: tuple[int | None, bool] = None, False  # as of Curves: a picture that is opened takes all of it

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Text | Segment]:
        b = self.b
        if not (b.get("width") and b.get("height") and self.app.pictures is not None):
            size = f"{b['width']} × {b['height']}, " if b.get("width") else ""
            yield Text(f"{size}{b['path']}", "dim")
            return
        cols, rows = fit(
            b["width"],
            b["height"],
            options.max_width,
            self.room[0] if self.room[1] else self.high,  # ty: ignore[invalid-argument-type]
        )
        try:
            id = send(self.app, b["path"], cols, rows)
        except OSError as e:
            yield Text(f"{b['path']}: {e.strerror}", "red")
            return
        for y in range(rows):
            yield line(id, y, cols)
            yield Segment.line()


def number(app: LaneApp | _App) -> int:
    """One for a new picture: the colour of its placeholders is its lowest byte, their third mark the highest."""
    n = app.numbers = getattr(app, "numbers", -1) + 1  # ty: ignore[invalid-assignment]
    return (
        ((os.getpid() + n // 240) % 0xFF + 1 << 24) + 16 + n % 240
    )  # another lane may run in the same terminal


def give(
    app: LaneApp | _App,
    id: int,
    data: str,
    cols: int,
    rows: int,
    ready: Callable[[], object] | None = None,
) -> None:
    """Give the terminal this PNG, as base64, under a number that is not on the screen; what is drawn next may name it. Never inside of ?2026h and l, which say that a picture
    of the screen is not complete yet: kitty 0.51 then loses all pictures for as long as data comes, as it does with one whose number gets new data. ready() is called when the terminal has it, at once in one that does not say so."""
    parts = [data[i : i + 4096] for i in range(0, len(data), 4096)]
    head = f"a=T,U=1,q={0 if ready else 2},f=100,i={id},c={cols},r={rows},"
    app.to_terminal(
        "".join(f"\x1b_G{head * (not i)}m={int(i < len(parts) - 1)};{x}\x1b\\" for i, x in enumerate(parts))
    )
    if ready and app.confirms is not False:
        app.given[id] = ready
        app.set_timer(5, lambda: late(app, id, ready))
    elif ready:
        ready()


def given(app: LaneApp | _App, id: int) -> None:
    """The terminal has this picture, or nobody waits for its word any longer."""
    if id in app.given:
        app.given.pop(id)()


def late(app: LaneApp | _App, id: int, ready: Callable[[], object]) -> None:
    """A terminal that has never said that it has a picture does not do so, and one that has may be another by now."""
    if app.given.get(id) is ready:
        app.confirms = app.confirms or False
        given(app, id)


def line(id: int, y: int, cols: int) -> Segment:
    """A line of placeholders."""
    return Segment(
        "".join(HOLDER + MARKS[y] + MARKS[x] + MARKS[id >> 24] for x in range(cols)),
        Style(color=f"color({id & 0xFF})"),
    )  # one of 256, as these colours reach the terminal as they are, also where TERM promises no more


def send(app: LaneApp | _App, path: str, cols: int, rows: int, data: str = "") -> int:
    """Give the terminal the picture in this size, once; returns its number. data: the PNG as base64, if `path` is only a name for it."""
    if (path, cols, rows) not in app.pictures:  # ty: ignore[unsupported-operator]
        if not data:
            with open(path, "rb") as f:
                data = base64.standard_b64encode(f.read()).decode()
        app.pictures[path, cols, rows] = number(app)  # ty: ignore[invalid-assignment]
        give(app, app.pictures[path, cols, rows], data, cols, rows)
    return app.pictures[path, cols, rows]
