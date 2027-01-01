"""Formulas and diagrams as pictures: one page of tg sets them, one after the other, with KaTeX and Mermaid, which are in _set/. Nothing here knows of the interface."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path

from _charts import FIELDS, mark
from _tg import PNG, Event, Tg, View

HERE = Path(__file__).with_name("_set")
SETS = "KaTeX 0.19.1, Mermaid 12.4.1"  # what lies there

KEPT = 30 * 86400  # seconds after it was seen last


class Drawing:
    """A formula or a diagram, and what has been drawn of it: `png` in base64 and its size in characters, or why there is none in `wrong`."""

    def __init__(self, kind: str, text: str, colours: Mapping[str, str]) -> None:
        self.kind, self.text, self.colours = kind, text, colours
        self.png = self.wrong = ""
        self.cols = self.rows = 0
        self.sure = False  # whether it would be the same again

    def kept(self, folder: Path, cell: tuple[float, float]) -> Path:
        """Where it is from one lane to the next: then no browser has to start for it."""
        what = json.dumps([self.kind, self.text, self.colours, cell, SETS, PAGE])
        return folder / f"{hashlib.sha256(what.encode()).hexdigest()}.json"

    def load(self, folder: Path, cell: tuple[float, float]) -> bool:
        file = self.kept(folder, cell)
        try:
            self.png, self.cols, self.rows, self.wrong = json.loads(file.read_text())
            os.utime(file)
        except (OSError, ValueError):
            return False
        return True

    def save(self, folder: Path, cell: tuple[float, float]) -> None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in folder.glob("*.json"):
            with contextlib.suppress(FileNotFoundError):  # another lane was faster
                if time.time() - old.stat().st_mtime > KEPT:
                    old.unlink()
        file = self.kept(folder, cell)
        part = file.with_suffix(f".{os.getpid()}")
        part.write_text(json.dumps([self.png, self.cols, self.rows, self.wrong]))
        part.replace(file)


class Setter(View):
    """The page. done(drawing) is called once for each that was wanted."""

    LONGEST = 20  # seconds until one is there, also if the browser has to start for it

    def __init__(self, tg: Tg, done: Callable[[Drawing], object]) -> None:
        super().__init__(tg, "set", lambda: {"chart": page()})
        self.done = done
        self.queue: list[Drawing] = []
        self.now: Drawing | None = None
        self.n = 0
        self.limit: asyncio.TimerHandle | None = None

    def draw(self, drawing: Drawing) -> None:
        self.tg.touched = time.monotonic()
        self.queue.append(drawing)
        self.wants = True
        self.tg.next()

    def next(self) -> None:
        if self.now or not self.queue:
            return
        self.now = self.queue.pop()  # the last one is what you look at
        self.n = self.n % (2 ** (FIELDS - 2) - 1) + 1
        if not self.open:
            self.open, self.cols, self.rows = True, 40, 10
            self.tg.send("open", view=self.name, spec=self.spec(), cols=40, rows=10, activity="focused")
        what = {"n": self.n, "kind": self.now.kind, "text": self.now.text, "cell": self.tg.cell}
        self.tg.send("update", view=self.name, update={"lane": {**what, "colours": self.now.colours}})
        self.limit = asyncio.get_running_loop().call_later(self.LONGEST, self.hangs)

    def finish(self, wrong: str = "", close: bool = False) -> None:
        """It is done with the one in the page, which may have to go with it."""
        drawing, self.now = self.now, None
        if self.limit:
            self.limit.cancel()
        if close:
            self.still()
        self.wants = bool(self.queue)
        if drawing:
            drawing.wrong = wrong
            self.done(drawing)
        self.tg.next()

    def still(self) -> None:
        super().still()
        if self.now:  # it has to be drawn in the next page
            self.queue.append(self.now)
            self.now = None
            self.limit.cancel()

    def hangs(self) -> None:
        self.tg.hung = True
        self.tg.end()  # it may answer nothing ever again: the next one gets a new one
        self.finish("it does not answer", close=True)

    def gone(self, mute: bool | None) -> None:
        self.open = False
        if mute:
            waiting, self.queue = self.queue, []
            for drawing in waiting:
                drawing.wrong = "tg does not work here"
                self.done(drawing)
        if self.now:
            self.finish("tg ended while it drew this")

    def heard(self, e: Event) -> None:
        kind, text = e["event"], str(e.get("text"))
        if kind == "frame":
            self.next_after(e)()
            if self.now and mark(e["png"]) == self.n and PNG.fullmatch(e["png"]):
                self.now.png, self.now.cols, self.now.rows = e["png"], int(e["cols"]), int(e["rows"])
                self.now.sure = True
                self.finish()
        elif kind == "console" and text.startswith("lane:"):
            said = json.loads(text[5:])
            if not self.now or said["n"] != self.n:
                return
            if said.get("wrong"):
                self.now.sure = True
                return self.finish(str(said["wrong"]))
            size = int(said["cols"]), int(said["rows"])
            if size != (self.cols, self.rows):
                self.cols, self.rows = size
                self.tg.send("resize", view=self.name, cols=self.cols, rows=self.rows)
        elif kind == "error" and e.get("fatal"):
            self.finish(str(e.get("message")), close=True)


@lru_cache
def page() -> str:
    """One script with all that it needs, as the page sees no file and no network."""
    font = lambda m: (
        f"url(data:font/woff2;base64,{base64.b64encode((HERE / m[1]).read_bytes()).decode()}) format('woff2')"
    )
    css = re.sub(
        r"src:url\(fonts/([\w-]+\.woff2)\)[^;}]*",
        lambda m: "src:" + font(m),
        (HERE / "katex.min.css").read_text(),
    )
    code = [gzip.decompress((HERE / f"{x}.min.js.gz").read_bytes()).decode() for x in ("katex", "mermaid")]
    return LIBRARY.replace(
        "CODE", json.dumps(dict(zip(("math", "mermaid"), code, strict=True)))
    ) + PAGE.replace("FIELDS", str(FIELDS)).replace("CSS", json.dumps(css))


LIBRARY = """  // each when it is needed first, as Mermaid takes a while; in the scope of the page, where they look for themselves
const code = CODE;
const library = kind => {
    if (code[kind]) document.head.append(Object.assign(document.createElement("script"), {textContent: code[kind]}));
    code[kind] = "";
};
"""
PAGE = """
option = {};
document.head.append(Object.assign(document.createElement("style"), {textContent: CSS}));
const lane = {n: 0, pixels: [0, 0]}, strip = document.createElement("div"), sheet = document.createElement("div");
sheet.style = "position: fixed; z-index: 99998; left: 0; top: 0; width: 100vw; height: 100vh; overflow: hidden; display: flex; align-items: center";
strip.style = "position: fixed; z-index: 99999; left: 0; top: 0; height: 2px; display: flex";
for (let i = 0; i < FIELDS; i++) strip.append(Object.assign(document.createElement("i"), {style: "width: 4px; height: 2px"}));
document.body.append(sheet, strip);
const [red, green, blue] = getComputedStyle(document.documentElement).backgroundColor.match(/[0-9.]+/g).map(Number), beside = v => v > 250 ? v - 3 : v + 3;
const mark = n => [0, 1, ...Array.from({length: FIELDS - 2}, (_, i) => n >> i & 1)].forEach((bit, i) => { strip.children[i].style.background = `rgb(${(bit ? [red, green, blue].map(beside) : [red, green, blue]).join()})`; });
const fits = () => [innerWidth, innerHeight].every((side, i) => Math.abs(side * devicePixelRatio - lane.pixels[i]) < 3);
const complete = () => requestAnimationFrame(() => requestAnimationFrame(() => { if (fits()) mark(lane.n); }));
addEventListener("resize", complete);
const draw = async ({cell, kind, text, n, colours: o}) => {
    const size = cell[1] / devicePixelRatio * 0.72, box = document.createElement("div");
    Object.assign(sheet.style, {background: `rgb(${red},${green},${blue})`, color: o.text});
    box.style = `flex: none; white-space: nowrap; font: ${size}px sans-serif; line-height: 1.2`;
    sheet.replaceChildren(box);
    library(kind);
    if (kind === "math") {
        box.style.padding = "0.25em 0";
        katex.render(text, box, {displayMode: true, throwOnError: true, strict: false});
        for (const x of box.querySelectorAll(".katex-display")) x.style.margin = "0";
        await document.fonts.ready;
    } else {
        mermaid.initialize({startOnLoad: false, theme: "base", look: "classic", fontFamily: "sans-serif", flowchart: {useMaxWidth: false}, sequence: {mirrorActors: false}, themeVariables: {
            background: o.back, fontSize: `${size}px`, primaryColor: o.box, primaryTextColor: o.text, primaryBorderColor: o.line, lineColor: o.grey, actorLineColor: o.grey, signalColor: o.grey, edgeLabelBackground: o.back, textColor: o.text, useGradient: false, dropShadow: "none"}});
        box.innerHTML = (await mermaid.render(`m${n}`, text, box)).svg;
        const svg = box.querySelector("svg"), [, , w, h] = svg.getAttribute("viewBox").split(/[ ,]+/).map(Number);
        Object.assign(svg.style, {maxWidth: "none", width: `${w}px`, height: `${h}px`, display: "block"});
    }
    const r = box.getBoundingClientRect();
    return [Math.ceil(r.width * devicePixelRatio / cell[0]), Math.ceil(r.height * devicePixelRatio / cell[1])];
};
myChart.setOption = o => {
    if (!o || !o.lane) return;
    const {n, cell} = o.lane;
    Object.assign(lane, {n, pixels: [0, 0]});
    mark(0);
    draw(o.lane).then(([cols, rows]) => {
        if (n !== lane.n) return;
        [cols, rows] = [Math.min(Math.max(cols, Math.ceil(FIELDS * 4 * devicePixelRatio / cell[0]) + 1), 290), Math.min(rows, 290)];
        lane.pixels = [cols * cell[0], rows * cell[1]];
        console.log("lane:" + JSON.stringify({n, cols, rows}));
        complete();
    }).catch(e => console.log("lane:" + JSON.stringify({n, wrong: String(e && e.message || e).slice(0, 400)})));
};
"""
