"""The pane beside the conversation: what an agent shows under a name stays there and follows. One tile each, reached with ctrl+down."""
import csv
import io
import json
import os
import re
import time
from pathlib import Path

from rich.cells import cell_len, set_cell_size
from rich.table import Table as Lines
from rich.text import Text
from textual.containers import Vertical, VerticalScroll
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static

from lane.core.box import open_own

from . import api
from .choices import Choices, cut, safe
from .code import grid
from .curves import Curves
from .find import Texts, marks
from .lines import Lines as Drawn
from .lines import Page, flat

GAP = 2
LEAST = 10  # rows of a log or a table that is longer, however many there are


def words(x):
    """A cell as text on one line."""
    if isinstance(x, float):
        return f"{x:,.4g}" if abs(x) < 9999.5 else f"{x:,.0f}"
    return "" if x is None else safe(" ".join(str(x).split()))


def number(x):
    """What a cell counts, None if it is no number. In a text, such as 3.10 from a CSV file, it stays as it was written."""
    try:
        return float(x) if type(x) in (int, float, str) else None
    except (ValueError, OverflowError):
        return None


def numeric(rows, i):
    """Are there only numbers in this column?"""
    given = [r[i] for r in rows if r[i] not in (None, "")]
    return bool(given) and all(number(x) is not None for x in given)


def fit(text, width, right=False):
    """Exactly so wide on the screen, where some characters take two columns."""
    n = cell_len(text)
    return set_cell_size(text, width - 1) + "…" if n > width else " " * (width - n) + text if right else text + " " * (width - n)


def widths(columns, rows, room):
    """How wide each column is: as wide as its cells, or if there is no room for that, the widest give way first."""
    want = [max([cell_len(c) + 1, *(cell_len(words(r[i])[:500]) for r in rows)]) for i, c in enumerate(columns)]
    room -= GAP * (len(columns) - 1)
    most = max(want, default=1)
    while most > 6 and sum(min(w, most) for w in want) > room:
        most -= 1
    return [min(w, most) for w in want]


def fitting(wide, room):
    """How many of these columns have room, one at least."""
    n = 0
    while n < len(wide) and room >= wide[n]:
        room -= wide[n] + GAP
        n += 1
    return max(1, n)


class Few:
    """A table in the conversation, for Rich: its first rows, the columns there is room for, and how many more there are."""

    def __init__(self, b, most=12):
        self.b, self.rows = b, b["rows"][:most]

    def __rich_console__(self, console, options):
        columns = [words(c) for c in self.b["columns"]]
        n = fitting([min(w, 14) for w in widths(columns, self.rows, 10**6)], options.max_width)  # a wide one may be folded
        yield grid([Text(c) for c in columns[:n]], [[Text(cut(words(x), 200)) for x in r[:n]] for r in self.rows], [numeric(self.rows, i) for i in range(n)])
        more = [f"{m:,} more {what}" for m, what in ((len(columns) - n, "columns"), (self.b["total"] - len(self.rows), "rows")) if m > 0]
        if more:
            yield Text(f"{', '.join(more)}; enter opens it", "dim")


def prepared(rows, columns):
    """(the rows, which columns hold numbers, the texts to search in)"""
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != len(columns) for r in rows):
        raise ValueError("these are the rows of another table")
    return rows, [numeric(rows, i) for i in range(len(columns))], Texts("\n".join(map(words, r)) for r in rows)


class Rows(Choices):
    """The rows of a table; the first line is its head. Letters narrow it, shift+↑ and shift+↓ sort by the chosen column."""

    head = 1

    def __init__(self, b):
        super().__init__(self.line)
        self.query_, self.by, self.column, self.first = "", None, 0, 0  # first: the first column you see
        self.fill(b)

    def fill(self, b, loaded=None):
        """New values; what you have searched, sorted and chosen stays."""
        columns, row, n = [words(c) for c in b["columns"]], self.row, self.order[self.at] if self.rows else 0
        before = getattr(self, "columns", columns)
        self.columns, self.total = columns, b["total"]
        self.all, self.numeric, self.texts = loaded or prepared(b["rows"], self.columns)
        self.wide = 0, []
        if before != columns:
            at = {c: i for i, c in enumerate(columns)}
            self.by = (at[before[self.by[0]]], self.by[1]) if self.by and before[self.by[0]] in at else None
            self.column, self.first = at.get(before[self.column], 0), 0
        if row is not None and self.all[n : n + 1] != [row]:  # it stands elsewhere now, or something in it has changed
            same = [i for i, r in enumerate(self.all) if r == row][:1] or [i for i, r in enumerate(self.all) if before == columns and r and r[0] == row[0]]
            n = same[0] if len(same) == 1 else n
        self.pick(n)

    def pick(self, stay=None):
        """The rows that fit, in the order you have asked for. stay: the number of the row that stays the chosen one."""
        some, q = range(len(self.all)), self.query_.lower().split()
        if q:
            some = self.texts.having(q)
        if self.by:
            i, down = self.by
            key = (lambda n: number(self.all[n][i])) if self.numeric[i] else (lambda n: str(self.all[n][i]).lower())
            given = {n: k for n in some if self.all[n][i] not in (None, "") and (k := key(n)) == k}  # nan is not
            some = [*sorted(given, key=given.get, reverse=down), *(n for n in some if n not in given)]
        self.order, at = [*some], 0
        if stay is not None and (self.at or self.parent and self.parent.has_class("large")):  # else you have chosen none, and see the first ones
            at = self.order.index(stay) if stay in self.order else min(self.at, max(0, len(self.order) - 1))
            self.top += at - self.at if self.top else 0
        self.show([self.all[n] for n in self.order], at, keep=at > 0)

    def render_line(self, y):
        if y:
            return super().render_line(y)
        head = Text(no_wrap=True)
        for i, w in self.seen():
            c = self.columns[i]
            sign = ("↓" if self.by[1] else "↑") if self.by and self.by[0] == i else ""
            c = fit(c, min(cell_len(c), max(1, w - len(sign)))) + sign
            head.append(fit(c, w, self.numeric[i]), "bold underline" if i == self.column and self.parent.has_focus else "bold").append(" " * GAP)
        return Strip(head.render(self.app.console)).adjust_cell_length(self.size.width).apply_style(self.rich_style)

    def columns_wide(self):
        """The widths of the columns, from the first and the last rows: those of 10,000 would take long."""
        if self.wide[0] != self.size.width:
            self.wide = self.size.width, widths(self.columns, [*self.all[:200], *self.all[-200:]], self.size.width)
        return self.wide[1]

    def seen(self):
        """[(column, width)] from the first one on that is needed to see the chosen one."""
        wide = self.columns_wide()
        self.first = min(self.first, self.column)
        while self.first + fitting(wide[self.first :], self.size.width) <= self.column:
            self.first += 1
        return [*enumerate(wide)][self.first : self.first + fitting(wide[self.first :], self.size.width) + 1]  # the last one is cut by the edge

    def line(self, row, chosen, width):
        out, q = Text(no_wrap=True, style="reverse" if chosen and self.parent.has_focus else ""), self.query_.lower().split()
        for i, w in self.seen():
            cell = Text(fit(words(row[i])[:500], w, self.numeric[i]))
            for a, b in marks(cell.plain, q) if q else ():
                cell.stylize("bold yellow", a, b)
            out.append_text(cell).append(" " * GAP)
        return out

    def on_click(self, event):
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

    def sort(self, i, down):
        self.column, self.by = i, (i, down)
        self.pick()


class Beside(VerticalScroll, can_focus=False):
    """The column beside the conversation."""

    def on_resize(self):
        self.app.pane.share()


class Scrolled(VerticalScroll, can_focus=False):
    """What is no table."""

    def watch_scroll_y(self, old, new):
        super().watch_scroll_y(old, new)
        self.parent.catch_up()


class Tile(Vertical, can_focus=True):
    """A title and what is shown under it."""

    lost = False  # the file with all rows cannot be read
    held = False  # a log that you have scrolled back in is as it was, and has gone on since
    plot, room = None, (None, False)  # the curves it shows; the lines they may take, and whether they take them all
    over = False  # whether it shows a job that has ended

    def __init__(self, app, b):
        super().__init__(classes="tile")
        self.app_, self.agent = app, app.current  # before it is mounted, too
        self.head, self.body, self.b = Static(markup=False, classes="head"), None, {}
        self.inside, self.record, self.full, self.row = Page(markup=False), Static(markup=False), VerticalScroll(can_focus=False, classes="record"), None
        self.fill(b)

    def compose(self):
        yield self.head
        if self.table:
            yield self.body
        else:
            with self.body:
                yield self.inside
        with self.full:
            yield self.record

    def fill(self, b):
        """Show this now. False: it is of another kind and needs another tile."""
        if self.b and (self.b["kind"] == "table") != (b["kind"] == "table"):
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
                self.draw()
        self.name_it()
        return True

    def draw(self):
        title, inner, *_ = api.app.look(self.b)
        old, self.inside.data, self.plot = self.inside.visual, self.b, inner if isinstance(inner, Curves) else None
        if self.plot:
            self.plot.room = self.room
        now = self.app_.text_of(self.b) if isinstance(inner, Widget) else inner if inner is not None else title
        self.inside.update(now if self.plot else Drawn(self.app_, [*flat(now)], lambda x: x, {}))
        self.body = self.body or Scrolled()
        if self.body.is_anchored != bool(self.b.get("end")) or self.body._anchor_released:  # a log stays at its end until you scroll back
            self.body.anchor(bool(self.b.get("end")))
        if (y := round(self.body.scroll_y)) and not self.b.get("end") and isinstance(old, Drawn) and not self.plot:  # what you read may stand elsewhere now
            self.app_.call_after_refresh(lambda: self.body.scroll_to(y=self.inside.visual.now(old, y), animate=False))

    @property
    def back(self):
        """Whether you have scrolled back in a log."""
        return bool(self.b.get("end")) and self.body._anchor_released and self.body.scroll_y < self.body.max_scroll_y

    def catch_up(self):
        if self.held and not self.back:
            self.held = False
            self.draw()
            self.name_it()

    def plot_in(self, lines, all=False):
        """Draw the curves again if they have other room now."""
        if self.room != (lines, all):
            self.room = self.plot.room = lines, all
            self.inside.update(self.plot)

    def load(self, b):
        """All rows, beside the interface: they come in a file, so that nobody else has to handle them."""
        home = self.app_.home
        try:
            with open_own(home / "s" / self.agent / "tables" / Path(b["all"]).name, "r", Path(os.path.realpath(home))) as f:
                got = prepared(json.load(f), b["columns"])
        except (OSError, ValueError, TypeError, IndexError):  # it was replaced just now and comes again, or is gone
            self.app_.call_from_thread(self.loaded, b, None)
            return
        self.app_.call_from_thread(self.loaded, b, got)

    def loaded(self, b, got):
        if self.b is b:
            self.lost = got is None
            if got:
                self.body.fill(b, got)
            self.name_it()

    @property
    def table(self):
        return self.body if isinstance(self.body, Rows) else None

    def hints(self):
        """What keys do here, for the line above the message box."""
        search = [("type", "search"), ("←→", "column"), ("shift+↑↓", "sort")] if self.table else []
        return [("enter", "small" if self.has_class("large") else "large"), *search, ("ctrl+x", "copy"), ("delete", "close")]

    def ended(self):
        """Is it the output of a job that does not run any more?"""
        path, app = Path(self.b.get("follows") or ""), self.app_
        return path.parent.name == "out" and path.parents[2:3] == (app.home / "s",) and not any(j["path"] == str(path) for s in app.sessions.values() for j in s.get("jobs", []))

    def name_it(self):
        name, more, t = self.b.get("pane") or self.b.get("title") or "", Text(), self.table
        if self.b.get("trouble"):
            more.append(f"  {self.b['trouble']}", "not bold red")
        elif self.over:
            more.append("  ended", "not bold dim")
        if t:
            some = f"{len(t.rows):,} of {t.total:,}" if len(t.rows) != t.total else f"{t.total:,}"
            more.append(f"  {some} rows{', the others are lost' if self.lost else ''}", "not bold dim")
            if t.query_:
                more.append(f"  {t.query_}▏", "not bold yellow")
        elif self.b.get("last"):
            more.append(f"  the last {self.b['last']} lines", "not bold dim")
        if self.held:
            more.append("  new lines below", "not bold dim")
        if self.size and name == self.b.get("follows"):
            name = cut(name, max(20, self.size.width - more.cell_len), end=True)
        if not self.has_focus and self is next(iter(self.app.pane.tiles.values()), None):
            more.append("  ctrl+↓", "not bold dim")
        self.head.update(Text(name, "bold", no_wrap=True, overflow="ellipsis").append_text(more))
        r = t and self.has_class("large") and t.rows and t.rows[t.at]
        self.full.display = bool(r)
        if r:
            grid = Lines.grid(padding=(0, GAP))
            for c, x in zip(t.columns, r, strict=True):
                grid.add_row(Text(c, "dim"), Text("" if x is None else safe(x)))
            self.record.update(grid)
            if self.row != (row := (t.at, t.by, t.query_)):  # you went to another one; what is in it may change while you read
                self.row = row
                self.full.scroll_home(animate=False)

    def on_focus(self):
        self.app.pane.times[self.b["id"]] = time.time()  # also when you leave it
        self.name_it()
        self.body.refresh()

    on_blur = on_focus

    def on_resize(self):
        self.name_it()
        self.app.pane.share()

    def on_click(self):
        self.focus()

    def on_key(self, event):
        if self.app.late(self, event):
            return
        t, k, pane = self.table, event.key, self.app.pane
        page = max(1, self.body.size.height - 2)
        moves = {"up": -1, "down": 1, "pageup": -page, "pagedown": page, "home": -(10**9), "end": 10**9}
        if k == "enter":
            pane.enlarge(self)
        elif k in ("tab", "shift+tab"):
            pane.step(1 if k == "tab" else -1)
        elif k == "delete":
            pane.close(self)
        elif k == "escape":
            if t and t.query_:
                t.query_ = ""
                t.pick()
            elif self.b["id"] in pane.opened:
                pane.close(self)
            elif self.has_class("large"):
                pane.enlarge(self)
            else:
                self.app.type()
        elif k == "ctrl+x":
            self.app.copy_to_clipboard(self.text())
            self.app.notify("copied")
        elif k in moves:
            if t and k in ("pageup", "pagedown") and self.full.display and (self.full.scroll_y > 0 if k == "pageup" else self.full.scroll_y < self.full.max_scroll_y):
                self.full.scroll_relative(y=max(1, self.full.size.height - 1) * (1 if k == "pagedown" else -1), animate=False)
            elif t:
                t.move(moves[k])
            else:
                self.body.scroll_relative(y=max(-(10**6), min(moves[k], 10**6)), animate=False)
        elif t and k in ("left", "right"):
            t.column = (t.column + (1 if k == "right" else -1)) % len(t.columns)
            t.refresh()
        elif t and k in ("shift+up", "shift+down"):
            t.sort(t.column, k == "shift+down")
        elif t and (k == "backspace" or event.is_printable):
            t.query_ = t.query_[:-1] if k == "backspace" else t.query_ + event.character
            t.pick()
        elif k == "question_mark":
            self.app.press(k)
        else:
            return
        event.stop(), event.prevent_default()
        self.name_it()

    def text(self):
        """What you copy: the rows you see as CSV, or the text."""
        if not self.table:
            text = self.app.text_of(self.inside.data)
            m = re.fullmatch(r"(`{3,})\n(.*)\n\1", text, re.DOTALL)  # a log or an output as a whole
            return m[2] if m and m[1] not in m[2] else text
        out = io.StringIO()
        csv.writer(out, lineterminator="\n").writerows([self.table.columns, *self.table.rows])
        return out.getvalue()


class Pane:
    """The tiles of the agent on screen, below the panels of plugins. Your place in a tile is yours, whatever changes in it. Only what somebody
    shows moves the pane, and only while you are not in it; coming back you are in what was shown since you left, else in the tile you left."""

    def __init__(self, app):
        self.app, self.tiles, self.opened = app, {}, {}
        self.times, self.new = {}, None  # {id: when you were in it last, or it was shown}; the one that is to be in sight
        self.shared = []  # the tiles and how high they can be

    def shown(self, session, id):
        self.times[id] = time.time()
        if session == self.app.current and not isinstance(self.app.focused, Tile):
            self.new = id

    def follow(self):
        """The tiles as they should be now."""
        here = self.app.blocks.get(self.app.current, {})
        self.opened = {id: b for id, b in self.opened.items() if id in here}
        now = {**self.opened, **{id: b for id, b in self.app.pinned.get(self.app.current, {}).items() if not b.get("closed")}}
        for id in [x for x in self.tiles if x not in now]:
            t, near = self.tiles[id], self.near(self.tiles[id])
            del self.tiles[id]
            if t.has_class("large"):
                self.enlarge(t, False)
            if t.has_focus:
                self.app.base.set_focus(near) if near else self.app.type()
        for id, b in now.items():
            self.app.safely(self.lay, id, b, what=f"pane {b.get('pane') or id}")
            if (t := self.tiles.get(id)) and t.over != (over := t.ended()):
                t.over = over
                t.name_it()
        if t := self.tiles.get(self.new):
            self.new = None
            if self.app.base.has_class("large"):
                self.enlarge(t, False)
            self.app.call_after_refresh(t.scroll_visible, animate=False)
        return [self.tiles[id] for id in now if id in self.tiles]

    def near(self, tile):
        """The one after it, or before it if it is the last."""
        there = [*self.tiles.values()]
        at = there.index(tile)
        return next(iter(there[at + 1 :] or there[:at][-1:]), None)

    def lay(self, id, b):
        """Show a block in its tile, or in a new one."""
        t = self.tiles.get(id)
        if t is None or t.b is not b and not t.fill(b):
            self.tiles[id] = new = Tile(self.app, b)
            if t and t.has_class("large"):
                self.enlarge(new, True)
            if t and t.has_focus:
                self.app.call_after_refresh(new.focus)

    def share(self):
        """Logs and tables get along with the room there is, so that all are in sight: small ones have the height they need, the others the
        same part of the rest. What makes no sense in part keeps its height; only curves are never higher than all of the room, and fill it when large.
        Below the conversation the pane has less than half of the window, in a low one what LaneApp.lines_left() says, and there no tile is higher than it."""
        app, tiles = self.app, [t for t in self.tiles.values() if t.is_attached]
        if not app.is_running:  # closing
            return
        bottom, large, high = app.base.query_one("#bottom"), app.base.has_class("large"), lambda w: w.outer_size.height + w.styles.margin.height
        box = tiles[0].parent if tiles else bottom
        others, most = sum(high(w) for w in box.children if w not in tiles), max(0, app.lines_left("#dock") - 1)  # without the line of your message at the top
        room = min(app.size.height * 45 // 100 if tiles and box is bottom else app.size.height // 5, most - 2 if most > 4 else 0)
        if app.question(app.current):  # that says itself how long it is
            room = max(room, min(most, others + 1))
        bottom.styles.max_height = most = None if large and app.base.has_class("below") else room
        bottom.set_class(most == 0, "none")

        def fit(t, h):
            t.styles.max_height, t.body.styles.max_height = h - 1, h - 2  # without its title and the empty line below it

        for t in tiles:
            some = t.table or t.plot or t.b.get("end")
            if t.styles.has_rule("max_height") and (t.has_class("large") or box is not bottom and not some):
                t.styles.max_height = t.body.styles.max_height = None
            if t.has_class("large") and t.plot and t.body.size.height:
                t.plot_in(t.body.size.height, True)
        if not tiles or large:
            return
        whole = max(3, most - 1) if box is bottom else box.size.height
        room = whole - others
        for t in [t for t in tiles if t.plot]:
            fit(t, h := min(max(8, room), max(3, whole)))
            t.plot_in(h - 2)
        need = {t: 2 + (len(t.table.rows) + 1 if t.table else t.body.virtual_size.height) for t in tiles if t.table or t.b.get("end") and t.body.virtual_size.height}
        for t in tiles if box is bottom else ():
            if t not in need and not t.plot:
                fit(t, whole)
        room -= sum(high(t) for t in tiles if t not in need)
        for n, t in enumerate(sorted(need, key=need.get)):
            h = max(LEAST, room // (len(need) - n))  # one that needs less may grow so far, and then this is asked again
            room -= min(h, need[t])
            fit(t, min(h, whole) if box is bottom else h)
        if (now := [(t, t.styles.max_height) for t in tiles]) != self.shared:  # the one that has the keys stays in sight
            self.shared = now
            app.call_after_refresh(lambda: isinstance(app.focused, Tile) and app.focused.scroll_visible(animate=False))

    def places(self):
        """All that can have the keys: tiles, and what plugins have put into a panel."""
        boxes = [self.app.base.query_one(x) for x in ("#top", "#right", "#bottom")]
        return [w for box in boxes for w in box.query("*") if w.can_focus and w.is_on_screen]

    def enter(self):
        """Into the pane, or if there is none into the list below the message; from there back to the message."""
        places, dock = self.places(), self.app.base.query_one("#dock")
        if self.app.focused in (places or [dock]):
            self.app.type()
        elif places:
            max(reversed(places), key=lambda w: self.times.get(w.b["id"], 1) if isinstance(w, Tile) else 0).focus()
        elif dock.rows:
            dock.enter()
        else:
            self.app.notify("there is no pane, agent or job to go to; /show FILE opens a pane")

    def step(self, n):
        """To the next place: from the conversation into the pane, through all that is in it, and to the message box; -1: back. And round again."""
        prompt, talk = self.app.base.query_one("#prompt"), [None] * bool(self.app.blocks.get(self.app.current))
        places = [*talk, *self.places(), prompt]
        at = places.index(self.app.focused) if self.app.focused in places else 0
        to = places[(at + n) % len(places)]
        self.app.type() if to is prompt else to.focus() if to else self.app.call(self.app.go_in)

    def open(self, b):
        """A table of the conversation, large; leaving it closes it."""
        self.opened[b["id"]], self.from_ = b, self.app.top()
        self.app.draw_panels()
        tile = self.tiles[b["id"]]
        self.enlarge(tile, True)
        self.app.call_after_refresh(tile.focus)

    def leave(self):
        """Back to the conversation, to another place in it: nothing covers it any more."""
        self.opened.clear()
        self.app.spot = 0, (None, 0), 0
        for t in self.tiles.values():
            if t.has_class("large"):
                self.enlarge(t, False)
        self.app.draw_panels()

    def again(self, name):
        """You ask for it yourself: it comes at once, also if you have closed it."""
        for id, b in self.app.pinned.get(self.app.current, {}).items():
            if b["pane"] == name:
                b["closed"] = False
                self.shown(self.app.current, id)
        self.app.draw_panels()

    def close(self, tile):
        """It stays closed, also in the next lane, until somebody shows it again."""
        if self.opened.pop(id := tile.b["id"], None):  # back to where it stands in the conversation
            self.enlarge(tile, False)
            self.app.draw_panels()
            return self.app.call_after_refresh(self.back, id)
        tile.b["closed"] = True
        self.app.send("unshow", id=id)
        self.app.draw_panels()

    def back(self, id):
        self.app.back_to(*self.from_)
        if w := self.app.widget(id):
            w.focus(scroll_visible=False)
        else:
            self.app.type()

    def enlarge(self, tile, on=None):
        on = not tile.has_class("large") if on is None else on
        for t in self.tiles.values():
            t.set_class(on and t is tile, "large")
        self.app.base.set_class(on, "large")
        tile.name_it()
        self.app.show_keys()
        self.share()
        if not on:  # there are others above it again
            self.app.call_after_refresh(lambda: tile.has_focus and tile.scroll_visible(animate=False))
