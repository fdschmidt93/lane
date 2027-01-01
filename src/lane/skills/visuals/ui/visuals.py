"""Charts and pages that live in the conversation and the pane, and formulas and diagrams in what agents write, drawn by tg. Without it, or on a terminal
without pictures, lane's own drawing counts."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import html
import io
import itertools
import json
import os
import shutil
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

from _charts import Chart, Charts
from _dress import dressed
from _set import Drawing, Setter
from _tg import (
    VERSION,
    Event,
    Tg,
    View,
    bare,
    blocked,
    fetch,
    lacks,
    offered,
    program,
    there,
    version,
    walled,
)
from rich.console import Console, ConsoleOptions, Group, RenderableType
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.color import Color
from textual.geometry import Region, Size
from textual.strip import Strip
from textual.widget import Widget
from textual.worker import Worker

from lane.core.box import open_own
from lane.core.wire import BlockInfo
from lane.live import charts
from lane.ui import images
from lane.ui.api import app, command, fence, render
from lane.ui.choices import cut, safe
from lane.ui.code import highlight

seen: dict[str, Visual] = {}  # {id of a block: Visual}
tgs: dict[str, Tg] = {}  # {"files" or "web": Tg}
running: set[str] = set()  # those of them that run or start
orders = itertools.count()
asked: list[Worker | None] = []  # the question whether to download tgk
broken: dict[str, str] = {}  # {"files" or "web": why it does not run here}
wall: list[str] = []  # why there can be no wall around it here


def tg(kind: str) -> Tg:
    """The tg for what needs files of the project, which has no network, or for what comes from the web, which sees no file. It has the network only if agents have it."""
    if kind not in tgs:
        net = kind == "web" and app.settings.get("sandbox") in ("off", "on")
        tgs[kind] = Tg(
            walled(program(app.settings.get("userDir")), app.root if kind == "files" else None, net),  # ty: ignore[invalid-argument-type]
            theme(),
            lambda: wake(kind),
        )
    return tgs[kind]


def theme() -> dict[str, str]:
    g = app.drawn_on
    return {"scheme": "light" if g.light else "dark", **({"background": g.back.hex6} if g.back else {})}


def colours(_: object = None) -> None:
    """The terminal may have others now: all that has been drawn is drawn anew."""
    for kind, t in tgs.items():
        if t.theme != theme():
            t.dress(theme())
            for v in [v for v in seen.values() if v.view and v.kind == kind]:
                v.view.changed()


def wake(kind: str) -> None:
    if kind in broken:  # found out after this one got its place
        app.call_later(without, kind)
    elif kind not in running:
        running.add(kind)
        app.call(run, kind)


async def run(kind: str) -> None:
    """As long as somebody wants something of it. If it ends by itself, it begins again; if it does so at once, lane draws without it."""
    began, why = time.monotonic(), None
    try:
        t, user = tgs[kind], Path(app.settings["userDir"])
        why = await asyncio.to_thread(lacks, t.command[-1])
        if not why and not wall and (held := await asyncio.to_thread(blocked, t.command)):
            wall.append(held)
            said(user) is None and app.call(unwalled)
        if wall and said(user):
            t.command = bare(t.command[-1], user / "tgk/home")
        elif wall:
            why = f"its sandbox cannot be put up ({wall[0]}); /tgk asks whether to go without"
        began = time.monotonic()
        why = why or await t.run(images.cell())
    except OSError as e:
        why = str(e)
    finally:
        running.discard(kind)
    if (
        why
        and not tgs[kind].hung
        and time.monotonic() - began < 3
        and not any(v.view and v.view.png for v in seen.values() if v.kind == kind)
        and not any(d.png for d in drawings.values())
    ):
        broken[kind] = why
        without(kind)
    elif why:
        tgs[kind].next()


def without(kind: str) -> None:
    """lane draws itself what this tg was to draw."""
    for v in [v for v in seen.values() if v.view and v.kind == kind and not v.wrong and kind in broken]:
        v.failed(f"tg does not work here: {broken[kind]}")


def own(path: str | Path, folder: Path | None = None) -> bytes:
    """What is in a file that a block names: only one of lane's own conversations, or of this folder, as an agent may write any name there and gets to see the picture."""
    with open_own(path, "rb", Path(os.path.realpath(folder or app.home / "s"))) as f:
        return f.read()


class Visual:
    """What is drawn of one block, wherever it stands: in the conversation, in the pane, or on the whole screen, one at a time."""

    def __init__(self, b: BlockInfo) -> None:
        self.id, self.size = b["id"], (0, 0)
        self.b: BlockInfo = None  # ty: ignore[invalid-assignment]
        self.numbers: list[int] = []  # in the terminal, that of the picture on the screen first
        self.view: Chart | View | None = None
        self.seats: list[Live] = []
        self.option: dict[str, Any] = None  # ty: ignore[invalid-assignment]
        kept = b.get("stand") or {}
        self.stand: dict[str, Any] = {
            "zoom": kept.get("zoom", []),
            "hidden": kept.get("hidden", []),
            "at": None,
        }
        self.wrong, self.fails = "", 0
        self.used: float = 0
        self.page: dict[str, str] = {}
        self.console: list[str] = []

    @property
    def chart(self) -> bool:
        return self.b["kind"] in ("chart", "curves")

    @property
    def kind(self) -> str:
        return web(self.b)

    def fill(self, b: BlockInfo) -> None:
        old, self.b = self.b, b.copy()
        if old and all(old.get(k) == b.get(k) for k in ("option", "stamp", "url", "path", "file", "lines")):
            return
        self.wrong, self.option = "", self.whole() if self.chart else None  # ty: ignore[invalid-assignment]
        if old and self.view:
            if self.chart and self.option.get("dataZoom") != (old.get("option") or {}).get("dataZoom"):
                self.view.stand = self.view.stand | {"zoom": []}  # the agent has zoomed  # ty: ignore[invalid-assignment]
            self.view.reload() if b.get("file") and not self.drawing else self.view.changed()

    def whole(self) -> dict[str, Any] | None:
        """The option with all of its points."""
        b, o = self.b, self.b.get("option")
        if b["kind"] == "curves":  # as lanes before this one wrote it
            return {
                "xAxis": {"name": b.get("x") or ""},
                "yAxis": {},
                "series": [{"type": "line", "name": x["name"], "data": x["points"]} for x in b["lines"]],
            }
        try:
            return (
                json.loads(own(app.folder(app.current) / "tables" / Path(b["all"]).name))
                if b.get("all")
                else o
            )
        except (OSError, ValueError):  # replaced just now, or gone: the block has some of them
            return o

    def spec(self) -> dict[str, str]:
        """A page, as tg takes it."""
        b = self.b
        if b.get("url"):
            return {"url": b["url"] if "://" in b["url"] else f"http://{b['url']}"}
        f = Path(b.get("path") or b["file"])
        if b.get("file") and not self.drawing:
            return {"url": f.as_uri()}
        try:
            return {
                f.suffix[1:].lower(): own(f, app.root if b.get("file") else app.home / "s").decode(
                    errors="replace"
                )
            }
        except OSError as e:
            return {"html": f"<p>{html.escape(str(e))}"}

    @property
    def seat(self) -> Live | None:
        """The one widget that it is drawn for: the large one, else the one that came last. This order is fixed, so none takes it from another and back."""
        return max(self.seats, key=lambda s: (s.large, s.order), default=None)

    def fit(self, cols: int, rows: int) -> None:
        if self.view is None:
            self.numbers, t, name = (
                self.numbers or [images.number(app), images.number(app)],
                tg(self.kind),
                f"v{abs(hash(self.id)) % 10**12}",
            )
            if self.chart:
                self.view = Chart(
                    t.views.get("charts") or Charts(t),  # ty: ignore[invalid-argument-type]
                    name,
                    lambda: dressed(self.option, app.drawn_on.light, app.drawn_on.curves),
                    self.drawn,
                    self.moved,
                    self.failed,
                )
                self.view.stand = self.stand
            else:
                self.view = View(t, name, self.spec, self.drawn, self.told, self.failed)
        self.view.fit(cols, rows)

    def leave(self, seat: Live) -> None:
        """Without a widget its picture stays, for the next one: a block may get another widget at any time."""
        self.seats.remove(seat)
        if self.seats:
            self.seat.refresh()
        elif self.view and not any(
            self.id in blocks for blocks in (*app.blocks.values(), *app.pinned.values())
        ):
            self.view.close()
            seen.pop(self.id, None)
        elif self.view and not self.chart:
            self.view.still()

    def drawn(self, png: str, cols: int, rows: int, ready: Callable[[], None]) -> None:
        self.numbers.reverse()
        images.give(app, self.numbers[0], png, cols, rows, ready)
        other, self.size = self.size != (cols, rows), (cols, rows)
        for s in self.seats:
            s.refresh(layout=self.drawing and other)

    def says(self) -> None:
        """What stands below it is another now."""
        for s in self.seats:
            s.refresh(Region(0, s.size.height - 1, s.size.width, 1))

    @property
    def drawing(self) -> bool:
        """An SVG is as large as it says, and has nothing to say below it."""
        return str(self.b.get("path") or self.b.get("file") or "").endswith(".svg")

    def told(self, e: Event) -> None:
        kind = e["event"]
        if kind == "console":
            self.console = [*self.console[-19:], f"{e['level']}: {safe(str(e['text']))}"]
        elif kind == "page":
            self.page |= {
                k: safe(str(e[k])) for k in ("url", "title") if k in e and not str(e[k]).startswith("about:")
            }
        elif kind == "hover":
            self.page["link"] = safe(str(e.get("link") or ""))
        elif (
            kind == "clipboard" and self.seat and self.seat.inside and time.monotonic() - self.used < 2
        ):  # you have just pressed something in it
            app.copy_to_clipboard(str(e["text"]), "the page has copied something")
        elif kind == "dialog":
            (
                self.view.do("dialog", accept=e["kind"] == "alert"),
                app.notify(safe(str(e["message"]))[:300], title="the page says", markup=False),
            )
        elif kind == "menu":
            app.call(self.choose, e["items"])
        self.says()

    def moved(self, stand: dict[str, Any]) -> None:
        self.stand = stand
        kept = {"zoom": stand["zoom"] if self.limits() else [], "hidden": stand["hidden"]}
        if any(kept.values()) or self.b.get("stand"):
            app.pane.keep(self.b, kept)
        self.says()

    async def choose(self, items: list[dict[str, Any]]) -> None:
        self.view.do(
            "menu",
            item=await app.pick(
                "", [(i["id"], safe(str(i["label"]))) for i in items if i.get("enabled", True)]
            ),
        )

    def failed(self, why: str) -> None:
        """lane's own drawing takes its place, and the agent hears why."""
        self.wrong, self.fails = why, self.fails + 1
        app.say(
            f"the visual {self.b.get('pane') or self.b.get('title') or ''} cannot be drawn: {safe(why)[:500]}",
            f"visual {self.id}: {why[:80]}",
        )
        if "pane" in self.b:
            app.pinned[app.current][self.id] = {**app.pinned[app.current][self.id]}
            app.stale = True
        else:
            app.dirty[self.id] = app.blocks[app.current].get(self.id, self.b)

    # -- what you see of it ---------------------------------------------------------------------------------------------
    def limits(self) -> tuple[float, float] | None:
        """(from, to) of what you see of x, None if it is all."""
        z = next(iter(self.stand.get("zoom") or []), None)
        return (z[2], z[3]) if z and (z[0] > 0 or z[1] < 100) and None not in z[2:] else None

    def named(self, x: float) -> str | float:
        names = charts.names(self.option, "xAxis", self.option["series"][0])
        return (
            names[int(x)]
            if names and 0 <= int(x) < len(names)
            else float(f"{x:.6g}")
            if isinstance(x, float)
            else x
        )

    def part(self) -> dict[str, Any]:
        """The option with only what you see."""
        at, off = self.limits(), self.stand.get("hidden") or []
        keep = lambda s: [
            p
            for p in s.get("data") or []
            if not at
            or not isinstance(p, list)
            or not isinstance(p[0], (int, float))
            or at[0] <= p[0] <= at[1]
        ]
        return {
            **self.option,
            "series": [{**s, "data": keep(s)} for s in self.option["series"] if s.get("name") not in off],
        }

    def state(self) -> dict[str, Any]:
        if not self.chart:
            mine, now = self.b.get("url") or self.b.get("file") or self.b["path"], self.page.get("url") or ""
            return {
                "url": now if now and now != "file://" + quote(mine) else mine,
                **({"title": self.page["title"]} if self.page.get("title") else {}),
                **({"console": self.console} if self.console else {}),
            }
        out, some = {}, self.part()
        t = charts.table(some) if some["series"] else None
        if (
            at := [r[0] for r in t["rows"]] if t else [self.named(x) for x in self.limits() or ()]
        ):  # there may be nothing where you have zoomed
            out |= {"x": [at[0], at[-1]], "zoomed": bool(self.limits())}
        x, y = self.stand.get("at"), self.stand.get("y")
        if x is not None and y is not None:
            out["pointer"] = {"x": self.named(x), "y": float(f"{y:.4g}")}
            near = {
                s.get("name"): min(
                    (
                        p
                        for p in charts.pairs(s)
                        if isinstance(p[0], (int, float)) and isinstance(p[1], (int, float))
                    ),
                    key=lambda p: abs(p[0] - x),
                    default=None,
                )
                for s in some["series"]
            }
            if near := {k: p for k, p in near.items() if k and p}:
                out["pointer"]["nearest"] = min(near, key=lambda k: abs(near[k][1] - y))
        if self.stand.get("hidden"):
            out["hidden"] = self.stand["hidden"]
        read = {"lane": {k: self.b[k] for k in ("damaged",) if k in self.b}}
        return {**out, "text": charts.said({**some, **read}) if some["series"] else "nothing"}

    def words(self, quote: bool = False) -> str:
        if not self.chart:
            return self.page.get("url") or self.b.get("url") or self.b.get("md", "")
        s, name = self.state(), self.b.get("pane") or self.b.get("title") or "chart"
        if quote:
            return (
                f"{name}, {self.where()}:\n{s['text'].partition(chr(10))[2]}"
                if s.get("zoomed") or "pointer" in s
                else f"{name}:\n{s['text'].partition(chr(10))[2]}"
            )
        if not (t := charts.table(self.part())):
            return json.dumps(self.b["option"])
        csv.writer(out := io.StringIO(), lineterminator="\n").writerows(
            [t["columns"], *(["" if x is None else x for x in r] for r in t["rows"])]
        )
        return out.getvalue()

    def where(self) -> str:
        s, x = (
            self.state(),
            next((a.get("name") for a in charts.many(self.option.get("xAxis")) if a.get("name")), "x"),
        )
        return ", ".join(
            ([f"{x} {s['x'][0]} to {s['x'][1]}"] if s.get("zoomed") else [])
            + (
                [
                    f"pointer at {x} {s['pointer']['x']}"
                    + (
                        f", nearest {near}"
                        if (near := s["pointer"].get("nearest")) and len(self.option["series"]) > 1
                        else ""
                    )
                ]
                if "pointer" in s
                else []
            )
        )


class Live(Widget):
    """A place where a visual stands. It is in a block or a tile, which has the keys."""

    DEFAULT_CSS = "Live { width: 1fr; height: auto; }"
    ALLOW_SELECT = False

    def __init__(self, b: BlockInfo) -> None:
        super().__init__()
        self.id_, self.order, self.asked = b["id"], next(orders), False
        self.room: tuple[int | None, bool] = (None, False)

    @property
    def v(self) -> Visual:
        return seen[self.id_]

    @property
    def inside(self) -> bool:
        """Whether you are in it: then the wheel is for it, else for the conversation."""
        return self.app.focused in self.ancestors

    @property
    def large(self) -> bool:
        return self.room[1]

    @property
    def typed(self) -> bool:
        """Whether all keys are for it, as in an open page."""
        return self.large and not self.v.chart and not self.v.drawing

    def wanted(self, cols: int) -> int:
        return self.room[0] - 1 if self.room[0] else max(12, min(24, cols // 4))

    def wants(self) -> tuple[int, int]:
        """The columns and lines for the picture."""
        most = len(images.MARKS)
        return min(self.size.width, most), max(4, min(self.wanted(self.size.width), most))

    def fit(self) -> None:
        self.asked = False
        if self.is_attached and self.size.width and self.v.seat is self:
            self.v.fit(*self.wants())

    def on_mount(self) -> None:
        self.v.seats.append(self)
        self.app.theme_changed_signal.subscribe(self, colours)

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        rows = self.wanted(min(width, len(images.MARKS)))
        return self.v.size[1] or rows if self.v.drawing and not self.large else max(4, rows) + 1

    def on_unmount(self) -> None:
        self.v.leave(self)

    def render_line(self, y: int) -> Strip:
        v, wide = self.v, self.size.width
        cols, rows = v.size
        if (
            not self.asked
            and v.seat is self
            and (v.view is None or (v.view.cols, v.view.rows) != self.wants())
        ):  # now, as somebody sees it: what nobody has scrolled to costs nothing
            self.asked = True
            self.set_timer(0.06, self.fit)  # it may have other sizes on the way to its last one
        if y == self.size.height - 1 and not (v.drawing and not self.large):
            return Strip([Segment(cut(self.says(), wide), Style(dim=True))]).adjust_cell_length(wide)
        if v.seat is not self or not rows:
            return Strip(
                [Segment("  …" if y == self.size.height // 2 else "", Style(dim=True))]
            ).adjust_cell_length(wide)
        return Strip([images.line(v.numbers[0], y, min(cols, wide))] if y < rows else []).adjust_cell_length(
            wide
        )

    def says(self) -> str:
        v = self.v
        if not v.chart:
            return (
                v.page.get("link")
                or (v.b["md"].partition("; ")[2] if v.b.get("far") else "")
                or v.page.get("url")
                or v.b.get("md", "")
            )
        if v.limits():
            return f"{v.where()} · double click or 0: all of it"
        zooms = bool(v.stand.get("zoom"))  # a pie or a flow has none
        if self.inside:
            return (
                ""
                if self.large
                else "wheel: zoom · drag: move · " * zooms + "enter: large · Y: copy the picture"
            )
        return "point: values" + " · click: zoom" * zooms

    # -- the mouse
    def hand(self, op: str, event: events.MouseEvent, **more: str | int) -> None:
        event.stop()
        if op != "pointer" or more.get("kind") in ("press", "release"):
            self.v.used = time.monotonic()
        if self.v.view:
            self.v.view.do(op, x=event.x + 0.5, y=event.y + 0.5, **more)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self.hand("pointer", event, kind="move")

    def on_leave(self, event: events.Leave) -> None:
        if self.v.view:
            self.v.view.do("pointer", x=0, y=0, kind="leave")

    def on_mouse_down(self, event: events.MouseDown) -> None:
        next(w for w in self.ancestors if w.can_focus).focus(scroll_visible=False)  # ty: ignore[missing-attribute]
        self.capture_mouse()
        self.hand("pointer", event, kind="press", button="left")

    def on_mouse_up(self, event: events.MouseUp) -> None:
        self.release_mouse()
        self.hand("pointer", event, kind="release", button="left")

    def on_click(self, event: events.Click) -> None:
        event.stop()
        if event.chain == 2 and self.v.chart:
            self.zoom(0, 100)

    def wheel(self, event: events.MouseEvent, dy: int) -> None:
        if self.inside:
            event.prevent_default()
            self.hand("wheel", event, dx=0, dy=dy)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.wheel(event, 3)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.wheel(event, -3)

    # -- the keys, which the tile hands on
    def hints(self) -> list[tuple[str, str]]:
        return (
            [("+-", "zoom"), ("←→", "move"), ("Y", "picture")]
            if self.v.chart
            else [("Y", "picture")]
            if not self.typed
            else [("type", "in the page")]
        )

    def zoom(self, start: float, end: float) -> None:
        if self.v.view:
            self.v.view.zoom(start, end)

    def press(self, event: events.Key) -> bool:
        """True if the key was for it."""
        v, k = self.v, event.key
        if v.chart:
            a, b = next(iter(v.stand.get("zoom") or []), [0, 100])[:2]
            by = {
                "plus": (0.2, -0.2),
                "equals_sign": (0.2, -0.2),
                "minus": (-0.34, 0.34),
                "left": (-0.2, -0.2),
                "right": (0.2, 0.2),
                "0": (-100, 100),
            }.get(k)
            if by:
                x, y = a + by[0] * (b - a), b + by[1] * (b - a)
                if k in ("left", "right"):  # as far as it goes
                    x, y = (0, b - a) if x < 0 else (100 - (b - a), 100) if y > 100 else (x, y)
                self.zoom(max(0, x), min(100, y))
            return bool(by)
        if not self.typed or k in ("escape", "ctrl+down", "ctrl+c"):
            return False
        *held, key = k.split("+")
        v.used = time.monotonic()
        v.view and v.view.do(
            "key",
            key=event.character if event.is_printable and not held else key,
            **{h: True for h in held if h in ("ctrl", "alt", "shift")},
        )
        return True

    # -- what the interface asks of it
    def picture(self) -> Coroutine[Any, Any, bytes | None] | None:
        return self.v.view.picture() if self.v.view else None

    def words(self, quote: bool = False) -> str:
        return self.v.words(quote)


async def offer() -> None:
    """Once, with the first visual that would be better with it. /tgk asks again."""
    user = Path(app.settings["userDir"])
    while app.screen is not app.base or app.base.query_one("#prompt").text:  # you are writing
        await asyncio.sleep(0.5)
    old = ", ".join([*there(user), *({v} if (tg := shutil.which("tg")) and (v := version(tg, 0)) else ())])
    said = await app.pick(
        f"Charts to point at and zoom, pages, formulas and diagrams need tgk {VERSION}, a program of 87 MB. Download it once, from GitHub?"
        + f" You have {old}, which this lane does not know." * bool(old),
        [("yes", "yes"), ("no", "no, lane draws them as text; /tgk asks again")],
    )
    (user / "tgk").mkdir(parents=True, exist_ok=True)
    (user / f"tgk/asked-{VERSION}").touch()
    if said != "yes":
        return
    app.notify("downloading tgk …")
    try:
        await asyncio.to_thread(fetch, user)
    except (OSError, ValueError) as e:
        return app.notify(f"tgk could not be installed: {e}", severity="error", timeout=15, markup=False)
    app.notify("tgk is there: charts and pages are live now")
    app.draw_anew("")


def said(user: Path) -> bool | None:
    """May tgk draw without its wall where that cannot be put up? None: the user has not been asked."""
    f = user / "tgk/unwalled"
    return f.read_text() == "yes" if f.is_file() else None


async def unwalled() -> None:
    """Once, where there can be no wall. /tgk asks again."""
    while app.screen is not app.base or app.base.query_one("#prompt").text:  # you are writing
        await asyncio.sleep(0.5)
    yes = await app.pick(
        f"tgk draws in a sandbox, which cannot be put up here: {wall[0]}. Draw without it? A web page that breaks into tgk could then read your files.",
        [("yes", "yes, without a sandbox"), ("no", "no, lane draws them as text; /tgk asks again")],
    )
    (Path(app.settings["userDir"]) / "tgk/unwalled").write_text("yes" if yes == "yes" else "no")
    if yes == "yes":
        broken.clear()
        for v in [*seen.values()]:
            v.wrong, v.fails = "", 0
            if v.view:
                v.view.changed()
        for key in [k for k, d in drawings.items() if not d.png]:
            del drawings[key]
        app.draw_anew("")


@command("tgk", "download the program that draws charts to zoom, and pages")
async def tgk(args: str) -> None:
    if app.pictures is None:
        return app.notify(
            "this terminal shows no pictures, so tgk could draw nothing here; kitty and Ghostty do, also with herdr, but not in tmux"
        )
    if program(app.settings.get("userDir")):
        return await unwalled() if wall else app.notify("tgk is there")
    await offer() if offered() else app.notify("there is no tgk for this computer")


def web(b: BlockInfo) -> str:
    return "web" if b.get("url") or str(b.get("path", "")).endswith(".html") else "files"


def drawable(b: BlockInfo) -> object:
    """Is there a tg that draws this here?"""
    v = seen.get(b["id"])
    # one that has failed again with other data is not tried for ever
    failed = v and (
        v.fails > 1 or v.wrong and v.b.get("stamp") == b.get("stamp") and v.b.get("option") == b.get("option")
    )
    return (
        b["kind"] in KINDS
        and not app.is_plain(b)
        and app.pictures is not None
        and web(b) not in broken
        and program(app.settings.get("userDir"))
        and not failed
    )


def wished() -> None:
    """Something is there that is better with tg: if there is none, the user is asked, once."""
    user = app.settings.get("userDir")
    if (
        app.pictures is not None
        and user
        and not program(user)
        and offered()
        and not (Path(user) / f"tgk/asked-{VERSION}").exists()
        and not asked
    ):
        asked.append(app.call(offer))


def live(b: BlockInfo) -> Live | None:
    """Drawn by tg if that can be; None: by the renderer before this one."""
    wished()
    if not drawable(b):
        return None
    v = seen[b["id"]] = seen.get(b["id"]) or Visual(b)
    v.fill(b)
    return Live(b)


KINDS = "chart", "curves", "page"
for kind in KINDS:
    render(kind)(live)


# -- formulas and diagrams in Markdown ---------------------------------------------------------------------------------------
drawings: dict[tuple[str, ...], Drawing] = {}  # {(kind, text, *colours): Drawing}


class Placed:
    """A drawing, as large as it is, or as there is room."""

    def __init__(self, drawing: Drawing) -> None:
        self.drawing = drawing

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Segment]:
        d = self.drawing
        cols = min(d.cols, options.max_width)
        rows = max(1, round(d.rows * cols / d.cols))
        number = images.send(app, f"{d.kind} {d.text} {d.colours}", cols, rows, d.png)
        for y in range(rows):
            yield images.line(number, y, cols)
            yield Segment.line()


def inks() -> dict[str, str]:
    """The colours for a drawing, from those of the terminal."""
    g = app.drawn_on
    back = g.back or Color.parse("#ffffff" if g.light else "#1e1e1e")
    text = g.colours[0] or Color.parse("#000000" if g.light else "#ffffff")
    line = (g.curves or [back.blend(text, 0.6).hex6] * 2)[1]
    return {
        "text": text.hex6,
        "back": back.hex6,
        "box": back.blend(text, 0.1).hex6,
        "line": line,
        "grey": back.blend(text, 0.6).hex6,
    }


def drawn(kind: str, text: str) -> RenderableType | None:
    """None, and so the text, until it is drawn."""
    if not text.strip():
        return None
    wished()
    if app.pictures is None or "files" in broken or not program(app.settings.get("userDir")):
        return None
    colours = inks()
    key = kind, text, *colours.values()
    if key not in drawings:
        drawings[key] = d = Drawing(kind, text, colours)
        if not d.load(kept(), images.cell()):
            its = tg("files")
            page = next((v for v in its.views.values() if isinstance(v, Setter)), None) or Setter(its, done)
            page.draw(d)
    d = drawings[key]
    if d.wrong and kind == "mermaid":
        return Group(
            highlight(text, kind),
            Text(f"cannot be drawn: {safe(d.wrong.splitlines()[0].rstrip(':'))}", "dim"),
        )
    return Placed(d) if d.png else None


def kept() -> Path:
    return Path(app.settings["userDir"], "drawn")


def done(d: Drawing) -> None:
    if d.sure:
        with contextlib.suppress(OSError):  # then it is drawn again the next time
            d.save(kept(), images.cell())
    app.draw_anew(max(d.text.splitlines(), key=len).strip())


@fence("math")
def formula(text: str) -> RenderableType | None:
    return drawn("math", text)


@fence("mermaid")
def diagram(text: str) -> RenderableType | None:
    return drawn("mermaid", text)


# -- for the agent ----------------------------------------------------------------------------------------------------------
@command("visual", "tell the agent what you see of a visual (its look(), state() and save() use this)")
async def visual(args: str) -> None:
    what, rid, name = (args.split(" ", 2) + ["", ""])[:3]
    here = lambda: [*app.blocks.get(app.current, {}).values(), *app.pinned.get(app.current, {}).values()]
    mine = [
        b
        for b in here()
        if b["kind"] in ("chart", "curves", "page", "picture", "table")
        and (b.get("pane") == name if name else True)
    ]
    out: dict[str, Any] = {"rid": rid}
    if not mine:
        out["error"] = (
            f"nothing on the screen is called {name!r}"
            + (
                f"; there are {', '.join(n for b in here() if (n := b.get('pane')))}"
                if any(b.get("pane") for b in here())
                else ""
            )
            if name
            else "there is no visual on the screen"
        )
    else:
        b = max(mine, key=lambda b: b.get("time") or 0)
        png, until = None, time.monotonic() + 3 * (what != "state")
        while (
            drawable(b) and not (b["id"] in seen and seen[b["id"]].view) and time.monotonic() < until
        ):  # it was shown just now
            if (new := seen.get(b["id"])) and new.seat and not new.seat.size.width:
                # its tile is closed, so nobody has drawn it: as large as it is when it opens
                new.fit(min(app.size.width - 2, len(images.MARKS)), max(12, app.size.height - 10))
            await asyncio.sleep(0.05)
        v = seen.get(b["id"])
        if b["kind"] in KINDS:
            if not v or not drawable(
                b
            ):  # lane draws it as text, or not at all: the same fields, of what is there now
                v = Visual(b)
                v.fill(b)
            if v.view and what != "state":
                png = await v.view.picture()
            out |= {"state": v.state(), "used": v.used, "width": v.size[0]}
        else:
            out["state"] = {"text": b.get("md", "")}
            if b["kind"] == "picture":
                with contextlib.suppress(OSError):
                    png = own(b["path"])
        if png:
            out["picture"] = str(app.picture_file(app.current, png))
    app.send("event", event="ui.visual", fields=out)
