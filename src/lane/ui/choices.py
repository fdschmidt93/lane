"""A list to choose from, as long as you like: it draws only the lines you see."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Iterable
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.events import Key
from textual.geometry import Size
from textual.message import Message
from textual.strip import Strip
from textual.widget import Widget

HOME = os.path.realpath(os.path.expanduser("~"))


class Again:
    """For what ends or reaches more than you may have meant: the first press says what, the same one again does it."""

    SECONDS, HELD = 3, 0.1

    def __init__(self) -> None:
        self.what: object = None
        self.when = 0.0
        self.last: Key | None = None
        self.held = self.soon = False  # the same key came just before
        self.where: object = None  # what had the keys when this one was pressed first
        self.times = 0  # how often it has come since, each time soon after the last

    def key(self, event: Key, where: object) -> None:
        """Every key that is pressed, and each time that one repeats itself while it is held down."""
        last, self.last = self.last, event
        since = event.time - last.time if last is not None and last.key == event.key else 9
        self.held, self.soon = since < self.HELD, since < 1
        self.times = self.times + 1 if self.soon else 0
        if not self.soon:
            self.where = where

    def elsewhere(self, here: object) -> bool:
        """Is this a key that is still held down since it did something in another place, as it closed a panel? It means nothing here."""
        return self.where is not here and (self.held or self.times == 1)

    def __call__(self, what: object) -> bool:
        """Is this the second time?"""
        before, when, self.what, self.when = self.what, self.when, what, time.monotonic()
        if second := before == what and self.when - when < self.SECONDS:
            self.what = None  # the next one is a first again
        return second

    async def one(self) -> bool:
        """Is this a press of its own? While a key is held down, it comes again after a while, and then faster than anybody presses it."""
        if last := not self.held and self.last:
            if not self.soon:
                return True
            await asyncio.sleep(self.HELD)
        return bool(last) and (self.last is last or self.last.key != last.key)

    async def pressed(self, what: object) -> bool:
        """Is this the second press? A key that is held down is one: it comes again and again, the first time only after a while."""
        if self.held and self.what == what:
            return False
        last, when = self.last, self.when
        if not self(what):
            return False
        await asyncio.sleep(self.HELD)
        if self.last is last or self.last.key != last.key:
            return True
        self.what, self.when = what, when
        return False


def span(n: float) -> str:
    """Seconds as one number with its unit, such as 5m; days from the second one on."""
    units = ("d", 86400, 172800), ("h", 3600, 3600), ("m", 60, 60), ("s", 1, 0)
    return next(f"{max(0, int(n)) // size}{unit}" for unit, size, least in units if max(0, n) >= least)


def short(path: str) -> str:
    """A folder as you would write it."""
    return "~" + path[len(HOME) :] if f"{path}/".startswith(f"{HOME}/") else path


class Choices(Widget, can_focus=False):
    """The keys stay where you type. `draw(row, chosen, width)` gives the Text of one line, and is asked only for those on screen."""

    ALLOW_SELECT = False
    head = 0  # lines above the rows, which a subclass draws

    class Chosen(Message):
        """You clicked on a row, which is now the chosen one."""

    def __init__(self, draw: Callable[[Any, bool, int], Text], rows: Iterable[Any] = (), **more: Any) -> None:
        super().__init__(**more)
        self.draw, self.rows, self.at, self.top = draw, list(rows), 0, 0

    @property
    def row(self) -> Any:
        return self.rows[self.at] if self.rows else None

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return len(self.rows) + self.head

    @property
    def room(self) -> int:
        return max(1, self.size.height - self.head)

    def show(self, rows: list[Any], at: int = 0, keep: bool = False) -> None:
        """Other rows; keep: without moving the list."""
        room, before = self.size.height - self.head, len(self.rows)
        self.rows, self.at, self.top = rows, at, self.top if keep else 0
        self.move(0)
        if (
            len(rows) != before and min(len(rows), before) <= room
        ):  # else it stays as high as it is, and that saves most of the work
            self.refresh(layout=True)

    def move(self, n: int) -> None:
        """n rows on; it goes along with the chosen one."""
        self.at = max(0, min(self.at + n, len(self.rows) - 1))
        self.top = max(0, self.at - self.room + 1, min(self.top, self.at, len(self.rows) - self.room))
        self.refresh()

    def on_resize(self) -> None:
        self.move(0)

    def render_line(self, y: int) -> Strip:
        i, width, style = self.top + y - self.head, self.size.width, self.rich_style
        if not 0 <= i < len(self.rows):
            return Strip.blank(width, style)
        text = self.draw(self.rows[i], i == self.at, width)
        text.end, console = "", self.app.console
        if i == self.at and "reverse" in str(text.style) + "".join(
            str(s.style) for s in text.spans[:1]
        ):  # dim on the bright bar cannot be read
            text.spans = [s for s in text.spans if s.style != "dim"]
        return (
            Strip(text.render(console))
            .adjust_cell_length(width)
            .apply_style(style + console.get_style(text.style))
        )  # also what is behind it

    def on_click(self, event: events.Click) -> None:
        event.stop()
        at = event.get_content_offset(self)
        if at and 0 <= (i := self.top + at.y - self.head) < len(self.rows):
            self.at = i
            self.move(0)
            self.post_message(self.Chosen())

    def on_mouse_scroll_down(self, event: events.MouseEvent, n: int = 1) -> None:
        event.stop()
        self.move(n)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.on_mouse_scroll_down(event, -1)


CONTROL = {
    **{i: 0x2400 + i for i in range(32) if i not in (9, 10)},
    127: 0x2421,
    **dict.fromkeys(range(128, 160), 65533),
}


class Finding:
    """What `/` begins where letters are keys: you type words, and only what has them stays. Every other key does what it always does and ends
    the typing; `Esc` shows all again."""

    def __init__(self, words: str = "") -> None:
        self.words, self.typing = words, False
        self.emptied = False  # the last key was the backspace that has ended it

    def press(self, event: Key, again: Again, some: bool = True) -> bool:
        """Whether this key was for it. some: has anything what you search for? Else Enter has nothing to go to."""
        if event.key == "backspace" and (self.typing or self.emptied and again.soon):
            if self.words:
                self.words = self.words[:-1]
            elif not again.soon:  # else it may still be held down, and would go on to close something
                self.typing, self.emptied = False, True
            return True
        self.emptied = False
        if self.typing and letter(event):
            self.words += event.character or ""
        elif not self.typing and event.character == "/":
            self.words, self.typing = "", True
        elif self.typing and event.key == "enter" and not some:
            pass
        elif event.key == "escape" and (self.typing or self.words):
            self.words, self.typing = "", False
        else:
            self.typing = False
            return False
        return True

    @property
    def shown(self) -> str:
        """How it stands in a title or in the line of keys; nothing if you do not search."""
        return f"/{self.words}" + "▏" * self.typing if self.typing or self.words else ""


def letter(event: events.Key) -> bool:
    """Whether a key is a character of a text, also one that you do not see, such as the one that joins emoji, or joins or parts letters in Persian."""
    return event.is_printable or len(event.character or "") == 1 and event.character >= "\xa0"  # ty: ignore[unsupported-operator]


def safe(text: object) -> str:
    """A text whose orders to the terminal are shown instead of sent."""
    return str(text).translate(CONTROL)


def keys_line(keys: Iterable[tuple[str, str]], gap: int = 3, style: str = "dim") -> Text:
    """[(key, what it does)] in one line."""
    return Text(" " * gap).join(
        Text.assemble((f"{k} " if k else "", "bold"), (str(what), style)) for k, what in keys
    )


def cut(text: str, width: int, end: bool = False) -> str:
    """A plain text that is not wider than this; end: keep its end, which says most of a path."""
    if cell_len(text) <= width:
        return text
    kept = text[1 - width :] if end else text[: width - 1]
    while cell_len(kept) >= width > 1:  # some characters take two columns
        kept = kept[1:] if end else kept[:-1]
    return "…" + kept if end else kept + "…"
