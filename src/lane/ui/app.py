"""The terminal interface: a list of blocks, a prompt and a status line. Looks, keys and commands are plugins (defaults.py)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import faulthandler
import functools
import hashlib
import inspect
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
import uuid
import weakref
from collections import Counter, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable, Iterator, Sequence
from datetime import datetime
from pathlib import Path
from string import ascii_letters, digits
from types import FrameType, SimpleNamespace
from typing import IO, TYPE_CHECKING, Any, NoReturn

from rich.cells import cell_len, set_cell_size, split_graphemes
from rich.console import Group
from rich.protocol import is_renderable
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from rich.theme import Theme
from textual._ansi_sequences import ANSI_SEQUENCES_KEYS
from textual._compositor import ChopsUpdate
from textual.actions import SkipAction
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.document import _wrapped_document
from textual.drivers.linux_driver import LinuxDriver
from textual.events import Key, Paste
from textual.geometry import Offset
from textual.screen import ModalScreen, Screen
from textual.selection import SelectEnd, SelectStart
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static, TextArea
from textual.worker import WorkerCancelled, WorkerFailed

from lane import client
from lane.client import Client, choice, numbered
from lane.core import config, desktop, packages
from lane.core.box import argv, open_own
from lane.core.live import FAULTS, LANE
from lane.core.wire import BlockInfo, Request, SessionInfo

from . import api, ground, images
from .choices import CONTROL, Finding, cut, keys_line, letter, safe, short
from .code import fresh, settled, turns
from .dialogs import Line, Pick
from .find import Texts, marks
from .lines import Growing, Lines, Page, Selecting, flat
from .menu import Menu
from .pane import Pane, Tile

if TYPE_CHECKING:
    import builtins

    import rich.console
    import textual.css.query
    import textual.document._document
    import textual.events
    import textual.selection
    import textual.strip
    import textual.visual
    import textual.worker

api.live.anew = (Widget,)
LEVELS = {
    "minimal": "ansi_blue",
    "low": "ansi_blue",
    "medium": "ansi_cyan",
    "high": "ansi_magenta",
    "xhigh": "ansi_bright_magenta",
    "max": "#fe8019",
}  # red is for what has failed
PAGE, MOST = 120, 400  # blocks loaded at a time, and at most to be seen at once; the others load on the way
SEEN = 0.5  # what you begin to write this many seconds after a question came up answers it
YOURS = {
    "answer",
    "btw",
    "close",
    "history",
    "name",
    "trust",
    "cap",
    "login",
    "logout",
    "mcp",
    "model",
    "new",
    "settings",
    "quit",
    "detach",
    "reload",
}  # an agent cannot run these with ui.do
SIGNS = {
    "down": "↑↓",
    "ctrl+minus": "ctrl+-",
    "left": "←",
    "escape": "esc",
    "shift+down": "shift+↑↓",
    "question_mark": "?",
    "slash": "/",
}  # how keys are written; one stands for both directions
HERDR = (
    192 * 1024
)  # bytes; it drops a longer text for the clipboard without a word, see issue 4194 of herdrdev/herdr
EMPTY = "message"
PNG = "-t", "image/png"  # of wl-copy, wl-paste and xclip

ESCAPE = re.compile(
    r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|[ -/]*[0-~])"
)  # colours and other orders to a terminal


class Shown:
    """Something from Rich. If it fails while it is drawn, `instead` is shown."""

    def __init__(self, x: rich.console.RenderableType, app: LaneApp, what: str, instead: str) -> None:
        self.x, self.app, self.what, self.instead = x, app, what, instead

    def __rich_console__(
        self, console: rich.console.Console, options: rich.console.ConsoleOptions
    ) -> Iterator[Segment]:
        self.app.alive()  # drawing a lot takes long, but it goes on
        try:
            out: Iterable[Segment] = list(console.render(self.x, options))
        except FAULTS as e:
            self.app.fail(self.what, e)
            out = console.render(Text(self.instead), options)
        yield from (s for s in out if not s.control)


def drawable(x: object, app: LaneApp, what: str = "", instead: str = "") -> Shown | Text | Widget:
    """Anything a plugin returned, as something that can be drawn."""
    if isinstance(x, Widget):
        return x
    if not isinstance(x, Text):
        if not isinstance(x, str) and is_renderable(x):
            return Shown(x, app, what, instead)  # ty: ignore[invalid-argument-type]
        x = Text(str(x))
    return x


# what a plugin shows below the message box: (name, line, rows, what stands beside its name)
Part = tuple[str, Shown | Text | None, list[dict[str, Any]], str]


def typed(b: BlockInfo) -> str | None:
    """What you wrote in the message box for this block, if you did."""
    if b.get("by") == "user" and "args" in b:  # else it did not run, and is kept as you wrote it
        return "".join({"script": "!", "code": ">"}.get(k, "") + str(x) for k, x in b["args"].items())
    return b.get("text") if b["kind"] == "user" and not b.get("sender") else None


def plain(x: object) -> str:
    """The text of anything a renderer returned."""
    if isinstance(x, Text):
        return x.plain
    if isinstance(x, Group):
        return "\n".join(map(plain, x.renderables))
    return (
        getattr(x, "markup", None)
        or getattr(x, "code", None)
        or (plain(x.renderable) if hasattr(x, "renderable") else str(x))
    )


def clean(text: str) -> str:
    """What goes into the message box: no orders to a terminal."""
    return ESCAPE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).translate(dict.fromkeys(CONTROL))


def is_a(b: BlockInfo, kind: str) -> bool:
    return bool(b.get("reasoning")) if kind == "thinking" else b["kind"] == kind


async def arrange(box: Widget, widgets: Sequence[Widget], old: Iterable[Widget]) -> None:
    """Have just these widgets in a box, in this order, in place of `old`; those that are there already stay as they are."""
    await box.remove_children([w for w in old if w not in widgets])
    new: list[Widget] = []
    for w in [*widgets, None]:
        if w is not None and w.parent is not box:
            new.append(w)
        elif new:
            await box.mount_all(new, before=w)
            new = []


def fitted(hints: Sequence[tuple[str, str]], room: int, style: str = "dim") -> Text:
    """[(key, what it does)] in one line. If there is little room, those before the last two leave it."""
    hints = [*hints]
    wide = lambda gap: sum(cell_len(f"{k} {what}") + gap for k, what in hints) - gap > room
    gap = 2 if wide(3) else 3
    while len(hints) > 2 and wide(gap):
        del hints[-3]
    line = keys_line(hints, gap, style)
    line.no_wrap, line.overflow = True, "ellipsis"
    return line


class Block(Page, can_focus=True):
    """One block: a title that is always there, and a body unless folded. One widget, so many of them stay fast."""

    if TYPE_CHECKING:
        app: LaneApp
        data: BlockInfo  # ty: ignore[incompatible-mutable-override]
        parent: Turn
    FOCUS_ON_CLICK = False  # a press may start a selection; on_click decides
    auto_links = False  # a link() looks as its plugin wrote it  # ty: ignore[invalid-assignment]

    def __init__(self, data: BlockInfo) -> None:
        kind = re.sub(r"[^A-Za-z0-9_-]", "-", str(data["kind"]))
        super().__init__(classes=f"block {kind if kind[:1].isalpha() else 'k' + kind}", markup=False)
        self.data = data
        self.folded: bool | None = None
        # the parts that Lines has drawn: {(width, make, text): lines}
        self.done: dict[tuple[int, Callable, str], list[textual.strip.Strip]] = {}
        self.titled = False  # whether its first line stands for all of it
        self.began = ""  # the time that it shows at the right

    def timed(self) -> None:
        """Show when the turn began, if this is what it began with and the user wants to see it."""
        on = self.app.settings.get("timestamps") and self.data["kind"] in ("user", "event")
        if self.began != (now := self.app.clock(self.data.get("time")) if on else ""):
            self.began = now
            self.refresh()

    def render_line(self, y: int) -> Strip:
        """With the time in the first line, or in the last if there is no room. It is no part of the text, so it is never copied."""
        line, began = super().render_line(y), f"  {self.began} "
        if not self.began or y not in (0, self.content_size.height - 1):
            return line
        left = self.content_size.width - len(began)
        full = lambda x: cell_len(x.text.rstrip()) > left
        if full(line) or y and not full(super().render_line(0)):
            return line
        style = self.visual_style.rich_style + Style(dim=True)
        return Strip([*line.adjust_cell_length(left, self.visual_style.rich_style), Segment(began, style)])

    def draw(self) -> None:
        self.timed()
        b, kind = self.data, "thinking" if self.data.get("reasoning") else self.data["kind"]
        title, body, fold, preview = self.app.look(b)
        starts = self.app.starts(kind, b, fold)
        if (
            hide := kind in self.app.hidden
            and starts is not False
            and self.app.folds.get(b["id"]) is not False
        ):
            if not b.get("md"):
                self.display, self.folded = False, True
                return
            title, body, *_, preview = self.app.look({**b, "reasoning": ""})  # the answer below a thought
        self.titled = title is not None or preview is not None
        self.display = not (title is None and body is None and preview is None)  # another block shows it
        if not self.display:
            return
        if hide:  # what folds is the thought, and folded it is not there at all
            title, preview = None, Group(*(x for x in (title, body) if x is not None))
        if self.folded is None or fold is None:  # None: there is nothing to fold, so far
            self.folded = self.app.folds.get(self.data["id"], starts)
        self.set_class(self.folded, "folded")  # ty: ignore[invalid-argument-type]
        self.set_class(self.data["kind"] == "text" and not self.data.get("md"), "thought")
        show = [title] if title is not None else []
        if not self.folded or title is None:
            show.append(body)
        if preview is not None and self.folded:
            show = [preview]
        elif title is None and self.folded:
            lines = (
                self.app.text_of(self.data) if isinstance(body, Widget) else plain(body)
            ).strip().splitlines() or [""]
            show = [Text(lines[0] + (f"  … {len(lines) - 1} more lines" if len(lines) > 1 else ""), "dim")]
        guard = lambda x: drawable(x, self.app, f"render({self.data['kind']!r})", self.app.text_of(self.data))
        show = [x if isinstance(x, Growing) else guard(x) for y in show if y is not None for x in flat(y)]
        if (
            [type(x) for x in show] == [type(x) for x in self.children]
            and show
            and all(hasattr(x, "picture") for x in show)
        ):
            return  # it is there and knows what is new: another one in its place would flash
        if any(isinstance(x, Widget) for x in show):  # a plugin's own widgets
            self.update("")
            self.run_worker(
                self.app._await(
                    self.put([x if isinstance(x, Widget) else Static(x, markup=False) for x in show]),
                    "render",
                ),
                exclusive=True,
            )
        else:
            if self.children:
                self.remove_children()
            self.update(
                Lines(self.app, show, guard, self.done)
            )  # so all blocks are selected the same way: by screen line

    async def put(self, widgets: list[Widget]) -> None:
        await self.remove_children()
        await self.mount_all(widgets)

    def on_mount(self) -> None:
        self.draw()
        self.clear_cached_dimensions()  # if it was laid out before, Textual would keep it as high as it was without a text

    def on_focus(self) -> None:
        self.app.left = self.data["id"]

    def on_click(self, event: textual.events.Click) -> None:
        event.stop()
        if event.button == 2:
            self.app.insert(self.app.picked or self.app.clipboard)
            return
        if event.button == 3:
            self.app.quote(self)
            return
        if self.screen.get_selected_text():  # the end of a selection, not a click
            if event.style.meta.get("@click"):
                event.prevent_default()
            return
        if event.style.meta.get("@click"):  # a link, which runs by itself
            return
        self.focus()
        if (
            event.y == 0 and self.titled or event.chain > 1 or self.folded and not self.data.get("md")
        ):  # an answer is there also while its thought is folded
            self.app.fold(self)


class Kept:
    """What the interface that comes after this one needs if this one fails or hangs, in a file: what you are writing, and below it each key that you
    have pressed and that nobody has looked at yet. The keys come on a thread of their own, which goes on when all else hangs."""

    def __init__(self, file: IO[bytes] | None) -> None:
        self.file, self.lock = file, threading.RLock()
        self.before: dict[str, Any] | None = None
        self.keys: deque[Key | Paste] = deque()
        if file:
            file.seek(0)
            with contextlib.suppress(ValueError):  # of an older lane
                self.before, *rows = [json.loads(x) for x in file.read().splitlines() or [b"null"]]
                self.keys.extend(Paste(x) if key is None else Key(key, x) for key, x in rows)
            self.write(self.before)

    def row(self, e: Key | Paste) -> bytes:
        return json.dumps([None, e.text] if isinstance(e, Paste) else [e.key, e.character]).encode() + b"\n"

    def came(self, e: object) -> None:
        if self.file and isinstance(e, Key | Paste):
            with self.lock:
                self.keys.append(e)
                self.file.seek(0, os.SEEK_END)
                self.file.write(self.row(e))

    def taken(self, e: textual.events.Event) -> None:
        with self.lock:
            if e in self.keys:
                while self.keys.popleft() is not e:
                    pass
                self.write(self.now)  # or it would come twice

    def back(self, w: Widget) -> None:
        """The keys that wait in `w` are for the next interface, too."""
        keys = []
        while e := w._peek_message():
            w._pending_message = None
            keys += [e] * isinstance(e, Key | Paste)
        with self.lock:
            self.keys.extendleft(reversed(keys))

    def write(self, now: dict[str, Any] | None) -> None:
        if self.file:
            with self.lock:
                self.now = now
                self.file.seek(0)
                self.file.truncate()
                self.file.write(b"".join([json.dumps(now).encode() + b"\n", *map(self.row, self.keys)]))


def looks(x: object) -> object:
    """What x looks like, to compare it: a copy, as a plugin may add to the same Text. Something else than text is always new."""
    if isinstance(x, Group):
        return [looks(y) for y in x.renderables]
    return (x.copy(), x.style, x.justify, x.no_wrap, x.overflow) if isinstance(x, Text) else object()


class Still(Static):
    """Is asked to show something again and again: what is the same is not drawn again, which would lay out the whole screen."""

    was: object = None

    def update(self, x: textual.visual.VisualType) -> None:  # ty: ignore[incompatible-method-override]
        if (now := looks(x)) != self.was:
            self.was = now
            super().update(x)


class Aside(Still):
    """Below the conversation: not a part of what you select above it."""

    def get_selection(self, selection: textual.selection.Selection) -> tuple[str, str] | None:
        return super().get_selection(selection) if len(self.screen.selections) == 1 else None


class Dock(Aside, can_focus=True):
    """Below the message box: one quiet line each for agents, jobs and what plugins add. It opens when you go there."""

    if TYPE_CHECKING:
        app: LaneApp

    FOCUS_ON_CLICK = False
    auto_links = False  # ty: ignore[invalid-assignment]

    def __init__(self) -> None:
        super().__init__(id="dock", markup=False)
        self.parts: list[Part] = []
        self.rows: list[dict[str, Any]] = []
        # of each line on the screen, the id of its row
        self.lines: list[tuple[str, object] | None] = []
        # the id of the selected row, and where it stood
        self.at: tuple[str, object] | None = None
        self.near = 0
        self.open, self.fresh = False, False
        self.view: dict[str, Any] = {}  # what plugins remember while it is open
        self.part_: str | None = None  # the part whose line you clicked
        self.find = Finding()
        self.mine: tuple[str, object] | None = None  # the row whose key you have pressed, until that is done

    @property
    def row(self) -> dict[str, Any] | None:
        return next((r for r in self.rows if r["id"] == self.at), None)

    def part(self, name: str, do: Callable[[], object]) -> Part | None:
        """What a plugin shows here: (name, line, rows, what stands beside its name), or None."""
        if not (out := do()):
            return None
        if not (isinstance(out, tuple) and len(out) in (2, 3)):
            raise TypeError(f"expected (line, rows) or (line, rows, more) or None, got {str(out)[:80]}")
        rows = [
            {
                **r,
                "id": (name, r.get("id", n)),
                "text": drawable(r["text"], self.app),
                "keys": {k: (str(what), do) for k, (what, do) in (r.get("keys") or {}).items()},
            }
            for n, r in enumerate(out[1])
        ]
        line = None if out[0] is None else drawable(out[0], self.app)
        if isinstance(line, Widget) or not all(isinstance(r["text"], Text) for r in rows):
            raise TypeError("the line is no widget, and the text of a row a str or a Text")
        return str(name), line, rows, str(out[2] if out[2:] else "")

    @property
    def room(self) -> int:
        """How wide the line of a plugin can be: its name stands before it."""
        return self.app.size.width - 4 - self.names(d["name"] for d in api.docks)

    def names(self, names: Iterable[str]) -> int:
        """How wide the column of names is: a long one leaves room for what the others say."""
        return min(max(map(cell_len, names), default=0), self.app.size.width // 3)

    def fill(self, parts: list[Part]) -> None:
        self.display = self.open or any(line is not None for _, line, *_ in parts)
        if self.find.words:
            parts = [
                (name, line, hits, more) for name, line, rows, more in parts if (hits := self.hits(rows))
            ]
        self.parts = parts
        self.rows = [r for _, _, rows, _ in self.parts for r in rows]
        if (
            self.open and self.app.app_focus and not self.has_focus
        ):  # you went elsewhere while the terminal was in the background
            self.shut()
        if self.fresh and self.rows:
            rows = (
                [r for r in self.rows if r["id"][0] == self.part_]
                if self.part_ not in (None, "agents")
                else []
            )
            self.at, self.fresh, self.part_ = (
                next(
                    (r["id"] for k in ("first", "here") for r in rows or self.rows if r.get(k)),
                    (rows or self.rows)[0]["id"],
                ),
                False,
                None,
            )
        if (
            not self.row
            and self.at == self.mine is not None
            and (rows := [r for r in self.rows if r["id"][0] == self.at[0]])
        ):  # you have made it go: to the next of its kind
            self.at = min(rows, key=lambda r: abs(self.rows.index(r) - self.near))["id"]
        if self.find.words and not self.row and self.rows:
            self.at = self.rows[0]["id"]
        if row := self.row:
            self.near = self.rows.index(row)
        else:  # it has gone by itself, and its neighbour is not what you meant
            self.at = None
        if self.open and not self.rows and not self.find.words:
            self.app.type()
        self.draw()

    def hits(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The rows that have all words you search for: what you see of them, and what a plugin says besides in `words`."""
        q = self.find.words.lower().split()
        texts = Texts(f"{r['text'].plain} {r.get('words', '')}" for r in rows)
        out = [{**rows[i], "text": rows[i]["text"].copy()} for i in texts.having(q)]
        for r in out:
            for a, b in marks(r["text"].plain, q):
                r["text"].stylize("bold yellow", a, b)
        return out

    def draw(self) -> None:
        if not self.open:
            seen = [(name, line) for name, line, *_ in self.parts if line is not None]
            self.lines, wide = [None] * len(seen), self.names(name for name, _ in seen)
            self.update(
                Group(
                    *(
                        Text(
                            set_cell_size(cut(name, wide), wide + 2), "dim", no_wrap=True, overflow="ellipsis"
                        ).append_text(line)
                        if isinstance(line, Text)
                        else line
                        for name, line in seen
                    )
                )
            )
            return
        out, row = [], self.row
        for name, _, rows, more in self.parts:
            out.append(
                (
                    None,
                    Text(name, "bold dim", no_wrap=True, overflow="ellipsis").append(
                        f"   {more}" if more else "", "not bold"
                    ),
                )
            )
            for r in rows:
                t = (
                    Text(no_wrap=True, overflow="ellipsis")
                    .append("▌" if r is row else " ", "bold cyan")
                    .append_text(r["text"])
                )
                if r is row:
                    t.stylize("bold")
                out.append((r["id"], t))
        room = max(
            2, min(self.app.size.height // 2 - 1, self.app.lines_left() - 2)
        )  # its keys and one of the conversation stay, too
        details = (
            min(3, max(0, room - 2)) if any(r.get("more") for r in self.rows) else 0
        )  # always as many, so that nothing jumps
        room -= details
        near = self.at or self.rows and self.rows[min(self.near, len(self.rows) - 1)]["id"]
        cursor = next((i for i, (at, _) in enumerate(out) if at == near and at), 0)
        start = max(0, min(cursor - room // 2, len(out) - room))
        shown = out[start : start + room]
        if len(out) > start + room and shown[-1][0] is None:  # a title without a row below it
            shown.pop()
        hidden = len(out) - len(shown)
        more = (
            self.app.safely(lambda: [*row["more"]()], what="dock", failed=[])
            if row and row.get("more")
            else []
        )[:details]
        for x in [*more, *[""] * (details - len(more))]:
            shown.append((None, x := drawable(str(x) if isinstance(x, Widget) else x, self.app)))
            if isinstance(x, Text):
                x.no_wrap, x.overflow = True, "ellipsis"
        keys = {k: what for k, (what, _) in (row["keys"] if row else {}).items()}
        if self.find.typing:  # letters are for the search
            keys = {k: what for k, what in keys.items() if len(k) > 1}
        hint = [
            *([("delete", keys.pop("delete"))] if "delete" in keys else []),
            *keys.items(),
            *([("/", "search")] if not self.find.typing else []),
            *(
                [("↑↓", "choose")] * bool(self.rows)
                if not row
                else [("enter", "open")]
                if row.get("do")
                else []
            ),
            ("esc", "all" if self.find.shown else "back"),
        ]  # the first and the last two stay when there is little room
        if needs := Counter(r["needs"] for r in self.rows if r.get("needs") and r is not row):
            hint.insert(0, ("tab", "next: " + ", ".join(f"{n} {k}" for k, n in needs.items())))
        if len({r["id"][0] for r in self.rows}) > 1:
            hint.insert(-2, ("shift+↑↓", "next group"))
        if hidden:
            hint.insert(0, ("", f"{hidden} more"))
        if self.find.shown:
            hint.insert(0, (self.find.shown, f"{len(self.rows)} found" if self.find.words else "search"))
        self.lines = [at for at, _ in shown]
        self.update(Group(*(t for _, t in shown), fitted(hint, self.app.size.width - 2)))

    def enter(self, **view: object) -> None:
        """Open it, on the row that needs you, else on the one where you are."""
        if not self.rows:  # agents that have just started
            self.app.draw_panels()
        if self.rows:
            self.view, self.fresh, self.display = view, True, True
            self.screen.set_focus(self)
            if self.open:
                self.app.draw_panels()

    def shut(self) -> None:
        self.open, self.at, self.view, self.find = False, None, {}, Finding()

    def watch_has_focus(self, has: bool) -> None:  # ty: ignore[lost-keyword-for-regular-parameter]
        super().watch_has_focus(has)
        if (
            has == self.open or not has and not self.app.app_focus
        ):  # in a terminal that is not in front it stays as it is
            return
        if has:
            self.fresh = self.at is None
            self.open = True
        else:
            self.shut()
        self.app.draw_panels()

    def run(self, do: Callable[[], object] | str | None, stay: bool | None = False) -> None:
        if isinstance(do, str):
            self.app.run_command(do)
        elif do:
            self.app.call(do, what="dock")
        if not stay:  # after it, so that what you type next is for the agent it goes to
            self.app.type()

    async def act(self, do: Callable[[], object] | str, key: str) -> None:
        """What a key of this row does. If the row goes with that, the next one is chosen."""
        if key == "delete" and not await self.app.again.one():  # it ends one thing, however long you press it
            return
        self.mine = at = self.at
        try:
            if inspect.isawaitable(out := self.app.run_command(do) if isinstance(do, str) else do()):
                await out
            self.app.draw_panels()
        finally:
            if self.mine == at:
                self.mine = None

    def move(self, step: int) -> None:
        i = self.near + step if self.at is not None else self.near - (step < 0)
        if i < 0:
            self.app.type()  # the message box is above
        elif self.rows:
            self.near = min(i, len(self.rows) - 1)
            self.at = self.rows[self.near]["id"]
            self.draw()

    def leap(self, step: int) -> None:
        """To the first row of the next part, or back to that of this one and then of the one before, as from message to message."""
        firsts = [n for n, r in enumerate(self.rows) if not n or r["id"][0] != self.rows[n - 1]["id"][0]]
        here = self.near - (
            step > 0 and self.at is None
        )  # without a chosen row, what stands there now is the next one
        if step > 0:
            to = next((n for n in firsts if n > here), None)
        else:
            to = next((n for n in reversed(firsts) if n < here), -1)
        if to == -1:
            self.app.type()
        elif to is not None:
            self.at, self.near = self.rows[to]["id"], to
            self.draw()

    async def on_key(self, event: Key) -> None:
        if await self.app.late(self, event):
            return
        k, row = event.key, self.row or {}
        keys = row.get("keys", {})
        if k == "backspace" and k not in keys:  # which is called delete on a Mac
            k = "delete"
        before = self.find.words
        if self.find.press(event, self.app.again, bool(self.rows)):
            self.app.draw_panels() if self.find.words != before else self.draw()
        elif k in ("up", "down"):
            self.move(-1 if k == "up" else 1)
        elif k in ("shift+up", "shift+down"):
            self.leap(-1 if k == "shift+up" else 1)
        elif k in ("home", "end") and self.rows:
            self.at = self.rows[0 if k == "home" else -1]["id"]
            self.near = self.rows.index(self.row)  # ty: ignore[invalid-argument-type]
            self.draw()
        elif k == "tab" and (
            rows := [r for r in [*self.rows[self.near + 1 :], *self.rows[: self.near + 1]] if r.get("needs")]
        ):
            self.at, self.near = rows[0]["id"], self.rows.index(rows[0])
            self.draw()
        elif k == "escape":
            self.app.type()
        elif k == "enter":
            self.run(row.get("do"), stay=row.get("stay") or not row)
        elif k in keys or event.character in keys:
            self.run(functools.partial(self.act, (keys.get(k) or keys[event.character])[1], k), stay=True)
        elif k == "question_mark":
            self.app.press(k)
        elif "+" in k or k.startswith("page") or re.fullmatch(r"f\d+", k):
            return  # as everywhere
        event.stop(), event.prevent_default()  # other keys are for the conversation, which you are not in

    def on_paste(self, event: Paste) -> None:
        event.stop(), event.prevent_default()
        self.app.call((self.row or {}).get("paste") or self.app.insert, event.text, what="dock")

    def on_mouse_scroll_up(self, event: textual.events.MouseScrollUp) -> None:
        event.stop(), self.open and self.near and self.move(-1)

    def on_mouse_scroll_down(self, event: textual.events.MouseScrollDown) -> None:
        event.stop(), self.open and self.move(1)

    def on_click(self, event: textual.events.Click) -> None:
        event.stop()
        if event.style.meta.get("@click"):
            return
        at = event.get_content_offset(self)
        seen = [name for name, line, *_ in self.parts if line is not None]
        self.part_ = seen[at.y] if not self.open and at is not None and at.y < len(seen) else None
        n = self.lines[at.y] if self.open and at is not None and at.y < len(self.lines) else None
        row = next((r for r in self.rows if n and r["id"] == n), None)
        if row:
            self.at, self.near = n, self.rows.index(row)
            self.draw()
            self.run(row.get("do"), row.get("stay"))
        elif not self.open:
            self.enter()


class Turn(Vertical):
    if TYPE_CHECKING:
        children: Sequence[Block]
    """A message of the user and everything until the next one."""

    def __init__(self, items: Iterable[BlockInfo] = ()) -> None:
        super().__init__(classes="turn")
        self.items, self.folded = list(items), False
        # its place in app.folds: ("turn", the id of its question, also while that is not loaded)
        self.key: tuple[str, str] | None = None

    def shown(self) -> list[BlockInfo]:
        """The blocks that are visible: all, or in a folded turn the question, the last answer and the notices after it, such as that it failed."""
        if not self.folded:
            return self.items
        last = max((n for n, b in enumerate(self.items) if b["kind"] == "text" and b.get("md")), default=0)
        return [b for n, b in enumerate(self.items) if n in (0, last) or n > last and b["kind"] == "notice"]

    def stale(self) -> bool:
        return [w.data["id"] for w in self.children] != [b["id"] for b in self.shown()]

    async def fill(self) -> None:
        """Bring the widgets in line with shown(); those that stay keep focus and folding."""
        have = {w.data["id"]: w for w in self.children}
        await arrange(self, [have.get(b["id"]) or Block(b) for b in self.shown()], self.children)

    async def on_mount(self) -> None:
        await self.fill()


def column(
    line: str,
    width: int,
    tab: int,
    own: Callable[[str, int, int], int] = _wrapped_document.cell_width_to_column_index,
) -> int:
    """The character at this place of the screen, for clicks, up and down. Textual's own counts each part of a joined emoji as wide as a whole one."""
    if line.isascii():
        return own(line, width, tab)
    for i, _, wide in split_graphemes(line)[0]:
        if (width := width - (tab if line[i] == "\t" else wide)) < 0:
            return i
    return len(line)


_wrapped_document.cell_width_to_column_index = column  # ty: ignore[invalid-assignment]

KILLS = {
    "ctrl+u": False,
    "ctrl+w": False,
    "ctrl+backspace": False,
    "alt+backspace": False,
    "ctrl+k": True,
    "alt+delete": True,
}  # True: what is after the cursor


class Unsent(str):
    """What you wrote and did not send, among the earlier messages."""


class Prompt(TextArea):
    """Enter sends, ctrl+j or shift+enter starts a new line, up and down go through earlier messages at the edges."""

    if TYPE_CHECKING:
        app: LaneApp

    holding = False  # a key waits for what comes, see LaneApp.coming()

    def __init__(self) -> None:
        super().__init__(
            id="prompt",
            soft_wrap=True,
            tab_behavior="focus",
            show_line_numbers=False,
            highlight_cursor_line=False,
            compact=True,
            placeholder=EMPTY,
        )
        self.path: str | None = None  # the agents above this one
        # what stands in the line above the message: that or keys
        self.above: str | Text | None = None
        self.what = EMPTY  # what stands in it while it is empty; draw_panels() adds what is below
        self.cursor_blink = False
        self.past: list[str] = []
        self.at, self.draft, self.again = 0, "", ""
        self.cleared: list[str] = []  # what you cleared since your last message
        self.began: float | None = None  # when you began to write what is there
        self.sign = ""  # the first character of it
        self.given = ""  # what did not come from typing opens no list
        self.keys, self.killed = ("", ""), ""  # the last two keys, and what ctrl+y brings back

    @property
    def row(self) -> int:
        """The line of the screen where the cursor is; a long line of text takes several."""
        return self.wrapped_document.location_to_offset(self.cursor_location).y

    @property
    def looking(self) -> bool:
        """Whether an earlier message is in the box, as it was, or nothing after you deleted it."""
        return self.at < len(self.past) and self.text in ("", self.past[self.at])

    @property
    def own(self) -> str:
        """What you are writing, also while you look at earlier messages. One that you have changed is yours, too."""
        return self.draft if self.looking else self.text

    @property
    def unsent(self) -> list[str]:
        """What else you wrote and did not send."""
        changed = self.at < len(self.past) and not self.looking
        old = [t for i, t in enumerate(self.past) if isinstance(t, Unsent) and not (changed and i == self.at)]
        return [t for t in dict.fromkeys([*old, *self.cleared, self.draft * changed]) if t.strip()]

    def on_text_area_changed(self) -> None:
        self.began = (self.began or time.time()) if self.text else None
        if self.text[:1] != self.sign:  # a question says what comes of it
            self.sign, self.app.stale = self.text[:1], True
        self.app.menu.soon()
        self.app.draw_unread()
        self.app.keep()

    def on_text_area_selection_changed(self) -> None:
        self.app.menu.soon()

    def action_paste(self) -> None:
        self.app.insert(self.app.picture_from_clipboard() or self.app.from_clipboard())

    async def on_paste(self, event: Paste) -> None:
        event.prevent_default(), event.stop()
        await self.app.arrived()
        self.app.insert(event.text)

    def on_click(self, event: textual.events.Click) -> None:
        if event.button == 2:
            self.app.insert(self.app.picked or self.app.clipboard)

    async def _on_key(self, event: Key) -> None:
        self.holding = True
        try:
            await self.app.arrived()
        finally:
            self.holding = False
        if await self.app.late(self, event):
            return
        if event.key in ("backspace", "delete") and self.app.again.elsewhere(self):
            event.prevent_default(), event.stop()
            return
        self.app.alive()  # thousands of keys that wait leave no time for tick()
        self.keys = self.keys[1], event.key
        if event.key in ("enter", "tab"):
            await self.app.menu.whole()
        if self.special(event.key) or event.key.startswith("alt+") and event.is_printable:  # alt+d is no d
            event.prevent_default(), event.stop()
        elif letter(event) and not event.is_printable:
            event.prevent_default(), event.stop()
            self._replace_via_keyboard(event.character, *self.selection)  # ty: ignore[invalid-argument-type]
        elif its := self._bindings.key_to_bindings.get(event.key):
            # at once: on its way up to the App the letters after it would overtake it
            event.prevent_default(), event.stop()
            for b in its:
                if await self.app.run_action(b.action, self):
                    break
        else:
            await super()._on_key(event)

    def beside(self, step: int) -> tuple[int, int]:
        """The place before or after the cursor; an emoji of several characters is one."""
        (row, at), move = (
            self.cursor_location,
            self.navigator.get_location_left if step < 0 else self.navigator.get_location_right,
        )
        line = self.document[row]
        for i, end, wide in () if line.isascii() else split_graphemes(line)[0]:
            if wide == 2 and i < at + (step > 0) and at < end + (step < 0):
                return row, i if step < 0 else end
        return move((row, at))

    def get_cursor_left_location(self) -> tuple[int, int]:
        return self.beside(-1)

    def get_cursor_right_location(self) -> tuple[int, int]:
        return self.beside(1)

    def _delete_via_keyboard(
        self, start: tuple[int, int], end: tuple[int, int]
    ) -> textual.document._document.EditResult | None:
        done, (before, k) = super()._delete_via_keyboard(start, end), self.keys
        if done and done.replaced_text and k in KILLS:  # several in a row belong together, as in a shell
            old = self.killed if before in KILLS else ""
            self.killed = old + done.replaced_text if KILLS[k] else done.replaced_text + old
        return done

    def special(self, k: str) -> bool:
        """Do what a key means here. False if it is a key like any other."""
        if self.app.menu.key(k):
            return True
        mine = k != "left" or not self.text  # the left arrow is a key of its own only in an empty message
        if mine and any(
            x["key"] == k and x["typing"] and not str(x["src"][0]).startswith("lane.") for x in api.keys
        ):  # of a plugin
            return self.app.press(k, typing=True)
        last, dock = self.row == self.wrapped_document.height - 1, self.app.base.query_one(Dock)
        if k in ("enter", "alt+enter"):
            self.submit(later=k == "alt+enter")
        elif k in ("ctrl+j", "shift+enter"):
            self.insert("\n")
        elif k == "tab" and not self.text:
            self.app.pane.step(1)
        elif k == "tab":
            self.app.menu.look(tab=True)
        elif k == "up" and self.row == 0 and self.at == len(self.past) and (names := self.app.waiting):
            self.app.call(self.app.unqueue, names, what="interface")
        elif k == "up" and self.row == 0 and self.past:
            self.look_back(-1)
        elif k == "down" and last and self.at < len(self.past):
            self.look_back(1)
        elif k == "down" and last and dock.rows:
            dock.enter()
        elif k == "question_mark" and not self.text:
            self.app.run_command("/help")
        elif k == "shift+up" and self.row == 0:
            self.app.call(self.app.go_message, -1)
        elif k == "ctrl+d" and not self.text:
            self.app.call(self.app.before_quitting, "ctrl+d")
        elif k == "ctrl+x":
            self.selected_text and self.action_cut()
        elif k == "ctrl+y":
            self.insert(self.killed)
        elif k in ("alt+left", "alt+b"):
            self.action_cursor_word_left()
        elif k in ("alt+right", "alt+f"):
            self.action_cursor_word_right()
        else:
            return mine and self.app.press(k, typing=True)
        return True

    def submit(self, later: bool) -> None:
        text, began = re.sub(r"\A(\s*\n)+", "", self.text).rstrip(), self.began
        text = text if "\n" in text else text.strip()  # the first of several lines keeps its indentation
        if text and time.time() - self.app.gone.get(began, 0) < 2 * SEEN:  # you could not see it yet
            return self.app.notify("the question has gone; enter again sends this as a message")
        if text:
            self.store(text)
            self.cleared.clear()
            self.app.submit(text, later=later, began=began)
        elif not later:
            self.app.now()

    def store(self, text: str) -> None:
        """Put what was in the box into the history. If it was from there, what you were writing before comes back."""
        draft = ""
        if self.at < len(self.past):
            draft, self.past[self.at] = self.draft, str(self.past[self.at])
        self.past.append(text)
        self.at = len(self.past)
        self.put(draft, self.began)

    def clear_away(self) -> None:
        """Arrow up brings it back, and if you leave now it is in the terminal."""
        if not self.looking or isinstance(self.past[self.at], Unsent):
            self.cleared.append(self.text)
        self.store(self.text)

    def aside(self, text: str) -> None:
        """What you did not send becomes the last one that arrow up brings."""
        if text.strip():
            self.past.append(Unsent(text))
        self.at = len(self.past)

    def tuck(self, text: str) -> None:
        """Arrow up brings this next, and what is in the box stays."""
        if text.strip():
            self.past.insert(self.at, Unsent(text))
            self.at += 1

    def come_back(self) -> str:
        """Behind the earlier messages again, before something else comes into the box. Returns what you are writing; if that is a changed
        one of them, what you were writing before stays among them."""
        own, before = self.own, ""
        if self.at < len(self.past) and not self.looking:
            before, self.past[self.at] = self.draft, str(self.past[self.at])
        self.aside(before)
        return own

    def rewrite(self, text: str) -> None:
        """An earlier message comes back to be changed, if there is one. What you were writing is then the last one that arrow up brings."""
        if text or self.own in ("", self.again):
            own = self.come_back()
            if own != self.again:  # one that came back before, and that you left as it was, is not yours
                self.aside(own)
            self.put(text)
            self.again = text

    def look_back(self, step: int) -> None:
        """To the message you sent before this one, or after it; behind the last one is what you were writing."""
        if self.at == len(self.past):
            self.draft = self.text
        elif not self.looking:
            self.past[self.at] = Unsent(self.text)
        self.at = max(0, self.at + step)
        self.put(self.past[self.at] if self.at < len(self.past) else self.draft, self.began)

    def put(self, text: str, began: float | None = None) -> None:
        """Have this text in the box, with the cursor behind it; began: when you began to write it."""
        self.given = text
        self.text, self.began = text, began if text else None
        self.move_cursor(self.document.end)


class Log(VerticalScroll):
    """The conversation. While you are at its end it moves on with what comes."""

    if TYPE_CHECKING:
        app: LaneApp

    def watch_scroll_y(self, old: float, new: float) -> None:  # ty: ignore[lost-keyword-for-regular-parameter]
        super().watch_scroll_y(old, new)
        self.app.asked_above()

    def watch_virtual_size(self) -> None:  # the text has another height now
        self.call_after_refresh(self.app.asked_above)

    def on_resize(self) -> None:  # the list of agents has opened below it, or something beside it
        self.watch_virtual_size()
        self.app.call_after_refresh(self.app.pane.share)

    def anchor(self, anchor: bool = True) -> None:
        """Textual finds the end with the next layout, and what has come while you read may have had its own already."""
        super().anchor(anchor)
        self.refresh(layout=True)

    def _check_anchor(self) -> None:
        if not self.app.below:  # else this is only the end of what is loaded
            super()._check_anchor()


class Asked(Static):
    """Your message to which all belongs that you see, once it is above the window. A click brings you there."""

    if TYPE_CHECKING:
        app: LaneApp

    block: str | None = None

    def on_click(self, event: textual.events.Click) -> None:
        event.stop()
        if b := self.app.blocks[self.app.current].get(self.block):
            self.app.call(self.app.visit, b, True)


class Cell(Still):
    """A panel that is not a widget of its own."""

    def __init__(self, x: textual.visual.VisualType) -> None:
        super().__init__(markup=False)
        self.update(x)

    def update(self, x: textual.visual.VisualType) -> None:
        if isinstance(x, Text):
            self.styles.text_wrap = "nowrap" if x.no_wrap else None  # Textual does not ask the Text
            self.styles.text_overflow = (
                ("ellipsis" if x.overflow == "ellipsis" else "clip") if x.no_wrap else None
            )
        super().update(x)


class Main(Selecting, Screen):
    """The conversation with all that is around it."""

    if TYPE_CHECKING:
        app: LaneApp

    def _watch__select_state(self, state: textual.selection.SelectState | None) -> None:  # ty: ignore[lost-keyword-for-regular-parameter]
        """The line at the top stands for your message: what you select from there on, or up to it, begins with that, not with the whole conversation."""
        line = self.query_one(Asked)
        if (
            state
            and state.end
            and (state.start.content_widget is line) != (state.end.content_widget is line)
            and (w := self.app.widget(line.block))
        ):
            box, at = w.parent, (w, Offset(0, 0))
            if state.start.content_widget is line:
                state = state._replace(
                    start=SelectStart(
                        box, w.region.offset - box.region.offset, box.region.offset, box.scroll_offset, *at
                    )
                )
            else:
                state = state._replace(screen_offset=w.region.offset, end=SelectEnd(box, *at))
        super()._watch__select_state(state)


class LaneApp(ground.Grounded):
    CSS = """
    Screen { background: ansi_default; }
    #log { height: 1fr; scrollbar-size-vertical: 1; scrollbar-gutter: stable; padding: 0 1; }
    .turn, .block, .block > * { height: auto; }
    .shown, .shown Static { height: auto; }
    .block { border-left: blank; padding: 0 0 0 1; }
    #earlier { height: auto; color: $text-muted; display: none; }
    .block:focus { border-left: thick $accent; }
    .user { margin: 1 0; border-left: thick ansi_cyan; background: $surface-lighten-2; }
    #asked { height: 1; padding: 0 1; border-left: thick ansi_cyan; background: $surface-lighten-2; text-style: bold; visibility: hidden; }  /* its row stays, so nothing moves */
    .shown, .text, .say, .file, .notice { margin: 1 0; }
    .diff { margin: 0 0 0 4; }  /* belongs to the call above it */
    .thought { margin: 1 0 0 0; }  /* belongs to what comes next */
    #prompt { height: auto; max-height: 40vh; border: none; border-top: solid $surface-lighten-2; padding: 0 1; background: ansi_default; border-title-align: left; border-title-color: ansi_default; }
    #prompt .text-area--cursor, Input > .input--cursor { color: ansi_default; background: ansi_default; text-style: reverse; }  /* the terminal's colours, swapped */
    #dock { height: auto; padding: 0 1; display: none; }
    #status, #hint { height: auto; max-height: 4; padding: 0 1; }
    #hint { color: $text-muted; display: none; }
    #menu { overlay: screen; offset-y: -100%; width: 100%; height: auto; max-height: 11; display: none; padding: 0 1; background: ansi_default; border: none; border-top: solid $surface-lighten-2; border-title-color: $text-muted; }
    #pane { width: 1fr; height: 1fr; padding: 0 1; display: none; }
    .large #pane { display: block; }
    .large #talk, .large #log { display: none; }
    .tile { height: 1fr; display: none; }
    .tile.large { display: block; }
    .tile.away { display: none; }  /* of an agent that you are not with, as you left it */
    .tile > Rows, .tile > VerticalScroll { height: 1fr; scrollbar-size-vertical: 1; }
    .tile > .head { height: 1; }
    .head > Static { width: 1fr; height: 1; }
    .head > Shut { width: 3; color: $text-muted; text-style: none; }
    .head > Shut:hover { color: $text; text-style: bold; }
    .tile:focus > .head { color: $accent; text-style: bold; }
    .tile > .record { height: auto; max-height: 40%; margin: 1 0 0 0; display: none; }
    #middle { height: 1fr; }
    Screen, Screen * { scrollbar-color: ansi_bright_black; scrollbar-color-hover: ansi_white; scrollbar-color-active: ansi_white; scrollbar-background: ansi_default; scrollbar-background-hover: ansi_default; scrollbar-background-active: ansi_default; }
    #top, #bottom { height: auto; max-height: 20vh; display: none; padding: 0 1; }  /* how high #bottom may be says Pane.share() */
    #pane Static, #top Static, #bottom Static, #status Static { height: auto; }
    ToastRack { dock: top; align: right top; margin: 1 0 0 0; overflow-y: auto; }  /* down along the right edge */
    Pick, Line { align: center middle; background: transparent; }  /* what is behind it stays as it is: Textual would mix it with black, and the colour of a placeholder says which picture it is */
    .dialog { width: 80; max-width: 90%; height: auto; max-height: 80%; border: round $accent; padding: 0 1; background: ansi_default; }
    .dialog .label { height: auto; max-height: 40vh; }
    .dialog .above { dock: top; height: auto; max-height: 50vh; }
    .dialog Choices { height: auto; max-height: 100%; }  /* the room that is left */
    """
    home: Path
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+c", "copy_or_hint", priority=True)
    ]  # Textual's own copies without a word, again and again

    def __init__(
        self,
        socket: str,
        plugins: bool = True,
        beat: int | None = None,
        kept: IO[bytes] | None = None,
        faults: Iterable[dict[str, Any]] = (),
        choose: str | None = None,
        terminal: ground.Ground | None = None,
        driver: builtins.type[ground.Terminal] | None = None,
        window: str | None = None,
        lanes: bool = False,
    ) -> None:
        super().__init__(driver_class=driver)
        self.stand_on(terminal or ground.Ground())
        self.theme = "terminal"
        # as terminals without kitty's protocol send them; Textual itself waits whether more follows, and takes keys that come quickly for others
        for c in set(ascii_letters + digits) - {"O"}:  # with that others begin
            ANSI_SEQUENCES_KEYS.setdefault(  # ty: ignore[missing-attribute]
                f"\x1b{c}", (SimpleNamespace(value=f"alt+{'shift+' * c.isupper()}{c.lower()}"),)
            )
        ANSI_SEQUENCES_KEYS.update(  # ty: ignore[missing-attribute]
            {"\x1b\r": (SimpleNamespace(value="alt+enter"),), "\x1f": (SimpleNamespace(value="ctrl+minus"),)}
        )
        api._App.now = self
        self.socket, self.plugins_on, self.current, self.beat = socket, plugins, "", beat
        self.sessions: dict[str, SessionInfo] = {}
        self.blocks: dict[str, dict[str, BlockInfo]] = {}
        self.values: dict[str, Any] = {}
        self.settings: dict[str, Any] = {}
        self.closing: set[str] = set()  # what you are closing in this window
        self.choose = choose  # lane -r: words to search a conversation with, until you have seen the list
        self.listing = contextlib.ExitStack()  # with lane -r the keys wait in it for that list
        # blocks beside the conversation: {agent: {id: block}}
        self.pinned: dict[str, dict[str, BlockInfo]] = {}
        self.pane = Pane(self)
        self.console.push_theme(
            Theme({"markdown.code": "cyan"})
        )  # code within a sentence; Rich also makes it bold, on black
        self.root = Path.cwd()
        self.home = None  # ty: ignore[invalid-assignment]
        self.client: Client | None = None
        self.lanes = lanes  # whether `lanes` has started this window
        # what stays in the terminal if we are ended while another program has it
        self.lost: bytes | None = None
        # the same for the interface that comes after this one here
        self.window = window or f"window-{uuid.uuid4()}"
        self.quitting = False
        self.stays: Sequence[str] = ()  # the conversations that go on although this was the last window
        self.ended_with = ""  # what has ended as you quit, such as "2 agents and 1 job"
        self.dirty: dict[str, BlockInfo] = {}
        self.plain: dict[str, bool] = {}  # {id of a block: see is_plain()}, where it is not as all others
        self.all_plain = False
        self.asking: dict[str, Request] = {}
        # {agent: (what you were writing to it, since when)}
        self.drafts: dict[str, tuple[str, float | None]] = {}
        self.picked = ""
        self.shown: dict[str, float] = {}  # question → since when you can see it
        # what is wrong with plugins → (the agent that was told, the files it came from)
        self.told: dict[str, tuple[str, set[str]]] = {}
        # when you began to write answers whose question has gone since
        self.gone: dict[float, float] = {}
        self.whole: tuple[str, Vertical] | None = None  # (question, box) that /answer shows
        self.unsigned: list[
            dict[str, str]
        ] = []  # the MCP servers that wait for a sign-in: {"name", "provider"}
        self.start, self.stop = 0, 0  # which blocks are loaded
        self.updated = False  # lane's files are others by now than those that run
        # while lane starts again: how long the file was by then in which it says what it dies of
        self.anew: int | None = None
        self.stale, self.rest = False, 0  # whether panels have changed; until when nothing is drawn
        # blocks you folded or opened, by id, and turns by Turn.key
        self.folds: dict[str | tuple[str, str], bool] = {}
        # where you were reading in the other agents
        self.places: dict[str, tuple[str | None, int]] = {}
        self.came: dict[str, str] = {}  # conversation → the one from which you went there first
        self.left: str | None = (
            None  # the block you were in last, for when you come back from the message box
        )
        # the width of the conversation, where you were reading with it, and the height of that block
        self.spot: tuple[int, tuple[str | None, int], int] = (0, (None, 0), 0)
        self.hidden: set[str] = set()  # the kinds of which you see only what is open; "thinking" is one, too
        # {(path, columns, lines): its number in the terminal}
        self.pictures: dict[tuple[str, int, int], int] | None = {} if images.drawable() else None
        # {number: what to do when the terminal has this picture}, and whether it says so
        self.given: dict[int, Callable[[], object]] = {}
        self.confirms: bool | None = None  # does the terminal say when it has a picture? None: not known yet
        self.open_kinds: dict[str, str] = {}  # {kind: "last" or "all"}
        self.newest: dict[str, str] = {}  # {id: kind} of those open because they were the last
        # what you sent before the interface knew any agent, and while the connection was away
        self.ready = False
        self.early: list[tuple[str, bool, float | None]] = []
        self.unsent: list[tuple[str, dict[str, Any]]] = []
        self.spent = 0.0  # dollars: since lane was started, also in closed conversations and by scripts, and what the open ones had cost before
        # what you have sent, the last one at the end: (text, the agents it went to)
        self.sent: list[tuple[str, list[str]]] = []
        # what is on the screen of it, see draw_unread()
        self.drawn_unread: tuple[list[BlockInfo], str | None, bool] | None = None
        self.kept = Kept(kept)
        self.faults = [*faults]  # what ended the interfaces before this one, see fault() in cli.py
        self.building = asyncio.Lock()  # one change of the list of blocks at a time
        self.awaited: set[asyncio.Future[None]] = set()  # see coming()
        self.started = False  # a worker that has not run yet, see arrived()
        self.going: Widget | None = None  # where reveal() scrolls to
        self.asked: weakref.WeakSet[Key] = weakref.WeakSet()  # the keys that a dialog was given, see on_key()
        # a key for the next model or level waits until the one before it has counted
        self.stepping = asyncio.Lock()
        self.picking: tuple[object, float | None] = (None, None)
        for name in ("defaults", "agents", "history", "settings", "mcp"):
            if f"lane.ui.{name}" not in sys.modules:
                api.live.import_file(f"lane.ui.{name}", str(Path(__file__).parent / f"{name}.py"))

    # -- start -------------------------------------------------------------------------------------------
    def get_default_screen(self) -> Main:
        return Main(id="_default")

    def compose(self) -> Iterator[Widget]:
        yield Vertical(id="top")
        with Horizontal(id="middle"):
            with Vertical(id="talk"):
                yield Asked(id="asked", markup=False)
                with Log(id="log", can_focus=False):
                    yield Static(id="earlier")
                    yield Static(id="unread", classes="block user", markup=False)
            yield Vertical(id="pane")
        yield Vertical(id="bottom")
        yield Static(id="hint", markup=False)
        box = Prompt()
        self.menu = Menu(box)
        yield self.menu
        yield box
        yield Vertical(id="status")
        yield Dock()

    async def on_mount(self) -> None:
        self.log_view.anchor()
        self.query_one(Prompt).focus()
        self.take_up()  # before the first key
        if self.choose is not None:
            self.listing.enter_context(self.coming())
        self.watch(self.base, "focused", self.show_keys, init=False)
        self.app_resume_signal.subscribe(
            self, lambda _: self.refresh()
        )  # after ctrl+z and fg the terminal is empty
        if isinstance(self._driver, LinuxDriver):
            self.raw = termios.tcgetattr(self._driver.fileno)
            signal.signal(signal.SIGCONT, self.go_on)
            for sig in (signal.SIGTERM, signal.SIGHUP):  # somebody ends us, or the terminal is closed
                signal.signal(sig, self.end)
        try:
            self.client = await Client.open(self.socket, "ui", answers=True, window=self.window)
        except OSError:
            return self.ended()
        self.run_worker(self.listen(), exit_on_error=True)
        self.set_interval(0.08, self.flush)
        self.set_interval(1, self.tick)

    async def on_event(self, event: textual.events.Event) -> None:
        if self._exit and isinstance(event, Key | Paste):
            return  # it stays in `kept`
        self.kept.taken(event)
        if isinstance(event, Key) and not event.is_forwarded and isinstance(self.screen, ModalScreen):
            box = self.base.query_one(Prompt)
            if (
                box.holding or box.message_queue_size
            ):  # those before it still wait there; it must not get ahead
                return box._forward_event(event)
            self.asked.add(event)
        await super().on_event(event)

    def go_on(self, *_: object) -> None:
        """The shell lets us go on, after ctrl+z or after somebody else has stopped us. Textual expects only the first, and would read the keys twice."""
        d: LinuxDriver = self._driver  # ty: ignore[invalid-assignment]

        def again() -> None:
            termios.tcsetattr(d.fileno, termios.TCSANOW, self.raw)  # the shell has had it
            d.write("\x1b[?2004h")
            self.refresh(layout=True)

        if d._must_signal_resume or not d._auto_restart:  # it is suspended
            d._sigcont_application()
        else:
            self._loop.call_soon_threadsafe(again)

    def press_z(self) -> textual.worker.Worker | None:
        return self.call(self.sleep) if self.lanes else self.action_suspend_process()

    async def sleep(self) -> None:
        """Back to `lanes`, until it wakes this window. lane is told by the process that watches this one that the window is still here (hold() in cli.py),
        but this is no screen that shows somebody something, nor one for which it has to keep what we do not read."""
        if not self.client:  # it has only just begun
            return
        await self.client.close()  # listen() connects again
        with contextlib.suppress(OSError):
            await self.client.writer.wait_closed()
        self.alive(b"p\n")
        self._driver.write(
            "\x1b[?2026h"
        )  # it draws nothing until `lanes` has drawn, or you would see the shell for a moment
        with self.elsewhere():
            os.killpg(0, signal.SIGSTOP)
        self.alive()

    @contextlib.contextmanager
    def elsewhere(self) -> Generator[None]:
        """Another program has the terminal. If this one is ended meanwhile, what you have not sent stays in the terminal all the same."""
        self.lost = "".join(f"{x}\n" for x in self.unsaid()).encode("utf-8", "replace")
        try:
            with self.suspend():
                yield
        finally:
            self.lost = None

    def end(self, sig: int, _: FrameType | None) -> bool | None:
        if self.lost is None:
            if sig == signal.SIGTERM and self.lanes:  # somebody ends `lanes`
                return self.call_later(self.leave)
            self.save_unsent()
            signal.signal(sig, signal.SIG_DFL)  # as if nobody had asked for it
            return os.kill(os.getpid(), sig)
        self.save_unsent()
        lost, self.lost = self.lost, b""  # the process that watches this one hands the signal on, too
        with contextlib.suppress(OSError):
            os.write(1, lost)
        os._exit(0)

    def lines_left(self, *boxes: str) -> int:
        """The lines that these leave, and before them the message box and what is always there. In a low window each gets what those before it leave:
        the open list, a question, three lines of the conversation, and then the pane."""
        return self.size.height - sum(
            w.outer_size.height
            for w in map(self.base.query_one, ("#prompt", "#status", "#hint", "#top", *boxes))
            if w.display
        )

    def on_resize(self) -> None:
        self.stale = True

    @property
    def base(self) -> Main:
        """The conversation screen, also while a dialog is open."""
        return self.screen_stack[0]  # ty: ignore[invalid-explicit-return]

    @property
    def log_view(self) -> Log:
        return self.base.query_one("#log", Log)

    async def listen(self) -> None:
        while self.client:
            async for m in self.client:
                try:
                    await self.take(m)
                except Exception as e:
                    self.fail("interface", e)
            if self.quitting:
                break
            if not await self.connect():
                break
            for op, fields in self.unsent:
                self.client.send(op, **fields)
            self.unsent = []
            if self.anew is not None:  # its interface may be another one, too
                return self.reload()
        self.ended()

    async def connect(self) -> bool:
        """Connect again: lane hangs up on a client that did not read for long, such as one behind an editor. When it starts again, wait as long as its
        process is there."""
        here = lambda: any(d["socket"] == str(self.socket) for d in client.running())
        while True:
            await asyncio.sleep(0.2)
            with contextlib.suppress(OSError):
                self.client = await Client.open(self.socket, "ui", answers=True, window=self.window)
                return True
            if self.anew is None or not await asyncio.to_thread(here):
                return False

    @property
    def died_of(self) -> Path:
        return self.home / "s" / "supervisor.err"

    def ended(self) -> None:
        if self.quitting and not self.client.ending:
            said = [f"{self.ended_with} ended"] if self.ended_with else []
            if self.stays:
                goes = "goes" if len(self.stays) == 1 else "go"
                said.append(
                    f"{' and '.join(self.stays)} {goes} on here; `lane` returns to it, `lane stop` ends it"
                )
            return self.leave(*said)
        self.save_unsent()
        text = "\n".join(
            [
                *(t for t, *_ in self.early),
                *(x["text"] for op, x in self.unsent if op == "user"),
                *self.writing(),
            ]
        )
        lost = [
            f"\nThe end of the conversation {name} could not be saved: {b['unsaved']}"
            for name, bs in self.blocks.items()
            for b in bs.values()
            if b.get("unsaved")
        ]
        ended = bool(self.client and self.client.ending)
        mine = sum(not s.get("parent") and bool(self.blocks.get(n)) for n, s in self.sessions.items())
        its = f"{mine} conversations" if mine > 1 else "conversation" if mine else "conversations"
        what = (
            "lane has ended"
            + " unexpectedly" * (not ended)
            + f", with {self.ended_with}" * bool(self.ended_with)
        )
        if self.anew is not None:
            said = self.died_of.read_bytes()[self.anew :].decode(errors="replace").strip()
            what = f"lane did not start again: {safe(said.rpartition(chr(10))[2])}"
        if mine or not ended:  # it may have gone before this window knew of any
            what += f"; `lane` goes on with its {its}"
        under = self.lanes and not self.quitting  # not what you have asked for yourself
        if under and self.client and self.client.ending:
            what += ": it was stopped, as with `lane stop`"
        self.exit(
            message=what + "".join(lost) + (f"; {self.wrote}:\n{safe(text)}" if text else ""),
            return_code=client.GONE if under else 0,  # `lanes` then waits until you have read it
        )

    async def take(self, m: Request) -> None:
        op = m["op"]
        for s in m["sessions"] if op == "state" else [m["session"]] if op == "session" else ():
            for old in s.get("was", ()):
                self.renamed(old, s["name"])
        if op == "state":
            self.sessions = {s["name"]: s for s in m["sessions"]}
            here = [self.current] if self.home else []  # it stays on the screen also if it has gone
            old = self.blocks.get(self.current, {})
            self.blocks, self.pinned = ({n: x.get(n, {}) for n in here} for x in (self.blocks, self.pinned))
            for name, bs in m["blocks"].items():
                self.blocks[name] = {b["id"]: {"kind": "", **b} for b in bs if "pane" not in b}
                self.pinned[name] = {b["id"]: b for b in bs if "pane" in b}
            self.values, self.root, self.spent, self.unsigned = (
                m["ui"],
                Path(m["root"]),
                m.get("spent", 0),
                m.get("unsigned", []),
            )
            self.updated, self.asking = m.get("updated"), {a["id"]: a for a in m["asks"]}
            self.take_settings(m["settings"])
            name = (
                self.current
                if here or self.current in self.sessions
                else m.get("last") or next(iter(self.sessions), "main")
            )
            if self.home is None:
                self.current = name  # what you have typed by now is for this one
            self.home = self.root / ".lane"
            self.load_plugins()
            choosing, self.choose = self.choose, None
            if choosing is not None:  # first, so that what you type goes there
                self.run_command(f"/history --all {choosing}")
                self.listing.close()
            box = self.base.query_one(Prompt)
            if all(isinstance(t, Unsent) for t in box.past):
                sent = [t for b in self.blocks.get(name, {}).values() if (t := typed(b))]
                box.past[:0], box.at = sent, box.at + len(sent)
            if here and [*self.blocks[name]][: len(old)] == [
                *old
            ]:  # it has only gone on, so what is on the screen stays there
                for id, b in old.items():
                    if b != (now := self.blocks[name][id]):
                        b.clear(), b.update(now)  # ty: ignore[missing-attribute]
                        self.dirty[id] = b
                self.blocks[name].update(old)
                self.send("shows")
                self.stale = True
                self.asked_now()
            else:
                await self.show_session(name)
            if not (
                here or self.sessions or choosing is not None
            ):  # the last ones have just ended with another window
                self.send("new", name="main")
            if not here:
                self.recover()
            self.forget()
            self.over()
            for x in [x for x in self.faults if not x["file"]]:
                self.faults.remove(x)
                self.say(
                    f"the interface {x['text']}, and has started again"
                    + ("" if self.plugins_on else " without plugins, until /reload")
                )
            self.menu.paths("")  # reads the names of the files, so that the first @ need not wait
            for n in m["notes"]:
                self.notify(n, timeout=10, markup=False)
            self.run_worker(self.catch_up())
        elif op == "session":
            s, self.spent = m["session"], m.get("spent", self.spent)
            old = self.sessions.get(s["name"], {})
            anew = not old and bool(self.blocks.get(s["name"]))
            if not old:  # one that was closed may have had this name
                self.blocks[s["name"]], self.pinned[s["name"]] = {}, {}
            self.sessions[s["name"]] = s
            if anew and s["name"] == self.current:
                await self.show_session(self.current)
            elif not old and len(self.sessions) == 1:  # there is one to go to again
                self.over()
            self.stale = True
        elif op == "settings":
            self.take_settings(m["settings"])
        elif op == "ending" and m.get("again"):
            self.anew = self.died_of.stat().st_size if self.died_of.exists() else 0
            self.notify("lane starts again …", timeout=30)
        elif op == "updated":
            self.updated = self.stale = True
        elif op == "gone":
            self.sessions.pop(m["name"], None)
            self.spent = m.get("spent", self.spent)
            self.values = {k: v for k, v in self.values.items() if not k.startswith(m["name"] + ":")}
            if m["name"] == self.current:
                self.over()  # it stays on the screen until you go elsewhere
            self.forget()
            self.stale = True  # drawn once, however many go together
            self.asking and self.asked_now()
        elif op == "block":
            self.got_block(m["session"], m["block"])
        elif op == "blocks":  # it went back to an earlier place, or is a copy of another one
            self.blocks[m["session"]] = {b["id"]: {"kind": "", **b} for b in m["blocks"] if "pane" not in b}
            self.pinned[m["session"]], self.stale = {b["id"]: b for b in m["blocks"] if "pane" in b}, True
            if m["session"] == self.current:
                self.log_view.anchor()
                await self.show_session(self.current)
        elif op == "delta":
            if m["block"] not in self.blocks.get(m["session"], {}):
                self.got_block(m["session"], {"id": m["block"], "kind": "text", "state": "running"})
            b = self.blocks[m["session"]][m["block"]]
            if m.get("reset"):
                b.update(md="", reasoning="", tool="")
            b.update(note=m.get("note"), again=m.get("again"))
            for k, to in (("text", "md"), ("reasoning", "reasoning"), ("tool", "tool")):
                if k in m:
                    b[to] = (b.get(to) or "") + m[k]
            self.dirty[b["id"]] = b
        elif op == "mcp":
            self.unsigned, self.stale = m["unsigned"], True
        elif op == "notify" and not m.get("unsigned"):  # that stands below the message box
            self.notify(
                m["text"],
                title=m["title"],
                severity="warning" if m.get("urgent") else "information",
                markup=False,
            )
        elif op == "ring":
            self.ring(m["title"], m["text"], m["urgent"])
        elif op == "ask":
            if old := self.asking.get(
                m["id"]
            ):  # how it is now: the next field of a form, or fewer agents that it may be for
                m = {**old, **m, "session": m["session"] or (None if m.get("maybe") else old["session"])}
            if m.get("wrong"):
                m["refused"] = time.time()
            self.asking[m["id"]] = m
            self.asked_now()
        elif op == "asked":
            if a := self.asking.pop(m["id"], None):
                for name in self.whose(a):
                    began = (
                        self.base.query_one(Prompt).began
                        if name == self.current
                        else self.drafts.get(name, ("", None))[1]
                    )
                    if began and self.answers(a, began):
                        self.gone[began] = time.time()
            self.asked_now()
        elif op == "ui.set":
            self.values[f"{m['session']}:{m['name']}"] = m["value"]
            self.stale = True
            if (
                m["name"] in (f"commands:{self.current}", f"words:{self.current}")
                and self.base.query_one(Prompt).text[:1] == "/"
            ):  # you may be typing one
                self.menu.seen = None
                self.menu.soon()
        elif op == "ui.do":
            line = re.sub(r"\A[/\s]+", "", m["command"]).rstrip()
            if m.get("id"):
                self.run_worker(self.run_waiting(m))
            elif re.match(r"\S*", line)[0] in YOURS:
                self.notify(f"{m['session']} wants you to run /{line}")
            elif m["session"] == self.current:  # not the view of another agent
                self.run_command("/" + line)
        elif op == "answer" and m.get("error"):
            self.notify(m["error"], severity="error", markup=False)
        for w in list(api.watchers):
            if w["op"] in (op, "*"):
                self.call(w["do"], m, what=f"on({op!r})")

    def renamed(self, old: str, new: str) -> None:
        """An agent has another name, as lane says from then on with all it says of it. What is kept here for it goes along: what you write to it, where you read."""
        if old not in (self.current, *self.sessions, *self.drafts):  # that is known
            return
        put, move = (
            lambda x: new if x == old else x,
            lambda d: {new if k == old else k: v for k, v in d.items()},
        )
        self.sessions, self.blocks, self.pinned, self.drafts, self.places = map(
            move, (self.sessions, self.blocks, self.pinned, self.drafts, self.places)
        )
        self.came = {put(k): put(v) for k, v in self.came.items()}
        self.values = {re.sub(rf"\A{re.escape(old)}:", f"{new}:", k): v for k, v in self.values.items()}
        self.told = {k: (put(n), files) for k, (n, files) in self.told.items()}
        self.sent = [(text, [*map(put, names)]) for text, names in self.sent]
        for s in self.sessions.values():
            s |= {"name": put(s["name"]), "parent": put(s.get("parent"))}
        for a in self.asking.values():
            a |= {"session": put(a.get("session")), "maybe": [*map(put, a.get("maybe") or ())]}
        self.pane.all, self.pane.since = move(self.pane.all), move(self.pane.since)
        if a := self.pane.asked:
            self.pane.asked = a._replace(agent=put(a.agent))
        for t in self.pane.all.get(new, {}).values():
            t.agent = new
        for w in [w for w in api.watchers if w["op"] == "renamed"]:
            self.call(w["do"], {"op": "renamed", "old": old, "new": new}, what="on('renamed')")
        self.current, self.stale = put(self.current), True
        self.heading()
        self.keep()

    def take_settings(self, new: dict[str, Any]) -> None:
        """A theme that you chose with /theme stays until the setting changes."""
        if (hide := new.get("hideThinkingBlock")) is not self.settings.get("hideThinkingBlock") and hide != (
            "thinking" in self.hidden
        ):
            self.hide_kind("thinking")
        old, self.settings = self.settings.get("theme"), new
        self.retime()
        if (theme := new.get("theme")) in self.available_themes:
            self.theme = theme if theme != old else self.theme
        elif theme and theme != old:
            self.notify(f"settings.json: there is no theme {theme!r}; /theme shows all", severity="warning")

    def clock(self, when: object) -> str:
        """A time as the user wants to read it, with the day if it was not today; "" if it is none."""
        with contextlib.suppress(TypeError, ValueError, OverflowError, OSError, LookupError):
            zone = config.zone(self.settings.get("timestamps"))
            at, now = (datetime.fromtimestamp(x, zone) for x in (when, time.time()))  # ty: ignore[invalid-argument-type]
            return at.strftime("%H:%M" if at.date() == now.date() else "%Y-%m-%d %H:%M")
        return ""

    def retime(self) -> None:
        """After a change of the setting, and at midnight, when the times get their day."""
        for w in self.widgets():
            w.timed()
        for t in self.pane.tiles.values():
            if t.b.get("asof"):
                t.name_it()

    def writing(self) -> list[str]:
        """What you have written and not sent, to any agent; that to the one on screen is the last."""
        box = self.base.query_one(Prompt)
        return [
            t
            for t in (*(t for n, (t, _) in self.drafts.items() if n != self.current), *box.unsent, box.own)
            if t.strip()
        ]

    def keep(self) -> None:
        """Note what you are writing to each agent, since when, and which is on screen."""
        if self.home and self.is_running:  # else it is closing
            self.kept.write(self.noted())

    def noted(self) -> dict[str, Any]:
        """What you are writing to each agent, as Kept and save_unsent() put it down."""
        box = self.base.query_one(Prompt)
        return {
            "current": self.current,
            "drafts": {**self.drafts, self.current: (box.own, box.began)},
            "unsent": box.unsent,
            "shown": self.shown,
        }

    def save_unsent(self) -> None:
        """The terminal is gone, or lane is: put what you have not sent into the project, for the next window, see recover()."""
        if self.home and self.writing():
            with contextlib.suppress(OSError), open_own(self.home / f"unsent-{self.window}.json", "w") as f:
                json.dump(self.noted(), f)

    def recover(self) -> None:
        """Take up what windows that have ended so left behind."""
        box = self.base.query_one(Prompt)
        for path in sorted(self.home.glob("unsent-*.json")):
            with contextlib.suppress(OSError, ValueError, LookupError, TypeError):
                with open_own(path, "r") as f:
                    was = json.load(f)
                path.unlink()
                for name, (text, began) in was["drafts"].items():
                    if not text.strip():
                        continue
                    if name == self.current and not box.text:
                        box.put(text, began)
                    elif name != self.current and name not in self.drafts:
                        self.drafts[name] = text, began
                    else:  # you write something else by now: arrow up brings it
                        box.tuck(text)
                for text in was["unsent"]:
                    box.aside(text)

    def take_up(self) -> None:
        """Go on where the interface before this one failed."""
        if isinstance(was := self.kept.before, dict):
            box, self.current, self.shown = self.base.query_one(Prompt), was["current"], was["shown"]
            self.drafts = {n: (t, began) for n, (t, began) in was["drafts"].items() if t}
            box.put(*self.drafts.pop(self.current, ("", None)))
            for text in was["unsent"]:
                box.aside(text)

    def forget(self) -> None:
        """Drop what is held of conversations that are closed and not on the screen. What you were writing to one you see, and arrow up brings it."""
        for name in {*self.blocks, *self.drafts} - {*self.sessions, self.current}:
            blocks, (text, _) = self.blocks.pop(name, {}), self.drafts.pop(name, ("", None))
            self.pinned.pop(name, None), self.places.pop(name, None)
            for id in set(blocks).difference(*self.blocks.values()):  # a copy has the same ones
                self.folds.pop(id, None), self.folds.pop(("turn", id), None)
                self.newest.pop(id, None), self.dirty.pop(id, None)
            self.came = {to: came for to, came in self.came.items() if name not in (to, came)}
            self.base.query_one(Prompt).tuck(text)
            if text.strip():
                self.notify(f"{name} was closed; you were writing: {text}", timeout=20)

    def bring(self, name: str, text: str, instead: str | None = None) -> None:
        """This comes back to be changed, to the agent it was for, whichever is on the screen by now. instead: in place of that, if you have left
        it as it was; else arrow up brings it."""
        box = self.base.query_one(Prompt)
        there = box.own if name == self.current else self.drafts.get(name, ("", None))[0]
        if instead not in (None, there):
            box.tuck(text)
        elif name == self.current:
            box.rewrite(text)
        elif text or there in ("", box.again):  # as rewrite() does it
            if there not in (box.again, instead):
                box.tuck(there)
            self.drafts[name], box.again = (text, None), text
        self.keep()

    def got_block(self, session: str, b: BlockInfo) -> None:
        if "pane" in b:
            mine, new = self.pinned.setdefault(session, {}), False
            if b.get("closed") is False or b["id"] not in mine:
                new = True
            mine.pop(b["id"], None) if b.get("state") == "gone" else mine.update({b["id"]: b})
            self.stale = True
            if (
                b.get("state") == "gone"
                and (a := self.pane.asked)
                and (a.agent, a.name) == (session, b["pane"])
            ):
                self.pane.asked = None
                if self.pane.large:  # the conversation, which says it, is covered
                    self.notify(f"there is no file or panel {a.name}", severity="error", markup=False)
            if new and b.get("state") != "gone":
                self.pane.shown(b["id"])
            return
        mine = self.blocks.setdefault(session, {})
        old = mine.get(b["id"])
        if old is not None:
            old.clear()  # the same dict, as what is on the screen has it  # ty: ignore[missing-attribute]
            old.update({"kind": "", **b})
            self.dirty[b["id"]] = old
            return
        mine[b["id"]] = {"kind": "", **b}

    def over(self) -> None:
        """What is on screen has gone, closed in another window or with the script that began it: it stays, with what you are writing, until you go elsewhere."""
        if self.sessions and self.current not in self.sessions and self.current not in self.closing:
            self.heading()
            self.notify(f"{self.current} is closed; you see it until you go to another one", timeout=20)

    def before(self, name: str) -> str | None:
        """Where you go from a conversation of yours that ends: to the one that it is a copy of, else to the one from which you came to it. None: there is no other."""
        mine = [n for n, s in self.sessions.items() if s.get("parent") not in self.sessions and n != name]
        made = {s.get("ids", n): n for n, s in self.sessions.items()}
        copied = (made.get(b["id"].rsplit("-", 2)[0]) for b in reversed(self.blocks.get(name, {}).values()))
        return next((n for n in (*copied, self.came.get(name), *mine) if n in mine), None)

    def heading(self) -> None:
        """Above the message box and in it: whom you write to, and where you go from here."""
        box, path = self.base.query_one(Prompt), [self.current]
        while (up := self.sessions.get(path[0], {}).get("parent")) in self.sessions and up not in path:
            path.insert(0, up)
        box.path = (
            " › ".join(f"[@click=app.command('/agents {n}')]{n}[/]" for n in path) if path[1:] else None
        )
        box.what = (
            f"message to {self.current}; ← goes to {path[-2]}"
            if path[1:]
            else EMPTY
            if self.session or not self.sessions
            else f"{self.current} is closed; ← goes to {self.before(self.current)}"
        )
        self.show_keys()

    async def show_session(self, name: str, stay: bool = False) -> None:
        """Look at another agent. What you were writing stays with the agent it was for, and so does the place where you were reading.
        stay: the keys are still for the list below the message box."""
        with self.coming() as there:
            async with self.building:
                box, view = self.base.query_one(Prompt), self.log_view
                if self.reading and (view.scroll_y < view.max_scroll_y or self.below):
                    self.places[self.current] = (
                        self.top() if view.size.width else self.spot[1]
                    )  # a large tile covers it
                if name != self.current:
                    self.came.setdefault(name, self.origin())
                    self.drafts[self.current] = box.come_back(), box.began
                    box.put(*self.drafts.pop(name, ("", None)))
                    self.pane.elsewhere()
                    self.spot = 0, self.places.get(name, (None, 0)), 0
                self.current = name
                there()  # what you type now is for this one
                self.forget()
                self.draw_panels()
                self.send("shows")
                if not stay:
                    self.type()  # not at the end: what follows takes a while, and you may have gone on to the list
                self.heading()
                if self.load_plugins():
                    fresh()
                await view.remove_children("Turn, .shown")
                ids, (block, lines) = list(self.blocks.setdefault(name, {})), self.places.pop(name, (None, 0))
                at = ids.index(block) if block in ids else len(ids)
                await self.load(at - PAGE, at + PAGE, (block, lines) if block in ids else None)
                if block not in ids:
                    view.anchor()
        self.asked_now()

    @property
    def reading(self) -> bool:
        """Whether you have scrolled away from the end."""
        return self.log_view._anchor_released

    @property
    def below(self) -> bool:
        """Whether there are blocks after those that are loaded."""
        return self.stop < len(self.blocks.get(self.current, ()))

    def top(self) -> tuple[str | None, int]:
        """(block, line of it) at the top of the window. If you see the block you are in, it is that one, and the line may be above it."""
        at = self.here()
        w = (
            at
            if at and self.sees(at)
            else next((w for w in self.items() if self.line(w) < w.region.height), None)
        )
        return (w.data["id"], self.line(w)) if w else (None, 0)

    def line(self, w: Block) -> int:
        """Which line of a block is at the top of the window. w.region is where it was before the last scrolling."""
        return self.log_view.scroll_offset.y - w.parent.virtual_region.y - w.virtual_region.y

    def sees(self, w: Block) -> bool:
        return -self.log_view.size.height < self.line(w) < w.region.height

    def away(self, w: Block) -> bool:
        """Have you scrolled away from it? Not if you are only just going there."""
        return w is not self.going and not self.sees(w)

    def asked_above(self) -> None:
        """Keep the first line of your message at the top while you see only what came after it."""
        view, line = self.log_view, self.base.query_one(Asked)
        at = view.scroll_offset.y
        turn = next(
            (t for t in view.query_children(Turn) if t.virtual_region.y <= at < t.virtual_region.bottom), None
        )
        b = turn and turn.key and self.blocks.get(self.current, {}).get(turn.key[1])
        if (
            b and b["kind"] == "user" and turn.children and turn.children[0].data is b
        ):  # else it is not loaded, so it is above
            w = turn.children[0]
            b = b if turn.virtual_region.y + w.virtual_region.bottom <= at else None
        line.block = b["id"] if b and b["kind"] == "user" else None
        line.visible = line.block is not None
        if line.visible:
            lines = (x for x in b.get("text", "").splitlines() if x.strip())
            first = next(lines, "")
            own = (
                next((x for x in lines if x[0] != ">"), first) if first[:1] == ">" else first
            )  # not what you quote
            line.update((f"{b['sender']}: " if b.get("sender") else "") + own)

    def back_to(self, block: str | None, lines: int, tall: int = 0) -> None:
        """tall: how high the block was when this was its line at the top; at another width it is another line."""
        w, view = self.widget(block), self.log_view
        if w:
            view.release_anchor()
            if lines > 0 and tall:
                lines = lines * w.region.height // tall
            y = w.parent.virtual_region.y + w.virtual_region.y
            view.scroll_to(y=y + min(lines, w.region.height - 1), animate=False, immediate=True)

    def widget(self, block: str | None) -> Block | None:
        return next((w for w in self.widgets() if w.data["id"] == block), None) if block else None

    async def load(self, start: int, stop: int, at: tuple[str | None, int] | None = None) -> None:
        """Have just these blocks in the list, each in its place on the screen; the widgets of those that were there stay.
        at: (block, line of it) that is at the top then."""
        blocks, view = list(self.blocks[self.current].values()), self.log_view
        start, stop = max(0, start), min(stop, len(blocks))
        while (
            start and blocks[start]["kind"] == blocks[start - 1]["kind"] == "agent"
        ):  # the first of them may draw them all
            start -= 1
        first = next((n for n in range(start, 0, -1) if blocks[n]["kind"] == "user"), 0)
        if blocks and self.folds.get(("turn", blocks[first]["id"])):
            start = first  # a folded turn shows its question
        self.start, self.stop, groups = start, stop, []
        for b in blocks[start:stop]:
            if b["kind"] == "user" or not groups:
                groups.append([])
            groups[-1].append(b)
        old = {b["id"]: t for t in view.query(Turn) for b in t.items}
        turns = [next((old[b["id"]] for b in g if b["id"] in old), None) or Turn(g) for g in groups]
        for t, g in zip(turns, groups, strict=True):
            t.items, t.key = g, ("turn", (blocks[first] if t is turns[0] else g[0])["id"])
            if not t.parent:
                t.folded = self.folds.get(t.key, False)
        async with self.staying(turns):
            await arrange(
                view, [*turns, self.base.query_one("#unread")], view.query(Turn)
            )  # that stays the last
            for t in turns:
                if t.stale():
                    await t.fill()
        self.draw_unread()
        self.mark()
        await self.drawing()
        if at:
            self.back_to(*at)

    @contextlib.asynccontextmanager
    async def staying(self, turns: Iterable[Turn]) -> AsyncGenerator[None]:
        """While only these turns stay, with what they show: if the block you are in goes, you are in its neighbour then.
        Textual would take you to the message box or into the list of agents."""
        at = self.here()
        if goes := at and at.data["id"] not in {b["id"] for t in turns for b in t.shown()}:
            self.base.set_focus(None)
        yield
        if goes and self.base.focused is None and (all_ := self.items()):
            place = {id: n for n, id in enumerate(self.blocks[self.current])}
            n = place.get(at.data["id"], 0)
            self.base.set_focus(
                min(all_, key=lambda w: abs(place.get(w.data["id"], 0) - n)), scroll_visible=False
            )

    async def drawing(self) -> None:
        """Wait for the next picture."""
        done = asyncio.Event()
        self.call_after_refresh(done.set)
        await done.wait()

    async def more(self, step: int) -> bool:
        """Load blocks above or below, and let as many go at the other end if there are too many. False if there are none.
        At the end of the conversation all that have come are loaded; elsewhere a page, and what you are reading stays where it is.
        Only blocks that can be seen count: hundreds in a folded turn take no room."""
        async with self.building:
            if not (self.start if step < 0 else self.below):
                return False
            ids, seen, at = list(self.blocks[self.current]), [w.data["id"] for w in self.items()], self.top()
            start, stop, follow = self.start, self.stop, not self.reading
            if step < 0:
                start = max(0, start - PAGE)
                now = ids[start : self.start] + seen
                stop = ids.index(now[MOST - PAGE]) if len(now) > MOST else stop
            else:
                stop = len(ids) if follow else stop + PAGE
                now = seen + ids[self.stop : stop]
                start = ids.index(now[PAGE - MOST]) if len(now) > MOST else start
            await self.load(start, stop, None if follow else at)
            return True

    async def visit(self, b: BlockInfo, top: bool = False) -> Block | None:
        """Go to a block, which may have to be loaded first. None if it is not to be seen, or you have gone to another agent meanwhile."""
        self.pane.leave()
        async with self.building:
            n = next((n for n, x in enumerate(self.blocks[self.current].values()) if x is b), None)
            if n is None:
                return
            if not self.start <= n < self.stop:
                await self.load(n - PAGE, n + PAGE)
            turn = next((t for t in self.log_view.query(Turn) if b in t.items), None)
            if turn and self.widget(b["id"]) is None:
                await self.fold_turns([turn], False, b["id"])
            w = self.widget(b["id"])
            if w and w.display:
                self.goto(w)
                if top:
                    self.reveal(w, top=True)
                await self.drawing()
                return w

    async def to_end(self) -> None:
        """To the end of the conversation, and stay there."""
        self.pane.leave()
        self.left = None
        async with self.building:  # what is loaded now would go back to its own place
            self.log_view.anchor()
        await self.more(1)

    def mark(self) -> None:
        w = self.base.query_one("#earlier", Static)
        new = (
            not self.blocks.get(self.current) and not (self.session or {}).get("parent") and not self.unread()
        )
        w.display = bool(self.start or new)
        w.update(f"↑ {self.start} earlier blocks" if self.start else "\n  New here? /tour shows you around.")

    # -- drawing --------------------------------------------------------------------------------------------
    def draw_unread(self) -> None:
        """What you have sent and the agent has not read stands below the conversation until it does."""
        rows, status, writing = (
            self.unread(),
            (self.session or {}).get("status"),
            bool(self.base.query_one(Prompt).text),
        )
        if self.drawn_unread != (new := (rows, status, writing and bool(rows))):
            self.drawn_unread, box, out = new, self.base.query_one("#unread", Static), []
            for b in rows:
                title, body, *_ = self.look(b)
                out += [Text("")] * bool(out) + [
                    drawable(x, self, "render('user')", b["text"]) for x in (title, body) if x is not None
                ]
            box.update(Group(*out))
            box.display = bool(rows)
            self.mark()

    def look(self, b: BlockInfo) -> tuple[Any, Any, bool | None, Any]:
        """(title or None, body, starts folded) from the newest renderer that works."""
        for r in [r for kind in (b["kind"], "*") for r in reversed(api.renderers) if r["kind"] == kind]:
            what = f"render({r['kind']!r})"
            out = self.safely(r["do"], b, what=what)
            if isinstance(out, tuple) and not (
                2 <= len(out) <= 4 and (len(out) == 2 or out[2] is None or isinstance(out[2], bool))
            ):
                self.fail(
                    what,
                    TypeError(f"expected (title, body) or (title, body, folded, preview), got {out!r:.80}"),
                )
            elif out is not None:
                title, body, *more = out if isinstance(out, tuple) else (None, out)
                return title, body, more[0] if more else r["fold"], more[1] if len(more) > 1 else None
        return None, Text(repr(b)), None, None

    def draw_anew(self, text: str) -> None:
        """Draw anew what has this text in it: a plugin can show more of it now."""
        for w in self.widgets():
            if text in self.text_of(w.data):
                w.done.clear()
                self.dirty[w.data["id"]] = w.data
        for id, b in self.pinned.get(self.current, {}).items():
            if text in self.text_of(b):
                self.pinned[self.current][id], self.stale = b.copy(), True

    def flush(self) -> None:
        """Many times a second: show what has changed since the last time."""
        if not self.is_running or time.monotonic() < self.rest or self.selecting():  # not running: closing
            return
        view, dirty, free = self.log_view, self.dirty, not self.building.locked()
        width, (before, spot, tall) = view.size.width, self.spot
        if not width:  # a large tile covers it
            pass
        elif width != before:  # the lines are broken elsewhere
            self.back_to(*spot, tall)
        else:
            spot = self.top() if self.reading else (None, 0)
            tall = w.region.height if (w := self.widget(spot[0])) else 0
        self.spot = width, spot, tall
        fits, at_end = not view.max_scroll_y, view.scroll_target_y >= view.max_scroll_y
        grow = free and self.below and (at_end or not self.reading)
        if self.stale or grow or dirty:
            self.call_after_refresh(self.drawn, time.process_time())
        if self.stale:
            self.stale = False
            self.draw_panels()
            self.draw_unread()
        if grow:
            self.call(self.more, 1, what="interface")
        elif free and self.start and (fits or self.reading and view.scroll_y <= 0):
            self.call(self.more, -1, what="interface")
        elif free and self.reading and not self.below and (fits or at_end and not self.here()):
            view.anchor()  # scrolling lets go of the end, also where there is nothing to scroll
        self.dirty, over = {}, set()
        if not self.reading:  # else what you read would move
            for id in [id for id, kind in self.newest.items() if id != self.last(kind)]:
                del self.newest[id]
                if b := self.blocks.get(self.current, {}).get(id):
                    dirty[id] = b
                    over.add(id)
        if dirty:
            at, still, line, moved = self.here(), self.reading and 0 < width == before, spot[1], False
            for w in self.widgets():
                if w.data["id"] in dirty:
                    if w is at and w.region.bottom <= self.log_view.region.bottom:  # it may grow out of sight
                        self.reveal(w)
                    if w.data["id"] in over:
                        w.folded = None
                    moved |= w.data["id"] != spot[0] and w.region.y < view.region.y  # above what you read
                    old = w.visual
                    w.draw()
                    if (
                        still
                        and w.data["id"] == spot[0]
                        and line > 0
                        and isinstance(old, Lines)
                        and isinstance(w.visual, Lines)
                    ):
                        line = w.visual.now(old, line)
            if still and (moved or line != spot[1]):
                self.call_after_refresh(
                    lambda y=view.scroll_y: view.scroll_y == y and self.back_to(spot[0], line)
                )  # unless you have moved on
            for t in self.log_view.query(Turn):
                if t.folded and t.stale():
                    self.call(self.refill, t, what="interface")

    def selecting(self) -> bool:
        """Whether you select with the mouse: then nothing moves under it. After 3 s without a movement it goes on."""
        now = self.screen._select_state if self.screen._selecting else None
        if now is not self.picking[0]:
            self.picking = now, time.monotonic()
        return bool(now) and time.monotonic() - self.picking[1] < 3  # ty: ignore[unsupported-operator]

    def drawn(self, since: float) -> None:
        """Drawing takes at most a third of the time, so that keys stay quick beside a very long answer or hundreds of agents.
        Only work counts: your editor or ctrl+z may have come between."""
        self.rest = time.monotonic() + 2 * (time.process_time() - since)

    async def refill(self, turn: Turn) -> None:
        async with self.building, self.staying(self.log_view.query(Turn)):
            await turn.fill()

    def draw_panels(self) -> None:
        parts: dict[str, dict[str, Shown | Text | Widget]] = {}
        for what, (name, where, x) in self.latest(
            api.panels, "panel", lambda p: (p["name"], p["where"], p["do"]())
        ):
            if x is not None:
                parts.setdefault(where, {})[name] = drawable(x, self, what)
        self.pane.follow(parts.get("pane", {}))
        for where in ("top", "pane", "bottom", "status"):
            box, new = self.base.query_one("#" + where), [*parts.get(where, {}).values()]
            if where == "pane":
                new = [t for tiles in (*self.pane.all.values(), self.pane.panels) for t in tiles.values()]
            elif where != "status":
                box.display = bool(new)
            olds = list(box.children)
            if len(olds) == len(new) and all(
                p is o or type(o) in (Cell, Aside) and not isinstance(p, Widget)
                for o, p in zip(olds, new, strict=True)
            ):
                for o, p in zip(olds, new, strict=True):
                    if p is not o:
                        o.update(p)  # ty: ignore[missing-attribute]
            else:
                self.call(self.place, box, new, what="panel")
        colour = (
            "ansi_bright_yellow"
            if self.question(self.current)
            else LEVELS.get((self.session or {}).get("thinking"))
        )
        box = self.base.query_one(Dock)
        docks = self.latest(api.docks, "dock", lambda d: box.part(d["name"], d["do"]))
        box.fill([x for _, x in docks if x])
        below, prompt = (
            " and ".join(", ".join(name for name, _, rows, _ in box.parts if rows).rsplit(", ", 1)),
            self.base.query_one(Prompt),
        )
        # the lines around the message show how much the agent thinks, or that it asks you
        line = ("solid", colour or "ansi_bright_black")
        prompt.styles.border_top = line
        status = parts.get("status") and self.base.query_one("#status").display
        prompt.styles.border_bottom = line if status or box.display else None
        self.show_keys()
        alone = (self.session or {}).get(
            "screens", 1
        ) < 2  # else what you write is the one thing that the other window does not have
        says = prompt.what if alone else prompt.what.replace("message", "message (only in this window)", 1)
        s = self.session or {}
        hints = [
            *[("ctrl+l", "model")] * bool(s),
            *[("alt+t", "thinking")] * (len(s.get("levels") or []) > 1),
            *[("esc", "conversation")] * bool(self.pane.large),
            *[("←", "lanes")] * bool(self.lanes and prompt.what == EMPTY),
            *[("ctrl+end", "latest")] * self.reading,
            ("/", "commands"),
            *[("↓", below)] * bool(below),
            ("?", "keys"),
        ]  # with little room the first stay, and the last two
        line = fitted(hints, self.size.width - 6 - cell_len(says), "")
        prompt.placeholder = Content.assemble(says, "   ", Content.from_rich_text(line))
        self.call_after_refresh(self.pane.share)

    async def place(self, box: Widget, parts: Sequence[Shown | Text | Widget]) -> None:
        """Put panels into their box; widgets that are already there stay."""
        async with self.building:
            at = self.focused
            await arrange(
                box,
                [
                    p if isinstance(p, Widget) else Aside(p, markup=False) if box.id == "status" else Cell(p)
                    for p in parts
                ],
                box.children,
            )
            if (
                at
                and not at.is_attached
                and not isinstance(self.focused, Tile)
                and not isinstance(self.screen, ModalScreen)
            ):
                self.type()

    # -- plugins ------------------------------------------------------------------------------------------------
    def safely(self, fn: Callable[..., Any], *args: object, what: str = "", failed: object = None) -> Any:
        try:
            return fn(*args)
        except FAULTS as e:
            self.fail(what, e)
            return failed

    def latest(
        self, every: list[dict[str, Any]], kind: str, draw: Callable[[dict[str, Any]], Any]
    ) -> Iterator[tuple[str, Any]]:
        """(how messages call it, what it gives) for each name; if the newest of a name fails, the one that it has replaced, in the end lane's own."""
        for name in dict.fromkeys(x["name"] for x in every):
            for x in [x for x in reversed(every) if x["name"] == name]:
                out = self.safely(draw, x, what=(what := f"{kind}({name!r})"), failed=FAULTS)
                if out is not FAULTS:
                    yield what, out
                    break

    def say(self, text: str, once: str = "", files: Iterable[str] = ()) -> None:
        """What is wrong with the interface, for the user and the agent; `once` is the short form by which it is known, `files` where it came from."""
        self.told[once or text] = self.current, {*files}
        self.notify(text, severity="error", timeout=10, markup=False)
        if self.client:
            self.send("event", event="ui.error", fields={"text": text, "about": once or text})

    def mended(self, *files: str) -> None:
        """These are others now, or gone: what is still wrong with them is told again, and who has not read yet what was wrong need not."""
        for once, (name, its) in [*self.told.items()]:
            if its & {*files}:
                del self.told[once]
                if self.client and name in self.sessions:
                    self.send("event", session=name, event="ui.mended", fields={"about": once})

    @staticmethod
    def defined(what: str) -> list[tuple[str, int]]:
        """[(file, line)] of the function of a plugin that has this name in a message: what it returned may be wrong, which no traceback knows."""
        names = [
            ("render", "kind", api.renderers),
            ("panel", "name", api.panels),
            ("dock", "name", api.docks),
            ("fence", "lang", api.fences),
            ("key", "key", api.keys),
        ]
        do = {f"{kind}({x[k]!r})": x["do"] for kind, k, every in names for x in every}.get(what)
        code = getattr(inspect.unwrap(do), "__code__", None) if do else None
        return [(code.co_filename, code.co_firstlineno)] if code else []

    @staticmethod
    def calls(e: BaseException) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
        """The (file, line) of each call that led to an error, and of these those in plugins."""
        at = [(f.f_code.co_filename, line) for f, line in traceback.walk_tb(e.__traceback__)]
        if isinstance(e, SyntaxError) and e.filename and e.lineno:
            at.append((e.filename, e.lineno))
        return at, LaneApp.theirs(at)

    @staticmethod
    def theirs(at: list[tuple[str, int]]) -> list[tuple[str, int]]:
        return [x for x in at if x[0].startswith(tuple(d + os.sep for d, own in api.live.roots if own))]

    def fail(self, what: str, e: BaseException, at: tuple[str, int] | None = None) -> None:
        """Tell the user and the agent once; the default is used instead. at: (file, line) in the plugin, if the error does not know it."""
        if not self.is_running:  # closing: what it would draw on is gone
            return
        calls, mine = ([at], [at]) if at else self.calls(e)
        mine = mine or self.theirs(self.defined(what))
        where = "".join(
            f" at {Path(file).name}:{line}" for file, line in (mine or calls)[-1:]
        )  # in the plugin, not in what it calls
        text = f"interface plugin {what} failed{where}: {type(e).__name__}: {e}"
        once = f"{what}{where}: {type(e).__name__}"  # the message may differ each time
        if once not in self.told:
            self.say(text, once, {file for file, _ in mine or calls})
            if self.client and not mine:
                self.send("fault", text="".join(traceback.format_exception(e)))

    def _handle_exception(self, error: Exception) -> None:
        """What Textual cannot go on after, such as an error in a plugin's own widget; `lane` then starts this again without that plugin, and says so."""
        self.safely(self.keep, what="interface")
        lines = "".join(traceback.format_exception(error)).splitlines()
        calls = "".join(f"{x}\n" for x in reversed(lines) if x.startswith('  File "')).encode(
            "ascii", "backslashreplace"
        )
        self.alive(
            f"!{' '.join(f'{type(error).__name__}: {error}'.split())}\n".encode(errors="replace") + calls
        )
        if self.client and not self.calls(error)[1]:
            self.send("fault", text="\n".join(lines))
        super()._handle_exception(error)

    def plugin_dirs(self) -> list[Path]:
        """Those of the user, and in a project that is trusted its own. A skill brings them in its folder ui/."""
        of = lambda *folders: [d for f in folders for d in sorted(Path(f).glob("*/ui")) if d.is_dir()]
        user = self.settings.get("userDir")
        out = of(
            Path(__file__).parent.parent / "skills", *packages.folders(user, "skills")
        ) + packages.folders(user, "ui")
        if self.settings.get("projectPlugins"):
            out += [*of(self.home / "skills"), self.home / "ui", self.folder(self.current) / "ui"]
        return out

    def folder(self, agent: str) -> Path:
        """Where its files are."""
        return self.home / "s" / self.sessions.get(agent, {}).get("folder", "none")  # it may be closed by now

    def load_plugins(self) -> bool:
        """Import plugin files that are new; changed files follow by themselves; other agents' plugins leave."""
        if not self.plugins_on or self.home is None:
            return False
        if (
            not self.settings.get("projectPlugins")
            and any((self.folder(self.current) / "ui").glob("*.py"))
            and (its := f"{self.current}/ui/") not in self.told
        ):
            self.say(
                f"interface plugins in {its} are not loaded: with the sandbox on, or in a project that is not trusted, only ~/.config/lane/ui counts",
                its,
            )
        changed, dirs = False, [os.path.realpath(d) for d in self.plugin_dirs()]
        api.live.packages = packages.roots(self.settings.get("userDir"))
        sys.path[:] = [d for d in sys.path if d in dirs or d not in dict(api.live.roots)]
        for name, u in list(api.live.units.items()):
            if not name.startswith("lane.") and (
                os.path.realpath(os.path.dirname(u.path)) not in dirs or not os.path.exists(u.path)
            ):
                api.live.forget(name)
                changed = True
                os.path.exists(u.path) or self.mended(u.path)
        for d in dirs:
            for f in sorted(Path(d).glob("*.py")) if os.path.isdir(d) else []:
                if f.stem[0] == "_" and f.stem[:2] != "__":
                    self.safely(api.live.alone, f.stem, str(f), what=f.name)
                name = f"lane_ui_{abs(hash(d)) % 10**8}_{f.stem}"
                if name in sys.modules or f.name.startswith(("_", ".")) or not f.is_file():
                    continue
                for x in [x for x in self.faults if x["file"] == str(f)]:
                    self.faults.remove(x)
                    if api.live.leave_out(name, x["files"], x["at"]):
                        self.say(
                            f"interface plugin {f.name} {x['text']}; it is left out until its file changes",
                            files=[str(f)],
                        )
                if api.live.hopeless(name, str(f)):
                    continue
                changed = True
                self.mended(str(f))
                self.alive(b"+" + os.fsencode(f) + b"\n")
                api.live.add_root(d, own=True)  # so that it can import others there
                try:
                    api.live.import_file(name, str(f))
                except FAULTS as e:
                    self.fail(f.name, e)
        return changed

    def alive(self, sign: bytes = b"\n") -> None:
        """Tell the process that watches this one, see Signs in cli.py."""
        if self.beat is not None:
            with contextlib.suppress(OSError):
                os.write(self.beat, sign)

    def tick(self) -> None:
        """Once a second: follow changed plugin files, refresh panels, tell the watcher that we are alive."""
        if not self.is_running:  # closing
            return
        self.alive()
        self.keep()
        if self.plugins_on and self.home is not None:
            changed = self.load_plugins()
            done, failed = api.live.sync()
            self.mended(*(api.live.units[n].path for n in {**done, **failed} if n in api.live.units))
            for name, e in failed.items():
                self.fail(name.split("_", 3)[-1] + ".py", e)
            if changed or done:
                fresh()
                for w in self.widgets():
                    w.done.clear()
                    w.draw()
        self.restyle()
        self.dirty.update(
            {
                b["id"]: b
                for b in self.blocks.get(self.current, {}).values()
                if b.get("note") and b.get("again")
            }
        )  # it counts down
        self.retime()
        self.draw_panels()

    async def on_unmount(self) -> None:
        if self.client:
            await self.client.close()

    def restyle(self) -> None:
        want = [(str(s["css"]), s["at"]) for s in api.styles]
        if want == getattr(self, "_style", []):
            return
        self._style, good = want, ""
        for css, at in want:  # one with a mistake does not take the others with it
            trial = self.stylesheet.copy()
            try:
                trial.add_source(css, read_from=("lane", "trial"), is_default_css=False)
                trial.parse()
                good += css + "\n"
            except Exception as e:
                rules = getattr(
                    getattr(e, "errors", None), "rules", ()
                )  # what Textual found, without its pages of help
                says = "; ".join(
                    f"{Content.from_markup(getattr(m, 'summary', m))}, in {t.value!r}"
                    for r in rules
                    for t, m in r.errors
                )
                self.fail("css", ValueError(says) if says else e, at)
        sheet = self.stylesheet.copy()
        sheet.add_source(good, read_from=("lane", "plugins"), is_default_css=False)
        sheet.parse()
        self.stylesheet = sheet
        self.refresh_css(animate=False)

    # -- used by keys, commands and plugins -------------------------------------------------------------------------
    @property
    def session(self) -> SessionInfo | None:
        return self.sessions.get(self.current)

    @property
    def state(self) -> dict[str, Any]:
        """Values an agent shared with ui.set, of the agent on screen."""
        cut = self.current + ":"
        return {k[len(cut) :]: v for k, v in self.values.items() if k.startswith(cut)}

    @property
    def typing(self) -> bool:
        return isinstance(self.focused, Prompt)

    def send(self, op: str, **fields: object) -> None:
        fields = {"session": self.current, **fields}
        self.unsent.append((op, fields)) if self.client.task.done() else self.client.send(op, **fields)

    async def ask(self, op: str, **fields: object) -> Request:
        """While the connection is made anew it waits for the new one, as send() does."""
        while self.client.task.done() and not (self.quitting or self.client.ending):
            await asyncio.sleep(0.05)
        return await self.client.ask(op, **fields)

    def notify(self, message: str, *, title: str = "", **kw: Any) -> None:
        short = "\n".join(message.split("\n")[:8])[:600]  # a taller one is not shown at all
        super().notify(short + ("" if short == message else " …"), title=title, **{"markup": False, **kw})  # ty: ignore[invalid-argument-type]

    def wake(self, text: object) -> None:
        """Tell the agent on screen, as wake(text) in its own code does."""
        self.send("event", event="ui.wake", fields={"text": str(text)})

    def press(self, name: str, typing: bool = False) -> bool:
        """Run the newest binding of a key. True if there is one."""
        if isinstance(self.screen, ModalScreen):
            return False
        found = [k["do"] for k in reversed(api.keys) if k["key"] == name and (k["typing"] or not typing)]
        if found:
            self.call(*found[:1], what=f"key({name!r})", older=found[1:])
        return bool(found)

    def show_keys(self) -> None:
        """In the line above the message box: what keys do where you are. While you write it is the place of the agents above this one."""
        w, box = self.base.focused, self.base.query_one(Prompt)
        if isinstance(w, Block):
            found = {k["key"]: k for k in api.keys if k["short"]}
            last = [
                found.pop(k) for k in ("question_mark", "escape") if k in found
            ]  # these stay when there is little room
            hints = [
                (SIGNS.get(k["key"], k["key"]), what)
                for k in [*found.values(), *last]
                if (
                    what := self.safely(k["short"], what=f"key({k['key']!r})")
                    if callable(k["short"])
                    else k["short"]
                )
            ]
        elif w is None or isinstance(w, (Prompt, Dock)):  # the list below says it itself
            hints = []
        elif isinstance(w, Tile):
            hints = w.hints()
        else:
            its = lambda x: [(str(k), str(what)) for k, what in x.hints()]
            hints = [
                *(
                    h
                    for x in w.ancestors_with_self
                    if hasattr(x, "hints") and not isinstance(x, Tile)
                    for h in self.safely(its, x, what="hints()", failed=())
                ),
                *([("tab", "next")] if len(self.pane.places()) > 1 else []),
                ("esc", "back"),
            ]
        line = fitted(hints, self.size.width - 4)
        if box.above != (above := line if hints else box.path):  # only then, as it draws the box again
            box.above = above
            box.border_title = Content.assemble(" ", Content.from_rich_text(line), " ") if hints else box.path

    async def on_key(self, event: Key) -> None:
        if isinstance(self.screen, ModalScreen):
            if event.key == "ctrl+z":  # as everywhere
                self.press_z()
            elif event not in self.asked:  # it was on its way here while the key before it opened the dialog
                await self.late(self.base, event)
            return
        if self.focused is None or isinstance(self.focused, (Block, Dock)):
            done = self.press(event.key)
        elif self.typing:  # the message box keeps what you type, so this was on its way when the key before it brought you there
            done = (event.is_printable or event.key == "enter") and await self.late(self, event)
        else:  # a widget in a panel, which did not take this key
            done = {
                "escape": lambda: (
                    self.pane.put_away()
                    if self.pane.large and self.pane.large.has_focus_within
                    else self.type()
                ),
                "tab": lambda: self.pane.step(1),
                "shift+tab": lambda: self.pane.step(-1),
            }.get(event.key)
            done = done() or True if done else self.press(event.key, typing=True)
        if done:
            event.stop(), event.prevent_default()

    async def late(self, w: Widget | LaneApp, event: Key) -> bool:
        """Pass a key on that waited in `w` while the one before it moved the focus. Returns whether it was one."""
        to = self.screen.focused
        if self.screen is not w.screen:  # a dialog is open by now
            to = to or self.screen
        elif to in (None, w):
            return False
        event.stop(), event.prevent_default()
        if not await self._check_bindings(event.key, priority=True):  # those of a dialog
            key = Key(event.key, event.character)
            if isinstance(self.screen, ModalScreen):
                self.asked.add(key)
            to._forward_event(key)
        return True

    @contextlib.contextmanager
    def coming(self) -> Generator[Callable[[], None]]:
        """What takes your next keys is on its way, another agent or a dialog: they wait until the block ends, or what it yields is called."""
        done = asyncio.get_running_loop().create_future()
        self.awaited.add(done)

        def there() -> None:
            self.awaited.discard(done)
            done.done() or done.set_result(None)

        try:
            yield there
        finally:
            there()

    async def arrived(self) -> None:
        """Wait for what coming() has announced."""
        if self.started:  # only then: a pause between keys lets them pass each other on their way to the list
            self.started = False
            await asyncio.sleep(0)  # what the last key has started gets as far as saying so
        while self.awaited:
            await asyncio.wait(self.awaited)
        if (
            isinstance(screen := self.screen, ModalScreen) and screen.focused is None
        ):  # one that has just opened
            while screen is self.screen and not screen.is_mounted:
                await asyncio.sleep(0.01)
            await self.drawing()  # it has its field by then

    def call(
        self,
        fn: Callable[..., object],
        *args: object,
        what: str = "",
        older: Sequence[Callable[..., object]] = (),
    ) -> textual.worker.Worker | None:
        """Run it; if it fails, the one of the `older` that it has replaced, in the end lane's own."""
        self.keep()  # it may hang
        out = self.safely(fn, *args, what=what, failed=FAULTS)
        if out is FAULTS:
            return self.call(older[0], *args, what=what, older=older[1:]) if older else None
        if inspect.isawaitable(out):
            self.started = True
            return self.run_worker(
                self._await(
                    out, what, older and (lambda: self.call(older[0], *args, what=what, older=older[1:]))
                )
            )

    async def _await(
        self,
        coro: Awaitable[object],
        what: str,
        instead: Callable[[], textual.worker.Worker | None] | Sequence[Callable[..., object]] | None = None,
    ) -> None:
        try:
            await coro
        except FAULTS as e:
            last = [f for f, _ in traceback.walk_tb(e.__traceback__)][-1]
            if isinstance(e, RuntimeError) and last.f_code.co_filename.startswith(
                LANE + os.sep
            ):  # the supervisor or a command of lane said no
                self.notify(str(e), severity="error", timeout=8, markup=False)
            else:
                self.fail(what, e)
                if instead and (w := instead()):  # ty: ignore[not-callable]
                    await w.wait()

    async def catch_up(self) -> None:
        """What you sent before the interface was there, one after the other: a message after /new is for the new conversation."""
        while self.early:
            w = self._submit(*self.early[0])
            with contextlib.suppress(WorkerFailed, WorkerCancelled):
                w and await w.wait()
            del self.early[0]
        self.ready = True

    def submit(self, text: str, later: bool = False, began: float | None = None) -> None:
        """What you wrote in the message box, and when you began to."""
        if not self.ready:  # nobody knows yet whom it is for
            return self.early.append((text, later, began))
        self._submit(text, later, began)

    def _submit(self, text: str, later: bool, began: float | None) -> textual.worker.Worker | None:
        """Returns the worker of a command, if it takes one."""
        self.hint("")
        names, rest, one = client.recipients(text, self.sessions, self.origin())
        self.sent.append((rest if names else text, names or [self.current]))
        more = {"later": True} if later else {}
        only = self.to_agents(text)
        if names and not only:
            answered = [self.write(name, rest, later, (began or time.time()) if one else 0) for name in names]
            if answered == [True]:
                self.notify(f"answered {names[0]}")
            elif names != [self.current] or self.stranger(rest):
                asks = [] if one else [n for n in names if self.question(n)]
                had = [n for n in names if self.sessions[n]["status"] == "done"] if len(names) > 1 else []
                self.notify(
                    f"{self.stranger(rest)}sent to {', '.join(names) if len(names) < 6 else f'{len(names)} agents'}"
                    + (
                        f", also to {', '.join(had) if len(had) < 6 else f'{len(had)}'} that had finished"
                        if 0 < len(had) < len(names)
                        else ""
                    )
                    + (f"; {', '.join(asks)} still asks you something" if asks else "")
                )
            return
        command = text[0] == "/" and "/" not in (word := text.split()[0][1:])
        if (
            one and not only and not (command and any(c["name"] == word for c in api.commands))
        ):  # what comes of it stands at the end
            self.call(self.to_end, what="interface")
        if not one:
            self.notify(client.nobody(rest, self.sessions, self.origin()), severity="error")
            self.begin(text)
        elif only:  # it is not for the agent on screen
            self.notify("write your message after the name")
            self.begin(text + " ")
        elif not command and self.session is None and not self.question(self.current):
            self.notify(
                f"{self.current} is closed, so nobody reads this; go to another conversation, or /new opens one",
                severity="error",
            )
            self.begin(text)
        elif (
            re.match(r"/skill\s+\S", text) and "skill" in self.commands()
        ):  # a message; the agent puts the skill in
            self.send("user", text=text, **more)
        elif command:
            return self.run_command(text, later)
        elif text[0] == "!":
            text[1:].strip() and self.send("bash", text=text[1:].strip(), **more)
        elif text[0] == ">" and text[1:2] != " ":  # with a space it is a quote
            code = text.lstrip(">").strip()  # also what you copied with its >>> from a Python session
            code and self.send("python", text=code, **more)
        else:
            self.write(self.current, text, later, began or time.time())
            if len(self.sessions) > 1 and (what := self.stranger(text)):
                self.notify(f"{what}sent to {self.current}")

    def stranger(self, text: str) -> str:
        """`no agent NAME; `, if a message begins with an @ and what is neither an agent nor a file."""
        m = re.match(r"\s*@([\w-]+)[:,]?\s+\S", text)
        return (
            f"no agent {m[1]}; "
            if m and not (Path((self.session or {}).get("root") or self.root) / m[1]).exists()
            else ""
        )

    def origin(self, name: str | None = None) -> str:
        """The conversation of your own that an agent, or the one on screen, belongs to."""
        return client.origin(name or self.current, self.sessions)

    def named(self, word: str) -> list[str] | None:
        """The agents meant by a name, or in this conversation by "all" or #tag; see meant() in lane/client.py."""
        return client.meant(word, self.sessions, self.origin())

    def write(self, name: str, text: str, later: bool = False, began: float = 0) -> bool | None:
        """Write to an agent. If it asks something, and did so before you began to write, this is the answer. Returns whether it was; None if
        it was none that the question takes, and is in the message box again. What lane or an MCP server asks is answered only where it stands."""
        a = self.question(name)
        if a and (a.get("free") or name == self.current) and not later and self.answers(a, began):
            late = began < a.get("refused", 0) + SEEN
            if not late and self.answer(a, text):
                return True
            self.notify(
                "not sent: the answer before it was refused"
                if late
                else f"{self.wants(a)} Alt+Enter sends it to the agent instead, Esc gives no answer.",
                severity="error",
            )
            return self.begin(text)
        self.send("user", session=name, text=text, **({"later": True} if later else {}))
        return False

    def run_command(self, line: str, later: bool = False) -> textual.worker.Worker | None:
        """Run a slash command, or `later`, when the agent on screen has finished. Returns the worker, if it takes one."""
        name, args = re.match(r"/*(\S*)\s?(.*)", line, re.S).groups()
        found = [c["do"] for c in reversed(api.commands) if c["name"] == name]
        if found and not (later and ((self.session or {}).get("status") == "working" or self.unread())):
            return self.call(found[0], args.strip(), what="/" + name, older=found[1:])
        self.send(
            "command", line=line, **({"later": True} if later else {}), **({"window": True} if found else {})
        )

    async def run_waiting(self, m: Request) -> None:
        """A command that you had sent for later is due."""
        elsewhere = m["session"] != self.current
        if not elsewhere and (w := self.run_command(m["command"])):
            with contextlib.suppress(WorkerFailed, WorkerCancelled):
                await w.wait()
        self.send("ran", session=m["session"], id=m["id"], again=elsewhere)

    def hint(self, text: str) -> None:
        h = self.base.query_one("#hint", Static)
        h.update(text)
        h.display = bool(text)

    def commands(self) -> dict[str, str]:
        """{name: what it does}, of the interface and of the agent on screen."""
        return {
            **(self.state.get(f"commands:{self.current}") or {}),
            **{c["name"]: c["help"] for c in api.commands},
        }

    def words(self) -> dict[str, Any]:
        """{command: {word: {"takes", "help"}}}, what can follow a command of the agent on screen: a skill, or a prompt of an MCP server."""
        return {
            k: x
            for k, x in (self.state.get(f"words:{self.current}") or {}).items()
            if not any(c["name"] == k for c in api.commands)
        }

    def to_agents(self, text: str) -> bool:
        """Whether this is nothing but names of agents, so that another one can follow."""
        return all(w[0] == "@" and self.named(w[1:].rstrip(":")) for w in re.findall(r"[^\s,]+", text))

    def known(self) -> dict[str, str]:
        """{name: how it is}, those that have not ended first; then tags and "all"."""
        names = sorted(
            self.sessions, key=lambda n: self.sessions[n]["status"] in ("done", "failed", "stopped")
        )
        tags = dict.fromkeys(f"#{t}" for s in self.sessions.values() for t in s.get("tags") or [])
        return {n: self.sessions[n]["status"] for n in names} | {
            x: "agents" for x in (*tags, "all") if self.named(x)
        }

    def tagged(self, word: str) -> bool:
        """Has an agent of this conversation the tag, whether it has finished or not?"""
        return any(
            word == f"#{t}" and self.origin(n) == self.origin()
            for n, s in self.sessions.items()
            for t in s.get("tags") or []
        )

    def widgets(self) -> list[Block]:
        return [
            w for t in self.log_view.children for w in t.children if isinstance(w, Block)
        ]  # query() is slow, and this is asked often

    def items(self) -> list[Block]:
        return [w for w in self.widgets() if w.display]

    def here(self) -> Block | None:
        w = self.focused
        while w is not None and not isinstance(w, Block):
            w = w.parent
        return w

    def chosen(self) -> Block | None:
        """The block a key is for: the one you are in. If you have scrolled away from it, you are now in the first one that you see."""
        at = self.here()
        if at and self.away(at) and (w := self.widget(self.top()[0])):
            self.base.set_focus(w, scroll_visible=False)
            return w
        return at

    async def go(self, step: int) -> None:
        all_, at = self.items(), self.here()
        if at is not (w := self.chosen()):
            return self.goto(w)  # ty: ignore[invalid-argument-type]
        if all_ and at is all_[0 if step < 0 else -1] and await self.more(step):
            all_ = self.items()
        if all_:
            i = all_.index(at) + step if at in all_ else len(all_) - 1
            if i >= len(all_):
                return await self.go_out()
            self.goto(all_[max(0, i)])

    def goto(self, w: Block) -> None:
        self.log_view.release_anchor()
        w.focus(scroll_visible=False)  # it would scroll once more, at some later time
        self.reveal(w, top=w.size.height > self.log_view.size.height)

    def reveal(self, w: Widget, top: bool = False) -> None:
        """Scroll there with the next picture. Where it is then counts, as what came above it may not have its place yet: Textual would take where it is now."""
        self.going = w

        def go() -> None:
            if w.is_attached:
                w.scroll_visible(animate=False, top=top, immediate=True)
            if self.going is w:
                self.going = None

        self.call_after_refresh(go)

    async def go_message(self, step: int) -> None:
        """To the next message, yours or the last answer to it."""
        blocks, stops = list(self.blocks[self.current].values()), []
        for n, b in enumerate(blocks):
            if b["kind"] == "user":
                stops.append((n, b))
            elif b["kind"] == "text" and b.get("md"):
                stops[-1:] = [*(s for s in stops[-1:] if s[1]["kind"] == "user"), (n, b)]
        here = self.here()
        at, line = (
            (here.data["id"], 0)
            if here and not self.away(here)
            else self.top()
            if here or self.reading
            else (None, 0)
        )  # from where you are, or what you read
        i = next((i for i, b in enumerate(blocks) if b["id"] == at), len(blocks)) + (
            step < 0 < line
        )  # up to the beginning of what you see the rest of
        there = [b for n, b in stops if (n < i if step < 0 else n > i)]
        if there:
            await self.visit(there[-1 if step < 0 else 0], top=True)
        elif step < 0:
            await self.go_first()
        else:
            await self.go_out()

    async def go_first(self) -> None:
        if self.blocks[self.current]:
            await self.visit(next(iter(self.blocks[self.current].values())), top=True)

    async def to_start(self) -> None:
        """To the beginning of the conversation. In the message box you stay there."""
        if self.here():
            return await self.go_first()
        self.pane.leave()
        async with self.building:
            if first := next(iter(self.blocks.get(self.current, ())), None):
                await self.load(0, PAGE, (first, 0))

    async def go_last(self) -> None:
        await self.to_end()
        if self.items():
            self.goto(self.items()[-1])

    async def go_out(self) -> None:
        """Down, past the last message."""
        await self.to_end()
        self.type()

    def begin(self, text: str) -> None:
        """Begin a message or command for the user to go on with."""
        self.type()
        self.base.query_one(Prompt).rewrite(text)

    @property
    def written(self) -> str:
        """What stands in the message box."""
        return self.base.query_one(Prompt).text

    def type(self) -> None:
        """To the message box. The conversation stays where you read it; at its end it goes on with what comes."""
        view, at = self.log_view, self.here()
        end = at and view.scroll_offset.y >= view.max_scroll_y and not self.below
        self.base.set_focus(
            self.base.query_one(Prompt)
        )  # at once: focus() would let the keys that wait go to the old place
        if end:
            view.anchor()
            if self.items()[-1:] == [at]:
                self.left = None  # you come back to what is the last one then

    async def go_in(self) -> None:
        """From the message box into the conversation, to the block you were in if you see it, or to what you see."""
        left = self.widget(self.left)
        if (
            w := left
            if left and left.display and self.sees(left)
            else self.reading and self.widget(self.top()[0])
        ):
            self.log_view.release_anchor()
            w.focus(scroll_visible=False)
        else:
            await self.go_last()

    def fold(self, w: Block | None = None) -> None:
        w = w or self.chosen()
        if w:
            w.folded = self.folds[w.data["id"]] = not w.folded
            w.draw()
            self.show_keys()
            self.call_after_refresh(
                lambda: self.goto(w) if w.size.height > self.log_view.size.height else self.reveal(w)
            )

    def is_plain(self, b: BlockInfo) -> bool:
        """Whether you want this block without pictures: formulas and diagrams as they were written, charts in characters."""
        return self.plain.get(b["id"], self.all_plain)

    def turns(self, w: Block | None) -> bool:
        """Does it look different without pictures?"""
        return w is not None and (
            self.drawn_in(w) is not None
            or w.data["kind"] in ("chart", "curves", "page")
            and self.is_plain(w.data)
            or turns(w.data.get("md") or "")
        )

    def turn_over(self, w: Block | None = None) -> None:
        """Show this block without pictures, or with them again; without one all that there is, also in the pane."""
        if w:
            self.plain[w.data["id"]] = not self.is_plain(w.data)
            w.done.clear()
            self.dirty[w.data["id"]] = w.data
        else:
            self.plain, self.all_plain = {}, not self.all_plain
            self.draw_anew("")

    async def fold_turn(self) -> None:
        at = self.chosen()
        if t := next((t for t in self.log_view.query(Turn) if at in t.children), None):
            async with self.building:
                await self.fold_turns([t], not t.folded)
            if t.children:
                self.goto(t.children[0])
                self.call_after_refresh(self.show_turn, t.key)

    def show_turn(self, key: object) -> None:
        """What has opened below its message may have had no room there."""
        if t := next((t for t in self.log_view.query(Turn) if t.key == key and not t.folded), None):
            t.scroll_visible(
                animate=False, immediate=True, top=t.size.height > self.log_view.size.height, force=True
            )

    @property
    def all_folded(self) -> bool:
        turns = self.log_view.query(Turn)
        return bool(turns) and all(t.folded for t in turns)

    async def fold_all(self, to: bool | None = None) -> None:
        async with self.building:
            turns, here, reading, (at, line) = (
                list(self.log_view.query(Turn)),
                self.here(),
                self.reading,
                self.top(),
            )
            if here and here.data["id"] != next(reversed(self.blocks[self.current]), None):
                reading = True  # what you have chosen stays where it is
            to = not self.all_folded if to is None else to
            for n, b in enumerate(self.blocks[self.current].values()):  # also those that are not loaded
                if not n or b["kind"] == "user":
                    self.folds["turn", b["id"]] = to
            turn = next((t for t in turns if any(b["id"] == at for b in t.items)), None)
            opens = here and turn and turn.folded and not to and turn.items[0]["id"] == at
            await self.fold_turns(turns, to)
            if turn and self.widget(at) is None:
                at, line = turn.items[0]["id"], 0
            if here and not here.is_attached:
                self.widget(at).focus(scroll_visible=False)
            if reading:
                self.back_to(at, line)
            if opens:
                self.call_after_refresh(self.show_turn, turn.key)

    async def fold_turns(self, turns: list[Turn], to: bool, at: str | None = None) -> None:
        """Fold or unfold them. If that would show too many blocks, only those around `at`, or where you are, stay loaded."""
        for t in turns:
            if t.items:
                t.folded = self.folds[t.key] = to  # ty: ignore[invalid-assignment]
        start, stop = self.start, self.stop
        if not to and stop - start > MOST:
            ids, here = list(self.blocks[self.current]), self.here()
            at = at or (here.data["id"] if here else self.top()[0] if self.reading else ids[-1])
            start, stop = ids.index(at) - PAGE, ids.index(at) + PAGE  # ty: ignore[invalid-argument-type]
        await self.load(start, stop)
        self.show_keys()

    def fold_kind(self, kind: str) -> None:
        """Open the last block of a kind, then all of them, then none; "thinking" is a kind here, too. If all are open by themselves, as diffs are, begin with none."""
        there = [w for w in self.widgets() if is_a(w.data, kind)]
        if not there and any(is_a(b, kind) for t in self.log_view.query(Turn) for b in t.items):
            return self.notify("the steps are hidden; /fold none shows them", timeout=2)
        before = self.open_kinds.get(kind, "all" if there and not any(w.folded for w in there) else "")
        how = self.open_kinds[kind] = {"last": "all", "all": ""}.get(before, "last")
        self.redraw(kind, fold=not how)
        self.notify(
            f"{'calls' if kind == 'tool' else kind}: {f'{how} open' if how else 'collapsed'}", timeout=2
        )

    def hide_kind(self, kind: str) -> None:
        """Hide those of a kind that are not open, or show a line of each."""
        self.hidden ^= {kind}
        self.redraw(kind)
        self.notify(
            f"{'calls' if kind == 'tool' else kind}: {'hidden' if kind in self.hidden else 'one line each'}, unless open",
            timeout=2,
        )

    def redraw(self, kind: str, fold: bool = False) -> None:
        """Forget which of a kind you have opened or folded by yourself. fold: fold all that are there now, also those that start open."""
        for id in [b["id"] for blocks in self.blocks.values() for b in blocks.values() if is_a(b, kind)]:
            self.folds.pop(id, None)
            if fold:
                self.folds[id] = True
        before, here, (at, line) = self.items(), self.here(), self.top()
        for w in self.widgets():
            if is_a(w.data, kind):
                w.folded = None
                w.draw()

        def left(w: Block) -> Block | None:
            """The same, or if it is hidden now the next one, or else the one before."""
            i = before.index(w)
            return next((x for x in [*before[i:], *before[:i][::-1]] if x.display), None)

        if here in before and not here.display and left(here):
            left(here).focus(scroll_visible=False)
        if self.reading and at and (top := left(self.widget(at))):  # ty: ignore[invalid-argument-type]
            self.call_after_refresh(self.back_to, top.data["id"], line if top.data["id"] == at else 0)

    def starts(self, kind: str, b: BlockInfo, fold: bool | None) -> bool | None:
        """Whether a block is folded until you fold or open it. fold: what its renderer says."""
        how = self.open_kinds.get(kind)
        if how == "last" and b["id"] == self.last(kind):
            self.newest[b["id"]] = kind
            return False
        return {"last": True, "all": False}.get(how, fold)

    def last(self, kind: str) -> str | None:
        return next(
            (b["id"] for b in reversed(self.blocks.get(self.current, {}).values()) if is_a(b, kind)), None
        )

    def now(self) -> None:
        """The agent is to read at once what waits for its next step."""
        if any(b["state"] == "queued" and not b.get("sender") for b in self.unread()):
            self.send("now")

    def unread(self, name: str | None = None) -> list[BlockInfo]:
        """What an agent, or the one on screen, was sent and has not read yet."""
        return self.sessions.get(name or self.current, {}).get("unread") or []

    @property
    def waiting(self) -> list[str]:
        """The agents that have not read what arrow up takes back: those that your last message went to, else that on screen."""
        text, names = self.sent[-1] if self.sent else ("", [])
        mine = (
            [self.current]
            if any(not b.get("sender") and b.get("window") in (None, self.window) for b in self.unread())
            else []
        )
        return [n for n in names if any(b["text"] == text for b in self.unread(n))] or mine

    async def unqueue(self, names: list[str]) -> object:
        """Take back what these agents were sent last and have not read yet, to change it. A command only into an empty box: with other text it would be another one."""
        to = self.current
        if self.base.query_one(Prompt).text and any(
            self.unread(n)[-1]["text"][:1] in ("/", "!", ">") for n in names if self.unread(n)
        ):
            return self.notify("a command waits; empty the message box to take it back", timeout=3)
        got = {n: a for n in names if (a := await self.ask("unqueue", session=n, last=True))["text"]}
        text, began = (
            "\n".join(dict.fromkeys(a["text"] for a in got.values())),
            min((a["time"] for a in got.values()), default=None),
        )
        self.sent = [x for x in self.sent if not (set(x[1]) <= {*names} and f"\n{x[0]}\n" in f"\n{text}\n")]
        if not text:  # they have read it just now, so it is an earlier message like any other
            box = self.base.query_one(Prompt)
            return to == self.current and box.at == len(box.past) and box.past and box.look_back(-1)
        text = text if names == [to] else f"{' '.join(f'@{n}' for n in got)} {text}"
        if to == self.current:
            box = self.base.query_one(Prompt)
            box.began = min(began, box.began or began)  # what came up since then is not what it answers  # ty: ignore[invalid-argument-type]
            box.move_cursor((0, 0))  # you wrote it before what stands there
            self.insert(text + "\n" * bool(box.text))
            box.move_cursor(box.document.end)
        else:  # you went on to another agent
            own, since = self.drafts.get(to, ("", None))
            self.drafts[to] = text + "\n" * bool(own) + own, min(began, since or began)  # ty: ignore[invalid-argument-type]

    def reload(self) -> None:
        """Start the interface again. What you have typed by now, and while it starts, is for the next one."""
        self.kept.back(self.base.query_one(Prompt))
        self.keep()
        self.exit(return_code=ground.AGAIN)

    def leave(self, *said: str) -> None:
        """Leave the interface; what runs goes on. What you have not sent stays in the terminal."""
        self.exit(message="\n".join([*said, *self.unsaid()]) or None)

    def unsaid(self) -> list[str]:
        text = "\n".join(self.writing())
        return [f"{self.wrote}:\n{safe(text)}"] if text else []

    @property
    def wrote(self) -> str:
        return "you were writing" + (f" in {safe(short(str(self.root)))}" if self.lanes else "")

    async def quit(self) -> None:
        """Leave, and end what no other window has open."""
        if self.quitting or not self.client:  # it takes too long
            return self.leave()
        self.quitting = True
        self.notify("ending what is open here …", timeout=30)
        try:
            r = await self.client.ask("leave")  # then lane hangs up, see ended()
            self.stays, self.ended_with = r.get("stays") or (), self.what_ends(r)
        except RuntimeError:  # it has ended by now, or is an older lane
            self.send("quit")

    @staticmethod
    def what_ends(r: dict[str, Any]) -> str:
        """What ends with this window, as lane has counted it: "2 agents and 1 job"."""
        its = (("agent", r.get("agents")), ("job", r.get("jobs")))
        return " and ".join(f"{n} {x}{'s' * (n != 1)}" for x, n in its if n)

    async def before_quitting(self, key: str) -> None:
        """A second press quits; the first says what that ends."""
        if self.quitting or self.again("quit"):
            return await self.quit()
        what = "quit"
        with contextlib.suppress(RuntimeError, TimeoutError, AttributeError):  # lane is away
            r = await asyncio.wait_for(self.client.ask("leave", dry=True), 1)
            stays = (
                f"; {' and '.join(r['stays'])} {'goes' if len(r['stays']) == 1 else 'go'} on"
                if r.get("stays")
                else ""
            )
            runs = self.what_ends(r)
            if not r["here"]:
                what = f"close this window{f' and end {runs}' * bool(runs)}; this conversation stays open in another one{stays}"
            elif runs or stays:
                what = (
                    f"quit{f' and end {runs}' * bool(runs)}{stays}"
                    + f"; /detach keeps {'it' if r['agents'] + r['jobs'] == 1 else 'them'} running"
                    * bool(runs)
                )
        if not self.quitting:
            self.notify(f"{key} again to {what}", timeout=3)

    def action_quit(self) -> None:  # ty: ignore[incompatible-method-override]
        """Textual's ctrl+q would leave without a word."""

    @staticmethod
    def text_of(b: BlockInfo) -> str:
        a = b["args"] if isinstance(b.get("args"), dict) else {}
        out = b.get("output")
        if isinstance(out, str) and ("\x1b" in out or "\r" in out):
            b = {**b, "output": settled(ESCAPE.sub("", out))}
        return "\n".join(
            str(x)
            for x in (
                b.get("md") or b.get("reasoning"),
                b.get("text"),
                b.get("code") if b["kind"] == "file" else None,
                b.get("diff"),
                a.get("code") or a.get("script"),
                b.get("output"),
            )
            if x
        )

    @staticmethod
    def drawn_in(w: Widget | None) -> Any:
        """The widget that a plugin has put into a block or a tile, if it has something of its own to copy, quote or open."""
        its = (
            [getattr(w, "live", None), *w.query("*")] if w else []
        )  # a tile may not have been on the screen yet
        return next((x for x in its if hasattr(x, "picture")), None)

    def words_of(self, w: Block | Tile, quote: bool = False) -> str:
        """What is copied or quoted of a block or a tile: what you see of it, if what draws it knows that."""
        return (
            self.drawn_in(w).words(quote)
            if self.drawn_in(w)
            else self.text_of(getattr(w, "data", None) or w.b)
        )

    def picture_of(self, w: Block | Tile | None) -> Callable[[], Any] | None:
        """A function that gives the PNG of a block or a tile, None if there is no picture in it."""
        b = getattr(w, "data", None) or getattr(w, "b", None) or {}
        if live := self.drawn_in(w):
            return live.picture
        return (
            (lambda: Path(b["path"]).read_bytes()) if b.get("kind") == "picture" and b.get("width") else None
        )

    def copy(self) -> None:
        w = self.chosen()
        if w and (text := self.words_of(w)):
            self.copy_to_clipboard(text, "copied")

    def said(self, name: str) -> str:
        """The last answer of an agent, as it was written."""
        blocks = reversed(self.blocks.get(name, {}).values())
        return next((b["md"] for b in blocks if b["kind"] == "text" and b.get("md")), "")

    def copy_answer(self, name: str) -> None:
        if text := self.said(name):
            self.copy_to_clipboard(text, "copied the last answer")

    def _display(self, screen: Screen, renderable: rich.console.RenderableType | None) -> None:
        if isinstance(self._driver, ground.Terminal) and renderable is not None:
            if isinstance(renderable, ChopsUpdate):
                renderable = ground.Changes(renderable, self._driver.there)
            else:  # all of the screen
                self._driver.there.clear()
        super()._display(screen, renderable)

    def to_terminal(self, codes: str) -> None:
        """Past the screen, straight to the terminal."""
        if self._driver:
            self._driver.write(codes)

    def on_given(self, event: ground.Given) -> None:
        self.confirms = True
        images.given(self, event.number)

    # -- the clipboard ----------------------------------------------------------------------------
    def on_text_selected(self, event: textual.events.TextSelected | None) -> None:
        """What you select with the mouse is copied when you let go."""
        text = re.sub(
            f"(?:{images.HOLDER}...)+\n?", "", self.screen.get_selected_text() or ""
        )  # a picture is no text
        if text.strip():
            self.picked = text
            if self.settings.get("copyOnSelect", True):
                self.copy_to_clipboard(text, "copied; alt+q quotes it")

    def on_mouse_down(self, event: textual.events.MouseDown) -> None:
        if event.button == 1:  # nothing is selected any more
            self.picked = ""

    def copy_to_clipboard(self, text: str, say: str = "") -> None:
        """To the terminal (which also works over ssh and in herdr), to tmux, which by itself does not pass that on, and to the desktop
        for terminals that do not take it. say: what you are told then."""
        text = clean(text)  # where you paste it, it must give no orders either
        tool = self.clipboard_tool()
        if not tool and "HERDR_ENV" in os.environ and len(text.encode()) > HERDR:
            f = self.home / "copied.txt"
            with open_own(f, "w") as out:
                out.write(text)
            self.notify(
                f"it is too long for the clipboard of herdr; you have copied the name of a file with it: {f}",
                timeout=10,
            )
            text = str(f)
        super().copy_to_clipboard(text)
        tmux = "TMUX" in os.environ and not self.is_headless and ["tmux", "load-buffer", "-w", "-"]
        for cmd in filter(None, (tmux, tool and tool[0])):
            with contextlib.suppress(OSError):
                p = subprocess.Popen(  # ty: ignore[no-matching-overload]
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                p.stdin.write(text.encode())  # ty: ignore[no-matching-overload]
                p.stdin.close()
        if say:
            self.notify(say, timeout=2)

    async def copy_picture(self, get: Callable[[], Any] | None) -> None:
        """Y: into the clipboard as a picture; where that takes none, into a file whose path is copied."""
        if not get:
            return self.notify("there is no picture here", timeout=2)
        here = self.current  # the picture is of this one, whatever is on screen when it has come
        data = get()
        if not (data := await data if inspect.isawaitable(data) else data):
            return self.notify("the picture did not come", severity="error")
        if (tool := self.clipboard_tool()) and tool[0][0] != "pbcopy":
            p = await asyncio.create_subprocess_exec(
                *tool[0],
                *PNG,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            p.stdin.write(data)
            p.stdin.close()
        elif self.pictures is not None and (
            "KITTY_WINDOW_ID" in os.environ or os.environ.get("TERM") == "xterm-kitty"
        ):  # its clipboard takes pictures, also over ssh
            send = lambda meta, x=b"": self.to_terminal(
                f"\x1b]5522;type={meta}{';' * bool(x)}{base64.b64encode(x).decode()}\x1b\\"
            )
            send("write")
            for i in range(0, len(data), 4096):
                send(f"wdata:mime={base64.b64encode(b'image/png').decode()}", data[i : i + 4096])
            send("wdata")
        else:
            self.copy_to_clipboard(str(f := self.picture_file(here, data)))
            return self.notify(f"the clipboard here takes no pictures; copied its path: {f}", timeout=8)
        self.notify("copied the picture", timeout=2)

    def picture_file(self, agent: str, data: bytes) -> Path:
        """This PNG as a file of a conversation."""
        f = self.folder(agent) / "images"
        f.mkdir(exist_ok=True)  # the folder of the conversation is there, or the project is gone
        f /= f"{hashlib.sha256(data).hexdigest()[:16]}.png"
        with open_own(f, "wb") as out:
            out.write(data)
        return f

    def clipboard_tool(self) -> tuple[list[str], list[str]] | None:
        """(command to copy, command to paste) of this desktop, or None, as over ssh, where it is another one."""
        if self.is_headless or "SSH_CONNECTION" in os.environ:
            return None
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            return ["wl-copy"], ["wl-paste", "-n"]
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            return ["xclip", "-selection", "clipboard"], ["xclip", "-selection", "clipboard", "-o"]
        if sys.platform == "darwin":
            return ["pbcopy"], ["pbpaste"]

    def picture_from_clipboard(self) -> str:
        """A screenshot in the clipboard becomes a file of this conversation; returns how a message names it, "" if there is none."""
        tool = self.clipboard_tool()
        if not tool or tool[0][0] == "pbcopy":
            return ""
        kinds = ["-l"] if tool[0][0] == "wl-copy" else ["-t", "TARGETS"]
        try:
            there = subprocess.run([*tool[1], *kinds], capture_output=True, timeout=1).stdout.split()
            if b"image/png" not in there or {b"UTF8_STRING", b"text/plain"} & {
                *there
            }:  # a spreadsheet offers both and means the text
                return ""
            data = subprocess.run([*tool[1], *PNG], capture_output=True, timeout=5).stdout
            f = self.picture_file(self.current, data)
        except (OSError, subprocess.SubprocessError) as e:
            self.notify(f"the picture could not be pasted: {e}", severity="error")
            return ""
        return f"@{os.path.relpath(f, (self.session or {}).get('root') or self.root)} "  # the agent may work in another folder

    def from_clipboard(self) -> str:
        tool = self.clipboard_tool()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            if tool:
                r = subprocess.run(tool[1], capture_output=True, timeout=1)
                if r.returncode == 0:
                    return (
                        "" if b"\0" in r.stdout else r.stdout.decode("utf-8", "replace")
                    )  # a picture is no text
        if not self.clipboard and not tool:
            self.notify(
                "lane cannot read the clipboard here; paste with the key of your terminal, such as ctrl+shift+v"
            )
        return self.clipboard

    def signed(self, text: str) -> bool:
        """If this is the address that a sign-in waits for, it goes there. Returns whether it is."""
        to = text.strip().removeprefix("http://")
        a = next(
            (
                a
                for a in self.asking.values()
                if a.get("sign")
                and a["sign"]["back"]
                and to.split("?")[0] == a["sign"]["back"].removeprefix("http://")
            ),
            None,
        )
        if a:
            self.reply(a, f"http://{to}")
        return bool(a)

    def insert(self, text: str) -> None:
        """Put text into the message you are writing, wherever the cursor of the conversation is."""
        if not self.signed(text) and (text := clean(text)):
            box = self.base.query_one(Prompt)
            box.move_cursor(box.replace(text, *box.selection, maintain_selection_offset=False).end_location)
            box.given = box.text
            self.type()

    def on_paste(self, event: Paste) -> None:
        if not self.typing and not isinstance(self.screen, ModalScreen):  # nobody else took it
            self.insert(event.text)

    def quote(self, w: Block | None = None) -> None:
        """Quote what is selected, or else a whole block, in the message you are writing."""
        w = w or self.chosen()
        text = (
            self.picked or self.screen.get_selected_text() or (self.words_of(w, quote=True) if w else "")
        )  # at another width the screen has other words there
        if text.strip():
            self.cite(text)
            self.picked = ""
            self.screen.clear_selection()
        else:
            self.notify("nothing is selected", timeout=2)

    def cite(self, text: str) -> None:
        """Put a text into the message you are writing, as a quote."""
        box = self.base.query_one(Prompt)
        before = (
            ""
            if not box.text[: box.document.get_index_from_location(box.cursor_location)].rstrip(" ")  # ty: ignore[missing-attribute]
            or box.cursor_location[1] == 0
            else "\n"
        )
        text = re.sub(r"\A(\s*\n)+", "", text).rstrip("\n")  # a ">" alone in the first line would begin code
        self.insert(before + "\n".join(f"> {x}".rstrip() for x in text.split("\n")) + "\n\n")

    def action_copy_or_hint(self) -> None:
        picked = getattr(self.focused, "selected_text", "") or self.screen.get_selected_text()
        if picked:
            self.copy_to_clipboard(picked, "copied")
            self.screen.clear_selection()
        elif isinstance(self.screen, ModalScreen):
            raise SkipAction  # it has a ctrl+c of its own
        elif (box := self.base.query_one(Prompt)).text:
            box.clear_away()
        else:
            self.call(self.before_quitting, "ctrl+c")

    def editor(self, *args: str) -> bool | None:
        """Your editor, in place of the interface. True if it ended well."""
        try:
            cmd = argv(
                (self.settings.get("externalEditor") or "").strip()
                or os.environ.get("VISUAL")
                or os.environ.get("EDITOR")
                or "vi"
            )
        except ValueError as e:
            return self.notify(
                f"cannot read externalEditor in the settings, or $VISUAL or $EDITOR: {e}", severity="error"
            )
        self.alive(b"p\n")  # we are silent while the editor runs
        wrong: OSError | None = None
        try:
            with self.elsewhere():
                try:
                    return subprocess.run([*cmd, *args], check=False).returncode == 0
                except OSError as e:  # must not leave this block: we would stay suspended
                    wrong = e
            self.notify(
                f"cannot start your editor {cmd[0]}: {wrong.strerror}; $EDITOR or externalEditor in the settings names another",
                severity="error",
            )
        finally:
            self.alive()

    def open_block(self) -> bool | None:
        w = self.chosen()
        if not w:
            return
        b, root = w.data, Path((self.session or {}).get("root") or self.root)
        if b["kind"] == "file" and (root / b["path"]).exists():
            return self.editor(f"+{b.get('line') or 1}", str(root / b["path"]))
        with tempfile.NamedTemporaryFile(
            "w", suffix=".diff" if b["kind"] == "diff" else ".md", delete=False
        ) as f:
            f.write(self.text_of(b))
        self.editor(f.name)
        os.unlink(f.name)

    def edit_prompt(self) -> None:
        box = self.base.query_one(Prompt)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(box.text)
        if self.editor(f.name):
            box.history.checkpoint()  # ctrl+- brings back all of what you had
            box.replace(
                clean(Path(f.name).read_text(errors="replace")).rstrip("\n"), (0, 0), box.document.end
            )
            box.move_cursor(box.document.end)
            box.given = box.text
        os.unlink(f.name)

    def show(self, renderable: object, title: str = "") -> Vertical:
        """Show something in the conversation that only you see."""
        x = drawable(renderable, self, title)
        w = x if isinstance(x, Widget) else Page(x, markup=False)
        box = Vertical(Static(Text(title, "bold")), w, classes="shown say")
        self.run_worker(self._show(box))
        return box

    async def _show(self, box: Vertical) -> None:
        await self.to_end()
        await self.log_view.mount(box)
        self.log_view.anchor()

        def begin() -> None:
            if box.outer_size.height > self.log_view.size.height:  # read it from its beginning
                self.log_view.release_anchor()
                self.reveal(box, top=True)

        self.call_after_refresh(begin)

    async def pick(
        self,
        title: str,
        rows: Iterable[tuple[int | str, str]],
        now: int | str | None = None,
        search: bool = True,
    ) -> int | str | None:
        """The value of one of these [(value, label)]; now: that of the one to begin with."""
        return await self._screen(Pick(title, rows, now, search))

    async def prompt(self, title: str, password: bool = False) -> str | None:
        return await self._screen(Line(title, password))

    async def _screen(self, screen: Line | Pick) -> Any:
        """Dialogs open one after the other."""
        while any(isinstance(s, Pick | Line) for s in self.screen_stack):
            await asyncio.sleep(0.05)
        done = asyncio.get_running_loop().create_future()
        self.push_screen(screen, lambda r: done.done() or done.set_result(r))  # ty: ignore[no-matching-overload]
        return await done

    # -- questions: they stand above the message box and never take your keys
    def whose(self, a: Request) -> list[str]:
        """The agents that a question is from, or may be from; it stands in the conversation of each."""
        return [n for n in (a.get("session"), *a.get("maybe", ())) if n == self.current or n in self.sessions]  # ty: ignore[invalid-explicit-return]

    def question(self, name: str, sign: bool = False) -> Request | None:
        """The oldest open question that stands in the conversation of an agent; sign: also one of a sign-in, which stands below the message box."""
        there = (a for a in self.asking.values() if name in self.whose(a))
        return next((a for a in there if sign or not a.get("sign")), None)

    def asked_now(self) -> None:
        """Questions have come or gone: remember since when each can be seen. One that belongs to no conversation stands from now on in the one on screen."""
        for a in self.asking.values():
            if not a.get("sign") and not self.whose(a):
                a["session"] = self.current
                self.shown.pop(a["id"], None)
        self.shown = {id: t for id, t in self.shown.items() if id in self.asking}
        for name in {n for a in self.asking.values() for n in self.whose(a)}:
            if a := self.question(name):
                self.shown.setdefault(a["id"], time.time())
        if self.whole and self.whole[0] != (self.question(self.current) or {}).get("question"):
            self.close_whole()
        self.draw_panels()

    def show_whole(self, a: Request) -> None:
        """All of a question in the conversation, until it has an answer or you press Escape."""
        self.whole and self.close_whole()
        self.whole = (
            a["question"],
            self.show(
                Text(
                    "\n".join(
                        [
                            a["question"],
                            "",
                            *(f"{i + 1}  " * numbered(a) + o for i, o in enumerate(a.get("options") or [])),
                        ]
                    )
                ),
                "question",
            ),
        )

    def close_whole(self) -> None:
        (_, box), self.whole = self.whole, None  # ty: ignore[not-iterable]
        box.display = False  # it may not be there yet
        if box.is_attached:
            box.remove()

    def answers(self, a: Request, began: float) -> bool:
        """Whether something you began to write then is meant for this question."""
        return self.shown.get(a["id"], began) + SEEN < began

    def answer(self, a: Request, text: str) -> bool:
        """False if it is no answer to this, see choice()."""
        if (answer := choice(a, text)) is None:
            return False
        self.reply(a, answer)
        return True

    def wants(self, a: Request) -> str:
        n = len(a["options"])
        return (
            "Answer with "
            + (f"a number from 1 to {n}, or with " if numbered(a) else "")
            + "the words of a choice."
        )

    def reply(self, a: Request, answer: str | None) -> None:
        """None: no answer. A form stays, as its next field may follow."""
        if a["id"] in self.asking:
            if answer is None or "field" not in a:
                del self.asking[a["id"]]
            a["do"](answer) if "do" in a else self.call(self.give, a, answer)
            self.asked_now()

    async def give(self, a: Request, answer: str | None) -> None:
        """Send an answer. If somebody else was faster, what you wrote is in the message box again."""
        try:
            await self.ask("answer", id=a["id"], answer=answer)
        except RuntimeError as e:
            self.notify(str(e), severity="error")
            if answer and answer not in (a.get("options") or ()) and not self.base.query_one(Prompt).text:
                self.begin(answer)

    def ring(self, title: str, text: str, urgent: bool | None = False) -> None:
        """Something for you: if the terminal is not in front, the desktop says so."""
        if not self.app_focus:
            desktop.send(f"{title} · {self.root.name}", text, urgent, self.to_terminal)

    def action_open_pane(self, id: str) -> None:
        """A click on its name."""
        if t := self.pane.tiles.get(id):
            self.pane.open_tile(t)

    def action_command(self, line: str) -> None:
        """What a link() runs."""
        self.run_command(line)


def main() -> NoReturn:
    """python -m lane.ui.app SOCKET [--plain] [--lanes] [--beat FD] [--kept FD] [--faults JSON]"""
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("socket")
    p.add_argument("--plain", action="store_true")
    p.add_argument("--lanes", action="store_true")
    p.add_argument("--choose")
    p.add_argument("--beat", type=int)
    p.add_argument("--kept", type=int)
    p.add_argument("--faults", type=json.loads, default=[])
    a = p.parse_args()
    for name in (
        "COLUMNS",
        "LINES",
    ):  # exported by a shell they would stand for the size of the window, also after it has changed
        os.environ.pop(name, None)
    text, back, typed, palette = ground.ask()
    app = LaneApp(
        a.socket,
        not a.plain,
        a.beat,
        a.kept and open(a.kept, "r+b", buffering=0),
        a.faults,
        a.choose,
        ground.Ground(text, back, palette),
        ground.driver(typed),
        f"window-{os.getppid()}",
        a.lanes,
    )
    if a.beat is not None:
        faulthandler.register(signal.SIGUSR1, a.beat, all_threads=False)
    app.run()
    sys.exit(app.return_code or 0)


if __name__ == "__main__":
    main()
