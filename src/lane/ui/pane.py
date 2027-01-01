"""The pane beside the conversation: what an agent shows under a name stays there and follows. One tile each, reached with ctrl+down."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.cells import cell_len, set_cell_size
from rich.console import Console, ConsoleOptions
from rich.table import Table as Lines
from rich.text import Text
from textual import events
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.scalar import Scalar
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static

from lane.core.box import open_own

from ..core.wire import BlockInfo
from ..live.tables import damaged
from . import api
from .choices import Choices, cut, letter
from .code import grid
from .find import Texts, marks
from .images import Picture
from .lines import Lines as Drawn
from .lines import Page, flat

if TYPE_CHECKING:
    from lane.ui.app import LaneApp

GAP = 2
PLOT = 14  # rows of a chart, at least, unless the pane is lower
LEAST = 10  # rows of a log or a table that is longer, however many there are
Loaded = tuple[list[list[Any]], list[bool], Texts]  # what prepared() makes of the rows of a table


def words(x: object) -> str:
    """A cell as text on one line."""
    if isinstance(x, float):
        return f"{x:,.4g}" if abs(x) < 9999.5 else f"{x:,.0f}"
    return "" if x is None else " ".join(str(x).split())


def number(x: Any) -> float | None:
    """What a cell counts, None if it is no number. In a text, such as 3.10 from a CSV file, it stays as it was written."""
    try:
        return float(x) if type(x) in (int, float, str) else None
    except (ValueError, OverflowError):
        return None


def numeric(rows: Sequence[Sequence[object]], i: int) -> bool:
    """Are there only numbers in this column?"""
    given = [r[i] for r in rows if r[i] not in (None, "")]
    return bool(given) and all(number(x) is not None for x in given)


def fit(text: str, width: int, right: bool = False) -> str:
    """Exactly so wide on the screen, where some characters take two columns."""
    n = cell_len(text)
    return (
        set_cell_size(text, width - 1) + "…"
        if n > width
        else " " * (width - n) + text
        if right
        else text + " " * (width - n)
    )


def widths(columns: Sequence[str], rows: Sequence[Sequence[object]], room: int) -> list[int]:
    """How wide each column is: as wide as its cells, or if there is no room for that, the widest give way first."""
    want = [
        max([cell_len(c) + 1, *(cell_len(words(r[i])[:500]) for r in rows)]) for i, c in enumerate(columns)
    ]
    room -= GAP * (len(columns) - 1)
    most = max(want, default=1)
    while most > 6 and sum(min(w, most) for w in want) > room:
        most -= 1
    return [min(w, most) for w in want]


def fitting(wide: Sequence[int], room: int) -> int:
    """How many of these columns have room, one at least."""
    n = 0
    while n < len(wide) and room >= wide[n]:
        room -= wide[n] + GAP
        n += 1
    return max(1, n)


class Few:
    """A table in the conversation, for Rich: its first rows, the columns there is room for, and how many more there are."""

    def __init__(self, b: Mapping[str, Any], most: int = 12) -> None:
        self.b, self.rows = b, b["rows"][:most]

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Lines | Text]:
        columns = [words(c) for c in self.b["columns"]]
        n = fitting(
            [min(w, 14) for w in widths(columns, self.rows, 10**6)], options.max_width
        )  # a wide one may be folded
        yield grid(
            [Text(c) for c in columns[:n]],
            [[Text(cut(words(x), 200)) for x in r[:n]] for r in self.rows],
            [numeric(self.rows, i) for i in range(n)],
        )
        more = [
            f"{m:,} more {what}"
            for m, what in ((len(columns) - n, "columns"), (self.b["total"] - len(self.rows), "rows"))
            if m > 0
        ]
        if more:
            yield Text(f"{', '.join(more)}; enter opens it", "dim")


def prepared(rows: object, columns: Sequence[str]) -> Loaded:
    """(the rows, which columns hold numbers, the texts to search in)"""
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != len(columns) for r in rows):
        raise ValueError("these are the rows of another table")
    return (
        rows,
        [numeric(rows, i) for i in range(len(columns))],
        Texts("\n".join(map(words, r)) for r in rows),
    )


class Rows(Choices):
    """The rows of a table; the first line is its head. Letters narrow it, shift+↑ and shift+↓ sort by the chosen column."""

    if TYPE_CHECKING:
        app: LaneApp
        parent: Tile

    head = 1

    def __init__(self, b: BlockInfo) -> None:
        super().__init__(self.line)
        kept, names = b.get("stand") or {}, [words(c) for c in b["columns"]]
        self.query_, self.column, self.first = kept.get("search", ""), 0, 0  # first: the first column you see
        self.by: tuple[int, bool] | None = None
        if (by := kept.get("sort")) and by[0] in names:
            self.by = self.column, _ = names.index(by[0]), by[1]
        self.fill(b)

    def fill(self, b: BlockInfo, loaded: Loaded | None = None) -> None:
        """New values; what you have searched, sorted and chosen stays."""
        columns, row, n = [words(c) for c in b["columns"]], self.row, self.order[self.at] if self.rows else 0
        before = getattr(self, "columns", columns)
        self.columns, self.total = columns, b["total"]
        self.all, self.numeric, self.texts = loaded or prepared(b["rows"], self.columns)
        self.wide: tuple[int, list[int]] = 0, []
        if before != columns:
            at = {c: i for i, c in enumerate(columns)}
            self.by = (at[before[self.by[0]]], self.by[1]) if self.by and before[self.by[0]] in at else None
            self.column, self.first = at.get(before[self.column], 0), 0
        if row is not None and self.all[n : n + 1] != [
            row
        ]:  # it stands elsewhere now, or something in it has changed
            same = [i for i, r in enumerate(self.all) if r == row][:1] or [
                i for i, r in enumerate(self.all) if before == columns and r and r[0] == row[0]
            ]
            n = same[0] if len(same) == 1 else n
        self.pick(n)

    def pick(self, stay: int | None = None) -> None:
        """The rows that fit, in the order you have asked for. stay: the number of the row that stays the chosen one."""
        some, q = range(len(self.all)), self.query_.lower().split()
        if q:
            some = self.texts.having(q)
        if self.by:
            i, down = self.by
            key = (
                (lambda n: number(self.all[n][i]))
                if self.numeric[i]
                else (lambda n: str(self.all[n][i]).lower())
            )
            given: dict[int, Any] = {
                n: k for n in some if self.all[n][i] not in (None, "") and (k := key(n)) == k
            }  # nan is not
            some = [
                *sorted(given, key=lambda n: given[n], reverse=down),
                *(n for n in some if n not in given),
            ]
        self.order, at = [*some], 0
        if stay is not None and (
            self.at or self.parent and self.parent.has_class("large")
        ):  # else you have chosen none, and see the first ones
            at = self.order.index(stay) if stay in self.order else min(self.at, max(0, len(self.order) - 1))
            self.top += at - self.at if self.top else 0
        self.show([self.all[n] for n in self.order], at, keep=at > 0)

    def render_line(self, y: int) -> Strip:
        if y:
            return super().render_line(y)
        head = Text(no_wrap=True)
        for i, w in self.seen():
            c = self.columns[i]
            sign = ("↓" if self.by[1] else "↑") if self.by and self.by[0] == i else ""
            c = fit(c, min(cell_len(c), max(1, w - len(sign)))) + sign
            head.append(
                fit(c, w, self.numeric[i]),
                "bold underline" if i == self.column and self.parent.has_focus else "bold",
            ).append(" " * GAP)
        return (
            Strip(head.render(self.app.console))
            .adjust_cell_length(self.size.width)
            .apply_style(self.rich_style)
        )

    def columns_wide(self) -> list[int]:
        """The widths of the columns, from the first and the last rows: those of 10,000 would take long."""
        if self.wide[0] != self.size.width:
            self.wide = (
                self.size.width,
                widths(self.columns, [*self.all[:200], *self.all[-200:]], self.size.width),
            )
        return self.wide[1]

    def seen(self) -> list[tuple[int, int]]:
        """[(column, width)] from the first one on that is needed to see the chosen one."""
        wide = self.columns_wide()
        self.first = min(self.first, self.column)
        while self.first + fitting(wide[self.first :], self.size.width) <= self.column:
            self.first += 1
        return [*enumerate(wide)][
            self.first : self.first + fitting(wide[self.first :], self.size.width) + 1
        ]  # the last one is cut by the edge

    def line(self, row: Sequence[object], chosen: bool, width: int) -> Text:
        out, q = (
            Text(no_wrap=True, style="reverse" if chosen and self.parent.has_focus else ""),
            self.query_.lower().split(),
        )
        for i, w in self.seen():
            cell = Text(fit(words(row[i])[:500], w, self.numeric[i]))
            for a, b in marks(cell.plain, q) if q else ():
                cell.stylize("bold yellow", a, b)
            out.append_text(cell).append(" " * GAP)
        return out

    def on_click(self, event: events.Click) -> None:
        at = event.get_content_offset(self)
        self.parent.focus()
        if at and at.y:
            self.at = min(self.top + at.y - 1, max(0, len(self.rows) - 1))
        elif at:
            x = at.x
            for i, w in self.seen():
                if x < w + GAP:
                    self.sort(i, self.by == (i, False))
                    break
                x -= w + GAP
        event.stop(), event.prevent_default()  # that of Choices knows of no head
        self.move(0)
        self.parent.name_it()

    def search(self, text: str) -> None:
        self.query_ = text
        self.pick()
        self.keep()

    def sort(self, i: int, down: bool) -> None:
        self.column, self.by = i, (i, down)
        self.pick()
        self.keep()

    def keep(self) -> None:
        sort = [self.columns[self.by[0]], self.by[1]] if self.by else None
        self.app.pane.keep(self.parent.b, {"search": self.query_, "sort": sort})


class Beside(VerticalScroll, can_focus=False):
    """The pane: a column beside the conversation, in a narrow window below it."""

    if TYPE_CHECKING:
        app: LaneApp

    def on_resize(self) -> None:
        self.app.pane.share()

    def on_mouse_scroll_down(self) -> None:
        self.app.pane.sight.pop(self.app.current, None)  # you look at something else now

    on_mouse_scroll_up = on_mouse_scroll_down


class Scrolled(VerticalScroll, can_focus=False):
    """What is no table."""

    if TYPE_CHECKING:
        parent: Tile

    def watch_scroll_y(self, old: float, new: float) -> None:  # ty: ignore[lost-keyword-for-regular-parameter]
        super().watch_scroll_y(old, new)
        self.parent.catch_up()

    def on_resize(self) -> None:
        if (
            self.is_anchored and not self._anchor_released
        ):  # Textual has reckoned where the end is with the height from before
            self.anchor()


def own(x: object) -> str:
    """The name of its class if it is a widget that knows how to stand in a tile: it is not made anew each time."""
    return type(x).__name__ if isinstance(x, Widget) and hasattr(x, "room") else ""


class Shut(Static):
    """Closes the tile. Where you are stays as it is: you may be writing."""

    ALLOW_SELECT = False
    app: LaneApp

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.pane.close(next(x for x in self.ancestors if isinstance(x, Tile)))


class Tile(Vertical, can_focus=True):
    """A title and what is shown under it."""

    FOCUS_ON_CLICK = False  # on_click decides, as the × is no way in

    if TYPE_CHECKING:
        app: LaneApp

    lost = False  # the file with all rows cannot be read
    held = False  # a log that you have scrolled back in is as it was, and has gone on since
    plot: Any = None  # what it draws that fits any room, such as curves
    room: tuple[int | None, bool] = (None, False)  # the lines it may take, and whether it takes them all
    live: Any = None  # the widget of a plugin that it shows
    over = ""  # why it does not change any more

    def __init__(self, app: LaneApp, b: BlockInfo) -> None:
        super().__init__(classes="tile")
        self.app_, self.agent = app, app.current  # before it is mounted, too
        self.head, self.shut = Static(markup=False), Shut(" × ")
        self.body: Rows | Scrolled = None  # ty: ignore[invalid-assignment]
        self.b: BlockInfo = {}
        self.inside = Page(markup=False)
        self.record = Static(markup=False)
        self.full = VerticalScroll(can_focus=False, classes="record")
        self.row: tuple[int, tuple[int, bool] | None, str] | None = None
        self.fill(b)

    def compose(self) -> Iterator[Widget]:
        with Horizontal(classes="head"):
            yield self.head
            yield self.shut
        if self.table:
            yield self.body
        else:
            with self.body:
                yield self.live or self.inside
        with self.full:
            yield self.record

    def fill(self, b: BlockInfo) -> bool:
        """Show this now. False: it is of another kind, or something else draws it by now, and it needs another tile."""
        table = b["kind"] == "table"
        looks = None if table else api.app.look(b)
        if self.b and (
            (self.b["kind"] == "table") != table
            or looks
            and (own(looks[1]) != own(self.live) or self.live and self.b["kind"] != b["kind"])
        ):
            return False
        back, follows = self.back, self.b.get("follows")
        self.b = b
        if b["kind"] == "table":
            if not self.body:
                self.body = Rows(b)  # the first rows at once
            elif not b.get("all"):
                self.body.fill(b)
            if b.get("all"):
                self.app_.run_worker(lambda: self.load(b), thread=True, group=b["id"], exclusive=True)
        else:
            if back and b.get("end") and b.get("follows") == follows:
                self.held = b.get("md") != self.inside.data.get("md")
            else:
                self.held = False
                self.draw(looks)
        self.name_it()
        return True

    def draw(self, looks: tuple[Any, ...] | None = None) -> None:
        title, inner, *_ = looks or api.app.look(self.b)
        inner = self.live or inner  # it has the new values itself
        old, self.inside.data, self.plot = (
            self.inside.visual,
            self.b,
            inner if hasattr(inner, "room") else None,
        )
        if self.plot:
            self.plot.room = self.room
        if own(inner):
            self.live, self.body = inner, self.body or Scrolled()
            return
        now = (
            self.app_.text_of(self.b) if isinstance(inner, Widget) else inner if inner is not None else title
        )
        self.inside.update(now if self.plot else Drawn(self.app_, [*flat(now)], lambda x: x, {}))
        self.body = self.body or Scrolled()
        if (
            self.body.is_anchored != bool(self.b.get("end")) or self.body._anchor_released
        ):  # a log stays at its end until you scroll back
            self.body.anchor(bool(self.b.get("end")))
        if (
            (y := round(self.body.scroll_y))
            and not self.b.get("end")
            and isinstance(old, Drawn)
            and not self.plot
        ):  # what you read may stand elsewhere now
            self.app_.call_after_refresh(
                lambda: self.body.scroll_to(y=self.inside.visual.now(old, y), animate=False)  # ty: ignore[missing-attribute]
            )

    @property
    def back(self) -> bool:
        """Whether you have scrolled back in a log."""
        return (
            bool(self.b.get("end"))
            and self.body._anchor_released
            and self.body.scroll_y < self.body.max_scroll_y
        )

    def catch_up(self) -> None:
        if self.held and not self.back:
            self.held = False
            self.draw()
            self.name_it()

    def plot_in(self, lines: int, all: bool = False) -> None:
        """Draw the curves again if they have other room now."""
        if self.room != (lines, all):
            self.room = self.plot.room = lines, all
            self.plot.refresh(layout=True) if self.live else self.inside.update(self.plot)

    def load(self, b: BlockInfo) -> None:
        """All rows, beside the interface: they come in a file, so that nobody else has to handle them."""
        home = self.app_.home
        try:
            with open_own(
                self.app_.folder(self.agent) / "tables" / Path(b["all"]).name,
                "r",
                Path(os.path.realpath(home)),
            ) as f:
                got = prepared(json.load(f), b["columns"])
        except (
            OSError,
            ValueError,
            TypeError,
            IndexError,
        ):  # it was replaced just now and comes again, or is gone
            self.app_.call_from_thread(self.loaded, b, None)
            return
        self.app_.call_from_thread(self.loaded, b, got)

    def loaded(self, b: BlockInfo, got: Loaded | None) -> None:
        if self.b is b:
            self.lost = got is None
            if got:
                self.body.fill(b, got)
            self.name_it()

    @property
    def table(self) -> Rows | None:
        return self.body if isinstance(self.body, Rows) else None

    def hints(self) -> list[tuple[str, str]]:
        """What keys do here, for the line above the message box."""
        search = [("type", "search"), ("←→", "column"), ("shift+↑↓", "sort")] if self.table else []
        search += self.live.hints() if hasattr(self.live, "hints") else []
        more = [("tab", "next")] * (len(self.app.pane.places()) > 1)
        return [
            ("enter", "small" if self.has_class("large") else "large"),
            *search,
            ("ctrl+x", "copy"),
            ("delete", "close"),
            *more,
            ("esc", self.out()[0]),
        ]

    def out(self) -> tuple[str, Callable[[], object]]:
        """(what the next Escape does, the function that does it)"""
        t, pane = self.table, self.app.pane
        if t and t.query_:
            return "all rows", lambda: t.search("")
        if self.b["id"] in pane.opened:
            return "back", lambda: pane.close(self)
        return ("small", lambda: pane.enlarge(self)) if self.has_class("large") else ("back", self.app.type)

    def ended(self) -> str:
        """What the title says of a file that nobody reads any more: the output of a job that has ended, or any while its agent has no process."""
        path, app = Path(self.b.get("follows") or ""), self.app_
        if path.parent.name == "out" and path.parents[2:3] == (app.home / "s",):
            return (
                ""
                if any(j["path"] == str(path) for s in app.sessions.values() for j in s.get("jobs", []))
                else "ended"
            )
        return (
            ""
            if not self.b.get("follows") or app.sessions.get(self.agent, {}).get("alive")
            else f"no longer followed: {self.agent} does not run"
        )

    def name_it(self) -> None:
        name, more, t = self.b.get("pane") or self.b.get("title") or "", Text(), self.table
        if self.b.get("trouble"):
            more.append(f"  {self.b['trouble']}", "not bold red")
        elif self.over:
            more.append(f"  {self.over}", "not bold dim")
        if lost := damaged(self.b):
            more.append(f"  {lost}", "not bold dim")
        if t:
            some = f"{len(t.rows):,} of {t.total:,}" if len(t.rows) != t.total else f"{t.total:,}"
            more.append(
                f"  {some} row{'s' * (t.total != 1)}{', the others are lost' if self.lost else ''}",
                "not bold dim",
            )
            if t.query_:
                more.append(f"  {t.query_}▏", "not bold yellow")
        elif self.b.get("last"):
            more.append(f"  the last {self.b['last']} lines", "not bold dim")
        if self.held:
            more.append("  new lines below", "not bold dim")
        if self.size and name == self.b.get("follows"):
            name = cut(name, max(20, self.size.width - more.cell_len - 3), end=True)  # 3: the ×
        if not self.has_focus and self is self.app.pane.goal:
            more.append("  ctrl+↓", "not bold dim")
        self.head.update(Text(name, "bold", no_wrap=True, overflow="ellipsis").append_text(more))
        r = t and self.has_class("large") and t.rows and t.rows[t.at]
        self.full.display = bool(r)
        if r:
            grid = Lines.grid(padding=(0, GAP))
            for c, x in zip(t.columns, r, strict=True):  # ty: ignore[invalid-argument-type]
                grid.add_row(Text(c, "dim"), Text("" if x is None else str(x)))
            self.record.update(grid)
            if self.row != (
                row := (t.at, t.by, t.query_)
            ):  # you went to another one; what is in it may change while you read
                self.row = row
                self.full.scroll_home(animate=False)

    def on_focus(self) -> None:
        pane = self.app.pane
        pane.times[self.b["id"]], pane.sight[self.agent] = time.time(), self.b["id"]  # also when you leave it
        self.name_it()
        pane.point()
        self.body.refresh()

    on_blur = on_focus

    def on_resize(self) -> None:
        self.name_it()
        self.app.pane.share()

    def on_click(self) -> None:
        self.focus()

    async def on_key(self, event: events.Key) -> None:
        if await self.app.late(self, event):
            return
        t, k, pane = self.table, event.key, self.app.pane
        if self.live and hasattr(self.live, "press") and self.live.press(event):
            event.stop(), event.prevent_default()
            return
        page = max(1, self.body.size.height - 2)
        moves = {"up": -1, "down": 1, "pageup": -page, "pagedown": page, "home": -(10**9), "end": 10**9}
        if k == "enter":
            pane.enlarge(self)
        elif k in ("tab", "shift+tab"):
            pane.step(1 if k == "tab" else -1)
        elif k == "delete":
            pane.close(self)
        elif k == "escape":
            self.out()[1]()
        elif k == "ctrl+x":
            self.app.copy_to_clipboard(self.text(), "copied")
        elif k in moves:
            if (
                t
                and k in ("pageup", "pagedown")
                and self.full.display
                and (self.full.scroll_y > 0 if k == "pageup" else self.full.scroll_y < self.full.max_scroll_y)
            ):
                self.full.scroll_relative(
                    y=max(1, self.full.size.height - 1) * (1 if k == "pagedown" else -1), animate=False
                )
            elif t:
                t.move(moves[k])
            else:
                self.body.scroll_relative(y=max(-(10**6), min(moves[k], 10**6)), animate=False)
        elif k == "Y" and not t:
            self.app.call(self.app.copy_picture, self.app.picture_of(self))
        elif k in ("y", "q") and not t:
            self.app.copy_to_clipboard(self.text(), "copied") if k == "y" else self.app.cite(
                self.app.words_of(self, quote=True)
            )
        elif t and k in ("left", "right"):
            t.column = (t.column + (1 if k == "right" else -1)) % len(t.columns)
            t.refresh()
        elif t and k in ("shift+up", "shift+down"):
            t.sort(t.column, k == "shift+down")
        elif k == "question_mark" and not (t and t.query_):  # as in an empty message
            self.app.press(k)
        elif t and k == "backspace":
            t.search(t.query_[:-1])
        elif t and letter(event):
            t.search(t.query_ + event.character)  # ty: ignore[unsupported-operator]
        else:
            return
        event.stop(), event.prevent_default()
        self.name_it()
        self.app.show_keys()

    def text(self) -> str:
        """What you copy: the rows you see as CSV, or the text."""
        if not self.table:
            text = self.app.words_of(self) if self.live else self.app.text_of(self.inside.data)  # ty: ignore[invalid-argument-type]
            m = re.fullmatch(r"(`{3,})\n(.*)\n\1", text, re.DOTALL)  # a log or an output as a whole
            return m[2] if m and m[1] not in m[2] else text
        out = io.StringIO()
        csv.writer(out, lineterminator="\n").writerows([self.table.columns, *self.table.rows])
        return out.getvalue()


class Pane:
    """The tiles of the agent on screen, below the panels of plugins. Your place in a tile is yours, whatever changes in it, and also while you are
    with another agent. Only what somebody shows moves the pane, and only while you are not in it; coming back you are in what was shown since
    you left, else in the tile you left."""

    def __init__(self, app: LaneApp) -> None:
        self.app = app
        self.all: dict[
            str, dict[str, Tile]
        ] = {}  # {agent: {id: Tile}}, those of the agents you were with, too
        self.opened: dict[str, BlockInfo] = {}
        self.times: dict[str, float] = {}  # {id: when you were in it last, or it was shown}
        self.goal: Tile | None = None  # the tile to which ctrl+down goes
        self.new: dict[str, str] = {}  # {agent: id}: what was shown while you were not in the pane
        self.sight: dict[str, str] = {}  # {agent: id}: what stays in sight when others grow
        # the tiles, how high they can be and how high they are
        self.shared: list[tuple[Tile, Scalar | None, int]] = []

    @property
    def tiles(self) -> dict[str, Tile]:
        return self.all.get(self.app.current, {})

    def shown(self, session: str, id: str) -> None:
        self.times[id] = time.time()
        if session != self.app.current or not isinstance(self.app.focused, Tile):
            self.new[session] = id

    def follow(self) -> None:
        """The tiles as they should be now."""
        app, name = self.app, self.app.current
        self.all = {k: v for k, v in self.all.items() if k == name or k in app.sessions}
        tiles, here = self.all.setdefault(name, {}), app.blocks.get(name, {})
        self.opened = {id: b for id, b in self.opened.items() if id in here}
        now = {**self.opened, **{id: b for id, b in app.pinned.get(name, {}).items() if not b.get("closed")}}
        for id in [x for x in tiles if x not in now]:
            t, near = tiles[id], self.near(tiles[id])
            del tiles[id]
            if t.has_class("large"):
                self.enlarge(t, False)
            if t.has_focus:
                app.base.set_focus(near) if near else app.type()
        for id, b in now.items():
            app.safely(self.lay, id, b, what=f"pane {b.get('pane') or id}")
            if (t := tiles.get(id)) and t.over != (over := t.ended()):
                t.over = over
                t.name_it()
        self.all[name] = tiles = {id: tiles[id] for id in now if id in tiles}
        for agent, those in self.all.items():
            for t in those.values():
                t.set_class(agent != name, "away")
        app.base.set_class(any(t.has_class("large") for t in tiles.values()), "large")
        if t := tiles.get(self.new.pop(name, None)):
            self.sight[name] = t.b["id"]
            if app.base.has_class("large"):
                self.enlarge(t, False)
            app.call_after_refresh(t.scroll_visible, animate=False)
        self.point()

    def point(self) -> None:
        """The title of the tile to which ctrl+down goes says so."""
        old, self.goal = self.goal, max(reversed(self.tiles.values()), key=self.when, default=None)
        if old is not self.goal:
            for t in filter(None, (old, self.goal)):
                t.name_it()

    def when(self, w: Widget) -> float:
        return self.times.get(w.b["id"], 1) if isinstance(w, Tile) else 0

    def near(self, tile: Tile) -> Tile | None:
        """The one after it, or before it if it is the last."""
        there = [*self.tiles.values()]
        at = there.index(tile)
        return next(iter(there[at + 1 :] or there[:at][-1:]), None)

    def lay(self, id: str, b: BlockInfo) -> None:
        """Show a block in its tile, or in a new one."""
        t = self.tiles.get(id)
        if t is None or t.b is not b and not t.fill(b):
            self.tiles[id] = new = Tile(self.app, b)
            if t and t.has_class("large"):
                self.enlarge(new, True)
            if t and t.has_focus:
                self.app.call_after_refresh(new.focus)

    def share(self) -> None:
        """Logs and tables get along with the room there is, so that all are in sight: small ones have the height they need, the others the
        same part of the rest. What makes no sense in part keeps its height; only curves are never higher than all of the room, and fill it when large.
        Below the conversation the pane gets at most as much as that, see LaneApp.lines_left(), and there no tile is higher than the pane."""
        app, tiles = self.app, [t for t in self.tiles.values() if t.is_attached]
        if not app.is_running:  # closing
            return
        bottom, box = app.base.query_one("#bottom"), app.base.query_one("#right")
        large, below, high = (
            app.base.has_class("large"),
            app.base.has_class("below"),
            lambda w: w.outer_size.height + w.styles.margin.height,
        )

        def limit(box: Widget, room: int) -> None:
            box.styles.max_height = room
            box.set_class(room == 0, "none")

        most = max(0, app.lines_left("#dock") - 1)  # without the line of your message at the top
        need, room = sum(map(high, bottom.children)) + bool(tiles and not below), most - 2 if most > 4 else 0
        limit(
            bottom, some := min(most, need) if app.question(app.current) else min(app.size.height // 5, room)
        )  # a question says itself how long it is
        most -= min(some, need)
        if large or not below:
            if box.styles.has_rule(
                "max_height"
            ):  # without it Textual lays out the whole screen again, each time
                box.styles.max_height = None
            box.remove_class("none")
        else:
            limit(box, room := min(max(3, most // 2), most - 2 if most > 4 else 0))  # 3: a title and a line

        def fit(t: Tile, h: int) -> None:
            t.styles.max_height, t.body.styles.max_height = (
                h - 1,
                h - 2,
            )  # without its title and the empty line below it

        for t in tiles:
            some = t.table or t.plot and not isinstance(t.plot, Picture) or t.b.get("end")
            if t.styles.has_rule("max_height") and (t.has_class("large") or not below and not some):
                t.styles.max_height = t.body.styles.max_height = None
            if t.has_class("large") and t.plot and t.body.size.height:
                t.plot_in(t.body.size.height, True)
        if not tiles or large:
            return
        whole = max(3, room - 1) if below else box.size.height
        room = whole - sum(high(w) for w in box.children if not isinstance(w, Tile))
        plots = [t for t in tiles if t.plot and not isinstance(t.plot, Picture)]
        need = {
            t: 2 + (len(t.table.rows) + 1 if t.table else t.body.virtual_size.height)
            for t in tiles
            if t.table or t.b.get("end") and t.body.virtual_size.height
        }
        for t in tiles if below else ():
            if t not in need and not t.plot:
                fit(t, whole)
        room -= sum(high(t) for t in tiles if t not in need and t not in plots)
        for n, t in enumerate(plots):  # they fill what the others leave, and none is too low to read
            fit(
                t,
                h := min(
                    max(PLOT, (room - sum(min(x, LEAST) for x in need.values())) // (len(plots) - n)),
                    max(3, whole),
                ),
            )
            t.plot_in(h - 2)
            room -= h
        for n, t in enumerate(sorted(need, key=lambda t: need[t])):
            h = max(
                LEAST, room // (len(need) - n)
            )  # one that needs less may grow so far, and then this is asked again
            room -= min(h, need[t])
            fit(t, min(h, whole) if below else h)
        if (now := [(t, t.styles.max_height, t.size.height) for t in tiles]) != self.shared:
            self.shared = now
            if t := self.tiles.get(self.sight.get(app.current)):
                app.call_after_refresh(t.scroll_visible, animate=False)

    def places(self) -> list[Widget]:
        """All that can have the keys: tiles, and what plugins have put into a panel."""
        boxes = [self.app.base.query_one(x) for x in ("#top", "#right", "#bottom")]
        return [w for box in boxes for w in box.query("*") if w.can_focus and w.is_on_screen]

    def enter(self) -> None:
        """Into the pane, or if there is none into the list below the message; from there back to the message."""
        places, dock = self.places(), self.app.base.query_one("#dock")
        if self.app.focused in (places or [dock]):
            self.app.type()
        elif places:
            max(enumerate(places), key=lambda x: (self.when(x[1]), x[0] * isinstance(x[1], Tile)))[
                1
            ].focus()  # among widgets the first
        elif dock.rows:  # ty: ignore[missing-attribute]
            dock.enter()  # ty: ignore[missing-attribute]
        else:
            self.app.notify("there is no pane, agent or job to go to; /show FILE opens a pane")

    def step(self, n: int) -> None:
        """To the next place: from the conversation into the pane, through all that is in it, and to the message box; -1: back. And round again."""
        prompt, talk = (
            self.app.base.query_one("#prompt"),
            [None] * bool(self.app.blocks.get(self.app.current)),
        )
        places = [*talk, *self.places(), prompt]
        at = places.index(self.app.focused) if self.app.focused in places else 0
        to = places[(at + n) % len(places)]
        self.app.type() if to is prompt else to.focus() if to else self.app.call(self.app.go_in)

    def open(self, b: BlockInfo) -> None:
        """A table of the conversation, large; leaving it closes it."""
        self.opened[b["id"]], self.from_ = b, self.app.top()
        self.app.draw_panels()
        tile = self.tiles[b["id"]]
        self.enlarge(tile, True)
        self.app.call_after_refresh(tile.focus)

    def leave(self) -> None:
        """Back to the conversation, to another place in it: nothing covers it any more."""
        self.opened.clear()
        self.app.spot = 0, (None, 0), 0
        for t in self.tiles.values():
            if t.has_class("large"):
                self.enlarge(t, False)
        self.app.draw_panels()

    def again(self, name: str) -> None:
        """You ask for it yourself: it comes at once, also if you have closed it."""
        for id, b in self.app.pinned.get(self.app.current, {}).items():
            if b["pane"] == name:
                b["closed"] = False
                self.shown(self.app.current, id)
        self.app.draw_panels()

    def close(self, tile: Tile) -> bool | None:
        """It stays closed, also in the next lane, until somebody shows it again."""
        if self.opened.pop(id := tile.b["id"], None):  # back to where it stands in the conversation
            self.enlarge(tile, False)
            self.app.draw_panels()
            return self.app.call_after_refresh(self.back, id)
        tile.b["closed"] = True
        self.app.send("unshow", id=id)
        self.app.draw_panels()

    def keep(self, b: BlockInfo, stand: dict[str, Any]) -> None:
        """How you have this tile, zoomed or sorted: it is so in the next lane, too."""
        its = next((name for name, those in self.app.pinned.items() if b["id"] in those), None)
        if its and b.get("stand") != stand:
            b["stand"] = stand
            self.app.send("stand", session=its, id=b["id"], stand=stand)

    def back(self, id: str) -> None:
        self.app.back_to(*self.from_)
        if w := self.app.widget(id):
            w.focus(scroll_visible=False)
        else:
            self.app.type()

    def enlarge(self, tile: Tile, on: bool | None = None) -> None:
        on = not tile.has_class("large") if on is None else on
        for t in self.tiles.values():
            t.set_class(on and t is tile, "large")
        self.app.base.set_class(on, "large")
        tile.name_it()
        self.app.show_keys()
        self.share()
        if not on:  # there are others above it again
            self.app.call_after_refresh(lambda: tile.has_focus and tile.scroll_visible(animate=False))
