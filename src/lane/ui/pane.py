"""The pane: what an agent shows under a name, and what plugins show, stays there and follows. One tile each, listed below the message box; the one you open
stands in the place of the conversation."""

from __future__ import annotations

import csv
import io
import itertools
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from rich.cells import cell_len, set_cell_size
from rich.console import Console, ConsoleOptions
from rich.table import Table as Lines
from rich.text import Text
from textual import events
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static

from lane.core.box import open_own

from ..core.wire import BlockInfo
from ..live.tables import damaged
from . import api
from .choices import Choices, Finding, cut
from .code import GRID, grid
from .find import Texts, marks
from .lines import Lines as Drawn
from .lines import Page, flat

if TYPE_CHECKING:
    from lane.ui.app import LaneApp, Shown

GAP = 2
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


def fitting(wide: Sequence[int], room: int, gap: int = GAP) -> int:
    """How many of these columns have room, one at least."""
    n = 0
    while n < len(wide) and room >= wide[n]:
        room -= wide[n] + gap
        n += 1
    return max(1, n)


def as_csv(rows: Iterable[Sequence[object]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


class Few:
    """A table in the conversation, for Rich: its first rows, the columns there is room for, and how many more there are."""

    def __init__(self, b: Mapping[str, Any], most: int = 12) -> None:
        self.b, self.rows = b, b["rows"][:most]

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Lines | Text]:
        columns = [words(c) for c in self.b["columns"]]
        n = fitting(
            [min(w, 14) for w in widths(columns, self.rows, 10**6)], options.max_width, GRID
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
    """The rows of a table; the first line is its head. `find` narrows it, shift+↑ and shift+↓ sort by the chosen column."""

    if TYPE_CHECKING:
        app: LaneApp
        parent: Tile

    head = 1

    def __init__(self, b: BlockInfo, find: Finding) -> None:
        super().__init__(self.line)
        kept, names = b.get("stand") or {}, [words(c) for c in b["columns"]]
        self.find, self.column, self.first = find, 0, 0  # first: the first column you see
        find.words = kept.get("search", "")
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
            nth = lambda names: [
                (c, names[:i].count(c)) for i, c in enumerate(names)
            ]  # two may have one name
            at, was = {c: i for i, c in enumerate(nth(columns))}, nth(before)
            self.by = (at[was[self.by[0]]], self.by[1]) if self.by and was[self.by[0]] in at else None
            self.column, self.first = at.get(was[self.column], 0), 0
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
        some, q = range(len(self.all)), self.find.words.lower().split()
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
            self.find.words.lower().split(),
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

    def sort(self, i: int, down: bool) -> None:
        self.column, self.by = i, (i, down)
        self.pick()
        self.keep()

    def keep(self) -> None:
        sort = [self.columns[self.by[0]], self.by[1]] if self.by else None
        self.app.pane.keep(self.parent.b, {"search": self.find.words, "sort": sort})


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


def own(x: object, panel: bool = False) -> str:
    """The name of its class if it is a widget that is not made anew each time: one that knows how to stand in a tile, or that of a panel."""
    return type(x).__name__ if isinstance(x, Widget) and (panel or hasattr(x, "room")) else ""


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
    gone = False  # whoever showed it has taken it away while it was open: it stays until you leave it
    more = Text()  # what the title says besides the name
    stood: float | None = None  # where you were in a text before you searched in it

    def __init__(self, app: LaneApp, b: BlockInfo) -> None:
        super().__init__(classes="tile")
        self.app_, self.agent = app, app.current  # before it is mounted, too
        self.head, self.shut = Static(markup=False), Shut(" × ")
        self.body: Rows | Scrolled = None  # ty: ignore[invalid-assignment]
        self.b: BlockInfo = {}
        self.find = Finding()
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
        looks = None if table else (None, b["panel"]) if "panel" in b else api.app.look(b)
        if self.b and (
            (self.b["kind"] == "table") != table
            or looks
            and (
                own(looks[1], "panel" in b) != own(self.live, "panel" in b)
                or self.live
                and self.b["kind"] != b["kind"]
            )
            or isinstance(w := b.get("panel"), Widget)
            and w is not self.live
        ):
            return False
        back, follows = self.back, self.b.get("follows")
        self.b = b
        if b["kind"] == "table":
            if not self.body:
                self.body = Rows(b, self.find)  # the first rows at once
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
        if own(inner, "panel" in self.b):
            self.live, self.body = inner, self.body or Scrolled()
            return
        now = (
            self.found()
            if self.find.words and self.finds
            else self.app_.text_of(self.b)
            if isinstance(inner, Widget)
            else inner
            if inner is not None
            else title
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

    @property
    def finds(self) -> bool:
        """Can you search in it? What draws itself has keys of its own."""
        return bool(self.table) or not (self.live or self.plot)

    def found(self) -> Text:
        """The lines of a text that have the words you search for."""
        q, lines = self.find.words.lower().split(), self.text().splitlines()
        hits = [Text(lines[i]) for i in Texts(lines).having(q)]
        for x in hits:
            for a, b in marks(x.plain, q):
                x.stylize("bold yellow", a, b)
        self.lines = len(hits), len(lines)
        return Text("\n").join(hits)

    def search(self) -> None:
        """What you search for has changed."""
        if t := self.table:
            t.pick()
            t.keep()
            return
        if self.stood is None:
            self.stood = self.body.scroll_y if self.back or not self.b.get("end") else math.inf
        self.held = False
        self.draw()
        if not self.find.words:
            y, self.stood = self.stood, None
            if y < math.inf:
                self.app.call_after_refresh(lambda: self.body.scroll_to(y=y, animate=False))

    def hints(self) -> list[tuple[str, str]]:
        """What keys do here, for the line above the message box."""
        if self.find.typing:
            return [("enter", "done"), ("esc", self.out()[0])]
        if getattr(self.live, "typed", False):
            return [*self.live.hints(), ("esc", self.out()[0])]
        search = [("/", "search")] * self.finds
        search += [("←→", "column"), ("shift+↑↓", "sort")] if self.table else []
        search += self.live.hints() if hasattr(self.live, "hints") else []
        to = "answer" if self.app.question(self.app.current) else "write"
        quote = "quote the row" if self.table else "quote"
        return [
            *search,
            ("y", "copy"),
            ("q", quote),
            ("delete", "close"),
            ("tab", to),
            ("esc", self.out()[0]),
        ]

    def out(self) -> tuple[str, Callable[[], object]]:
        """(what the next Escape does, the function that does it)"""
        pane = self.app.pane
        if self.find.shown:
            return "all rows" if self.table else "all of it", lambda: None  # Finding does it
        return "back", lambda: pane.close(self) if self.b["id"] in pane.opened else pane.put_away()

    def ended(self) -> str:
        """What the title says of one that does not change any more: it was taken away, or nobody reads its file, as its job has ended or its agent has no process."""
        if self.gone:
            return "gone"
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
        if lost := damaged({**self.b, "asof": self.app_.clock(self.b.get("asof"))}):
            more.append(f"  {lost}", "not bold dim")
        if t:
            some = f"{len(t.rows):,} of {t.total:,}" if len(t.rows) != t.total else f"{t.total:,}"
            more.append(
                f"  {some} row{'s' * (t.total != 1)}{', the others are lost' if self.lost else ''}",
                "not bold dim",
            )
        elif self.b.get("last"):
            more.append(f"  the last {self.b['last']} lines", "not bold dim")
        if self.find.words and not t:
            more.append(
                f"  {self.lines[0]:,} of them"
                if self.b.get("last")
                else "  {:,} of {:,} lines".format(*self.lines),
                "not bold dim",
            )
        if self.find.shown:
            more.append(f"  {self.find.shown}", "not bold yellow")
        if self.held:
            more.append("  new lines below", "not bold dim")
        if self.size and name == self.b.get("follows"):
            name = cut(name, max(20, self.size.width - more.cell_len - 3), end=True)  # 3: the ×
        self.more = more
        self.head.update(Text(name, "bold", no_wrap=True, overflow="ellipsis").append_text(more))
        r = t and self.has_class("large") and t.rows and t.rows[t.at]
        self.full.display = bool(r)
        if r:
            grid = Lines.grid(padding=(0, GAP))
            for c, x in zip(t.columns, r, strict=True):  # ty: ignore[invalid-argument-type]
                grid.add_row(Text(c, "dim"), Text("" if x is None else str(x)))
            self.record.update(grid)
            if self.row != (
                row := (t.at, t.by, self.find.words)
            ):  # you went to another one; what is in it may change while you read
                self.row = row
                self.full.scroll_home(animate=False)

    def on_focus(self) -> None:
        self.app.pane.times[self.b["id"]] = time.time()  # also when you leave it
        self.name_it()
        self.body.refresh()

    on_blur = on_focus

    def on_resize(self) -> None:
        self.name_it()
        self.app.pane.share()

    def on_click(self) -> None:
        if not self.has_focus_within:  # a widget of a plugin has it
            self.focus()

    def page(self, n: int) -> None:
        """A screen further down; -1: up."""
        t, page = self.table, max(1, self.body.size.height - 2)
        if (
            t
            and self.full.display
            and (self.full.scroll_y > 0 if n < 0 else self.full.scroll_y < self.full.max_scroll_y)
        ):
            self.full.scroll_relative(y=max(1, self.full.size.height - 1) * n, animate=False)
        elif t:
            t.move(page * n)
        else:
            self.body.scroll_relative(y=page * n, animate=False)

    async def on_key(self, event: events.Key) -> None:
        if (
            self.has_focus_within and not self.has_focus
        ):  # a widget in it has left this key to LaneApp.on_key()
            return
        if await self.app.late(self, event):
            return
        t, k, pane = self.table, event.key, self.app.pane
        if self.live and hasattr(self.live, "press") and self.live.press(event):
            event.stop(), event.prevent_default()
            return
        moves = {"up": -1, "down": 1, "home": -(10**9), "end": 10**9}
        before, typed = self.find.words, self.find.typing
        if self.finds and self.find.press(event, self.app.again, not self.table or bool(self.table.rows)):
            if self.find.words != before:
                self.search()
        elif typed and k == "enter":
            pass
        elif k in ("tab", "shift+tab"):
            pane.step(1 if k == "tab" else -1)
        elif k in ("delete", "backspace"):  # which is called delete on a Mac
            pane.close(self)
        elif k == "escape":
            self.out()[1]()
        elif k in ("pageup", "pagedown"):
            self.page(1 if k == "pagedown" else -1)
        elif k in moves:
            if t:
                t.move(moves[k])
            else:
                self.body.scroll_relative(y=max(-(10**6), min(moves[k], 10**6)), animate=False)
        elif k == "Y" and not t:
            self.app.call(self.app.copy_picture, self.app.picture_of(self))
        elif k in ("y", "q"):
            self.copy() if k == "y" else self.quote()
        elif t and k in ("left", "right"):
            t.column = (t.column + (1 if k == "right" else -1)) % len(t.columns)
            t.refresh()
        elif t and k in ("shift+up", "shift+down"):
            t.sort(t.column, k == "shift+down")
        elif k == "question_mark":
            self.app.press(k)
        else:
            return
        event.stop(), event.prevent_default()
        self.name_it()
        self.app.show_keys()

    def copy(self) -> None:
        if text := self.text():
            self.app_.copy_to_clipboard(text, "copied")
        else:
            self.app_.notify("there is no text in it")

    def quote(self) -> None:
        """Into your message: of a table its head and the row you have chosen, else what you copy."""
        t = self.table
        if t:
            text = f"{self.b.get('pane') or self.b.get('title') or 'table'}\n{as_csv([t.columns, *t.rows[t.at : t.at + 1]])}"
        else:
            text = self.app_.words_of(self, quote=True) or self.text()
        if text.strip():
            self.app_.cite(text)
        else:
            self.app_.notify("there is no text in it")

    def text(self) -> str:
        """What you copy: the rows you see as CSV, or the text."""
        if not self.table:
            if self.live:
                text = self.app_.words_of(self)
            elif "panel" in self.b:
                x: Any = self.b["panel"]
                text = (
                    x.plain if isinstance(x, Text) else "".join(s.text for s in self.app_.console.render(x))
                )

            else:
                text = self.app_.text_of(self.inside.data)  # ty: ignore[invalid-argument-type]
            m = re.fullmatch(r"(`{3,})\n(.*)\n\1", text, re.DOTALL)  # a log or an output as a whole
            return m[2] if m and m[1] not in m[2] else text
        return as_csv([self.table.columns, *self.table.rows])


class Asked(NamedTuple):
    """A tile that you want to see."""

    agent: str
    name: str
    text: str  # what was in the message box
    passing: bool


class Pane:
    """The tiles of the agent on screen and the panels of plugins: one is open, in the place of the conversation, or none. Your place in a tile is
    yours, whatever changes in it, and also while you are with another agent. None opens by itself: the line below the message box says what is new."""

    def __init__(self, app: LaneApp) -> None:
        self.app = app
        self.all: dict[
            str, dict[str, Tile]
        ] = {}  # {agent: {id: Tile}}, those of the agents you were with, too
        self.panels: dict[str, Tile] = {}  # {id: Tile} of plugins
        self.shut: set[str] = set()  # the panels that you have closed
        self.opened: dict[str, BlockInfo] = {}
        self.times: dict[str, float] = {}  # {id: when you were in it last, or it was shown}
        self.new: set[str] = set()  # the ids of those that were shown and that you have not seen yet
        self.asked: Asked | None = None  # one that you want to see, and that comes soon
        self.since: dict[str, float] = {}  # {agent: when its conversation was covered}

    @property
    def tiles(self) -> dict[str, Tile]:
        """Those that are listed."""
        its = {id: t for id, t in self.panels.items() if id not in self.shut}
        return {**self.all.get(self.app.current, {}), **its}

    @property
    def large(self) -> Tile | None:
        """The open one."""
        return next((t for t in self.tiles.values() if t.has_class("large")), None)

    @property
    def listed(self) -> dict[str, Tile]:
        """Without what you see only in passing: a table of the conversation, or the output of a job, which has a list of its own."""
        return {id: t for id, t in self.tiles.items() if id not in self.opened and not t.b.get("passing")}

    @property
    def answered(self) -> bool:
        """Whether the agent has finished a turn that you do not see behind the open tile."""
        return bool(self.large) and ((self.app.session or {}).get("done_at") or 0) > self.since.get(
            self.app.current, 0
        )

    def shown(self, id: str) -> None:
        self.times[id] = time.time()
        if not ((t := self.large) and t.b["id"] == id):
            self.new.add(id)

    def follow(self, panels: Mapping[str, Shown | Text | Widget]) -> None:
        """The tiles as they should be now. panels: {name: what it shows} of plugins."""
        app, name = self.app, self.app.current
        self.all = {k: v for k, v in self.all.items() if k == name or k in app.sessions}
        here = app.blocks.get(name, {})
        self.opened = {id: b for id, b in self.opened.items() if id in here}
        pinned = {id: b for id, b in app.pinned.get(name, {}).items() if not b.get("closed")}
        self.lay(self.all.setdefault(name, {}), {**self.opened, **pinned})
        its = {
            f"panel-{n}": {"id": f"panel-{n}", "kind": "panel", "pane": n, "panel": x}
            for n, x in panels.items()
        }
        for id in its.keys() - self.panels.keys():
            self.shown(id)
        self.shut &= its.keys()  # one that comes again is shown again
        self.lay(self.panels, its)  # ty: ignore[invalid-argument-type]
        for agent, those in self.all.items():
            for t in those.values():
                t.set_class(agent != name, "away")
        app.base.set_class(bool(self.large), "large")
        if (a := self.asked) and a.agent == name:
            if t := next((t for t in self.tiles.values() if t.b.get("pane") == a.name and not t.gone), None):
                app.call_after_refresh(self.come, a, t)

    def lay(self, tiles: dict[str, Tile], now: Mapping[str, BlockInfo]) -> None:
        """Have a tile for each of these blocks, in this order."""
        for id, t in [*tiles.items()]:
            t.gone = id not in now and t.has_class("large") and t.is_attached
            if t.gone:
                now = {**now, id: t.b}
            elif id not in now:
                self.drop(tiles.pop(id))
        for id, b in now.items():
            self.app.safely(self.fill, tiles, id, b, what=f"pane {b.get('pane') or id}")
            if (t := tiles.get(id)) and t.over != (over := t.ended()):
                t.over = over
                t.name_it()
        there = {id: tiles[id] for id in now if id in tiles}
        tiles.clear()
        tiles.update(there)

    def drop(self, t: Tile) -> None:
        """It is not listed any more; if you were in it, the conversation is back."""
        t.remove_class("large")
        if t.has_focus_within:
            self.app.type()

    def fill(self, tiles: dict[str, Tile], id: str, b: BlockInfo) -> None:
        """Show a block in its tile, or in a new one."""
        t = tiles.get(id)
        if t is None or t.b is not b and not t.fill(b):
            tiles[id] = new = Tile(self.app, b)
            if t and t.has_class("large"):
                new.add_class("large")
            if t and t.has_focus:
                self.app.call_after_refresh(new.focus)

    def share(self) -> None:
        """The open tile has all the room; what plugins show above the message box gets a fifth, and a question what it needs."""
        app = self.app
        if not app.is_running:  # closing
            return
        box, most = app.base.query_one("#bottom"), max(0, app.lines_left("#dock") - 1)
        need = sum(w.outer_size.height + w.styles.margin.height for w in box.children)
        room = (
            min(most, need)
            if app.question(app.current)
            else min(app.size.height // 5, most - 2 if most > 4 else 0)
        )
        box.styles.max_height = room
        if (t := self.large) and t.plot and t.body.size.height:
            t.plot_in(t.body.size.height, True)

    def places(self) -> list[Widget]:
        """All on the screen that can have the keys: the open tile, and what plugins have put into a panel."""
        boxes = [self.app.base.query_one(x) for x in ("#top", "#pane", "#bottom")]
        return [w for box in boxes for w in box.query("*") if w.can_focus and w.is_on_screen]

    def enter(self) -> None:
        """Into the tile that was shown or that you were in last, or if there is none into the list below the message; from there back to the message."""
        places, dock = self.places(), self.app.base.query_one("#dock")
        if self.app.focused in places or self.app.focused is dock and not self.listed:
            self.app.type()
        elif self.large or self.listed:
            self.open_tile(
                self.large or max(self.listed.values(), key=lambda t: self.times.get(t.b["id"], 0))
            )
        elif places:
            places[0].focus()
        elif dock.rows:  # ty: ignore[missing-attribute]
            dock.enter()  # ty: ignore[missing-attribute]
        else:
            self.app.notify("there is no pane, agent or job to go to; /show FILE opens a pane")

    def step(self, n: int) -> None:
        """To the next place: from the conversation, or the tile that stands there, to the message box; -1: back. And round again."""
        prompt = self.app.base.query_one("#prompt")
        talk = [None] * (bool(self.app.blocks.get(self.app.current)) and not self.large)
        places = [*talk, *self.places(), prompt]
        at = places.index(self.app.focused) if self.app.focused in places else 0
        to = places[(at + n) % len(places)]
        self.app.type() if to is prompt else to.focus() if to else self.app.call(self.app.go_in)

    def open(self, b: BlockInfo) -> None:
        """A table of the conversation; leaving it closes it."""
        self.opened[b["id"]], self.from_ = b, self.app.top()
        self.app.draw_panels()
        self.open_tile(self.tiles[b["id"]])

    def come(self, asked: Asked, tile: Tile) -> None:
        """What you have asked for is there. If you have gone on meanwhile, as with esc, it does not open."""
        if self.asked and self.asked.name == asked.name and tile.is_attached:
            self.asked = None
            # if you write by now, it does not take the keys
            self.open_tile(tile, self.app.written == asked.text)

    def open_tile(self, tile: Tile, enter: bool = True) -> None:
        """In the place of the conversation, or of the one that was open. enter: it has the keys, or the first widget in it that takes some."""
        self.forget()
        if not (t := self.large):
            self.since[self.app.current] = time.time()
        elif t is not tile:
            self.release(t)
        self.new.discard(tile.b["id"])
        for t in self.tiles.values():
            t.set_class(t is tile, "large")
        self.app.base.add_class("large")
        tile.name_it()
        self.app.draw_panels()
        its = (w for w in tile.live.query("*") if w.can_focus) if tile.live else ()
        to = tile.live if tile.live and tile.live.can_focus else next(iter(its), tile)
        if enter:  # at once, so that it has the next key, however fast that comes: what was hidden takes none before it has its styles
            self.app.stylesheet.update(self.app.base)
            self.app.base.set_focus(to)

    def put_away(self) -> None:
        """The conversation again, where you were in it."""
        self.uncover()
        self.app.base.remove_class("large")
        self.app.type()
        self.app.draw_panels()

    def elsewhere(self) -> None:
        """You go to another agent: its conversation, or the tile of it that you had open."""
        self.forget()
        if t := self.large:
            self.release(t)
            if t.gone:
                t.remove_class("large")
        for t in self.panels.values():
            t.remove_class("large")

    def leave(self) -> None:
        """Back to the conversation, to another place in it: nothing covers it any more."""
        self.app.spot = 0, (None, 0), 0
        self.uncover()
        self.app.draw_panels()

    def uncover(self) -> None:
        self.forget()
        if t := self.large:
            t.remove_class("large")
            self.release(t)

    def release(self, t: Tile) -> None:
        """You leave the open tile. What you saw only in passing is not kept."""
        if not self.opened.pop(t.b["id"], None) and t.b.get("passing"):
            self.unshow(t)

    def unshow(self, t: Tile) -> None:
        t.b["closed"] = True
        t.remove_class("large")
        self.app.send("unshow", id=t.b["id"])

    def forget(self) -> None:
        """What you have asked for need not open any more."""
        a, self.asked = self.asked, None
        if a and a.passing:
            self.app.send("unshow", session=a.agent, name=a.name)

    def again(self, name: str, passing: bool = False) -> None:
        """You ask for it yourself: it opens at once, also if you have closed it, or as soon as it is there. passing: leaving closes it."""
        self.forget()
        self.asked = Asked(self.app.current, name, self.app.written, passing)
        self.shut.discard(f"panel-{name}")
        for b in self.app.pinned.get(self.app.current, {}).values():
            if b["pane"] == name:
                b["closed"] = False
        self.app.draw_panels()

    def close(self, tile: Tile) -> bool | None:
        """It stays closed until somebody shows it again, also in the next lane; the panel of a plugin in this window."""
        if self.opened.pop(id := tile.b["id"], None):  # back to where it stands in the conversation
            self.put_away()
            return self.app.call_after_refresh(self.back, id)
        if "panel" in tile.b:
            self.drop(tile)
            self.shut.add(id)
        else:
            self.unshow(tile)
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

    def line(self) -> tuple[Text, list[dict[str, Any]]] | None:
        """For the list below the message box. What is new is marked until you have opened it."""
        if not (tiles := [*self.listed.values()]):
            return None
        name = lambda t: Text(
            t.b.get("pane") or "", "cyan" if t.b["id"] in self.new else "underline" if t is self.large else ""
        )
        open_ = lambda t: name(t).on({"@click": f"app.open_pane({t.b['id']!r})"})
        line, room = Text("  ·  ", "dim").join(map(open_, tiles)), self.app.base.query_one("#dock").room  # ty: ignore[missing-attribute]
        if line.cell_len > room:
            # those that are new first, the last one before the others, and how many there are more
            first = sorted(tiles, key=lambda t: -self.times[t.b["id"]] if t.b["id"] in self.new else 0)
            ends = itertools.accumulate(name(t).cell_len + 5 for t in first)
            n = max(1, sum(end - 5 + len(f"  +{len(first)}") <= room for end in ends))
            line = Text("  ·  ", "dim").join(map(open_, first[:n])).append(f"  +{len(first) - n}", "dim")
        rows = [
            {
                "id": t.b["id"],
                "text": Text("● " if t.b["id"] in self.new else "  ", "cyan")
                .append_text(name(t))
                .append_text(t.more),
                "do": lambda t=t: self.open_tile(t),
                "stay": True,
                "first": t is self.large,
                "keys": {
                    "y": ("copy", t.copy),
                    "q": ("quote", t.quote),
                    "delete": ("close", lambda t=t: self.close(t)),
                },
            }
            for t in tiles
        ]
        return line, rows
