"""All charts in one page of tg. This file is there because of three things in tgk 0.2.0, and each place says which:

- tgk #3: after a change of size a picture can be unfinished, nothing says when one is complete, and it does not say which `update` it shows. So the first line of
  each picture has the number of its drawing in it, see mark(), and lane takes no other. It is 0 while there is more to come.
- tgk #4: the zoom, the legend and the pointer are not told, and are lost with the page. So the page says them with console.log, and gets them back with each drawing.
- tgk #5: each chart has a browser of its own, about 120 MB. So one page draws all of them in turn: the one that is touched stays in it, the others stand as pictures.

test_what_lane_works_around_is_still_so in tests/test_visuals.py fails with a version in which one of them has changed."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import struct
import time
import zlib
from collections.abc import Callable
from typing import Any

from _tg import Event, Picture, Show, Tg, View

FIELDS = 16  # of 4 x 2 pixels each, in the colour of the background or a little beside it, which nobody sees. The first two are always 0 and 1


def mark(png: str) -> int:  # tgk #3
    """The number in the first line of a picture, 0 if it is unfinished or has none. Only this line is unpacked. (tg's pictures are exact as long as `frames` has no limit.)"""
    with contextlib.suppress(ValueError, LookupError, struct.error, zlib.error):
        raw = base64.b64decode(png[:200_000] + "=" * (-len(png[:200_000]) % 4))
        width, step, at = (
            struct.unpack(">I", raw[16:20])[0],
            {2: 3, 3: 1, 6: 4}[raw[25]],
            raw.index(b"IDAT"),
        )  # 3: up to 256 colours, and their numbers
        line = zlib.decompressobj().decompress(
            raw[at + 4 : at + 4 + struct.unpack(">I", raw[at - 4 : at])[0]], 1 + width * step
        )
        how, out = line[0], bytearray(line[1 : 1 + FIELDS * 8 * step])
        for i in (
            range(step, len(out)) if how in (1, 3, 4) else ()
        ):  # with nothing above it: beside the one to the left, or half of it
            out[i] = (out[i] + (out[i - step] // (2 if how == 3 else 1))) % 256
        pixels = [bytes(out[(i * 8 + 4) * step : (i * 8 + 5) * step]) for i in range(FIELDS)]
        zero, one = pixels[:2]
        if zero != one and all(p in (zero, one) for p in pixels):
            return sum(1 << i for i, p in enumerate(pixels[2:]) if p == one)
    return 0


class Charts(View):  # tgk #5
    """The one page that draws all charts, one after the other: the one that is touched stays in it, one that has changed is drawn when nothing else is going on,
    and the others stand as pictures. A picture is only taken if it has the number of the drawing in it."""

    LONGEST = 20  # seconds until one is there, also if the browser has to start for it
    MOST = 20_000_000  # characters of charts: tg keeps all that it was sent to a page, so then a new one takes over

    def __init__(self, tg: Tg) -> None:
        super().__init__(tg, "charts", lambda: {"chart": PAGE})
        self.now: Chart | None = None
        self.wants: dict[Chart, bool] = {}  # {chart: has it been touched?}
        self.n, self.drawn, self.sent, self.drawing = 0, "", 0, False
        self.late: asyncio.TimerHandle | None = None
        self.limit: asyncio.TimerHandle | None = None

    def want(self, chart: Chart, touched: bool = False) -> None:  # ty: ignore[incompatible-method-override]
        self.tg.touched = time.monotonic()
        self.wants[chart] = self.wants.pop(chart, False) or touched
        self.tg.next()

    def next(self) -> None:
        if self.drawing or not self.wants:
            return
        at = time.monotonic()
        rests = at - (self.now.used if self.now else 0) > 0.4  # you do nothing with the one that is in it
        chart = next((c for c, touched in reversed(self.wants.items()) if touched or not c.png), None)
        chart = chart or next(
            (c for c in self.wants if (rests or c is self.now) and at - c.came > 0.4), None
        )  # however fast it grows
        if not chart:
            self.late = self.late or asyncio.get_running_loop().call_later(0.2, self.again)
            return
        del self.wants[chart]
        draw = {
            "draw": chart.option(),
            "chart": chart.name,
            "pixels": [chart.cols * self.tg.cell[0], chart.rows * self.tg.cell[1]],
        }
        text = json.dumps(draw)
        if self.open and chart is self.now and text == self.drawn:
            return self.next()
        # the number comes from what is drawn: the same again, as you left it, is the same picture to the byte
        most = 2 ** (FIELDS - 2) - 1
        n = zlib.crc32(text.encode()) % most + 1
        n = n % most + 1 if n == self.n and text != self.drawn else n
        if self.sent > self.MOST:
            self.still()
        if self.now and self.now is not chart and at - self.now.left < 1:
            self.wants.setdefault(self.now, False)  # its last picture may still have the tooltip
        self.now, self.drawing, self.n, self.drawn = chart, True, n, text
        if (chart.cols, chart.rows) != (self.cols, self.rows):
            self.cols, self.rows = chart.cols, chart.rows
            if self.open:
                self.tg.send("resize", view=self.name, cols=self.cols, rows=self.rows)
        if not self.open:
            self.open, self.sent = True, 0
            self.tg.send(
                "open", view=self.name, spec=self.spec(), cols=self.cols, rows=self.rows, activity="focused"
            )
        self.sent += len(text)
        self.tg.send("update", view=self.name, update={"lane": {**draw, "stands": chart.stand, "n": n}})
        if self.limit:
            self.limit.cancel()
        self.limit = asyncio.get_running_loop().call_later(self.LONGEST, self.hangs)

    def still(self) -> None:
        super().still()
        self.now, self.drawing = None, False

    def again(self) -> None:
        self.late = None
        self.tg.next()

    def gone(self, mute: bool | None) -> None:
        """It begins again when somebody wants something. What was being drawn may be what has ended it."""
        lost = [self.now] * (self.drawing and self.now is not None) + [*self.wants] * bool(mute)
        self.open, self.now, self.drawing, self.wants = False, None, False, {} if mute else self.wants
        for chart in dict.fromkeys(lost):
            chart.failed("tg ended while it drew this")

    def hangs(self) -> None:
        if self.drawing and self.tg.runs:
            chart = self.now
            self.still()
            self.tg.hung = True
            self.tg.end()  # it may answer nothing ever again: the next chart gets a new one
            if chart:
                chart.failed("it does not answer")

    def broken(self, why: str) -> None:
        """What is left of a chart that failed goes with the page."""
        chart = self.now
        self.still()
        if chart:
            chart.failed(why)
        self.tg.next()

    def heard(self, e: Event) -> None:
        kind, text = e["event"], str(e.get("text"))
        if kind == "frame":
            if not self.now or mark(e["png"]) != self.n:  # tgk #3
                self.next_after(e)()
            else:
                self.now.take(e, self.next_after(e))
                if self.drawing:
                    self.drawing = False
                    self.now.play()
                    self.tg.next()
        elif kind == "console" and text.startswith("lane:"):  # tgk #4
            s = json.loads(text[5:])
            if self.now and s["chart"] == self.now.name:
                self.now.stands(s)
        elif (
            kind == "console"
            and e.get("level") == "error"
            and self.drawing
            or kind == "error"
            and e.get("fatal")
        ):
            self.broken(text if kind == "console" else str(e.get("message")))


class Chart(Picture):
    """One of the charts in that page. option(): asked for each time it is drawn; stand: how the user has it, {zoom, hidden, at, y}, and told(stand) that it has changed."""

    def __init__(
        self,
        charts: Charts,
        name: str,
        option: Callable[[], dict[str, Any]],
        show: Show,
        told: Callable[[dict[str, Any]], object],
        failed: Callable[[str], object],
    ) -> None:
        super().__init__(name, show)
        self.charts, self.option, self.told, self.failed = charts, option, told, failed
        self.stand: dict[str, Any] = {}
        self.left = 0.0  # when the mouse went
        self.waiting: list[tuple[str, dict[str, Any]]] = []  # what you did while another one was in the page

    def settled(self) -> bool:
        return self not in self.charts.wants and not (self.charts.now is self and self.charts.drawing)

    def fit(self, cols: int, rows: int) -> None:
        if (cols, rows) != (self.cols, self.rows):
            self.cols, self.rows = cols, rows
            self.charts.want(self, touched=True)

    def changed(self) -> None:
        self.charts.want(self)

    def do(self, op: str, **fields: Any) -> None:
        c, self.used = self.charts, time.monotonic()
        c.tg.touched = self.used
        if op == "pointer":
            self.left = self.used if fields["kind"] == "leave" else 0.0
        if c.now is self and not c.drawing:
            return c.tg.send(op, view=c.name, **fields)
        if op == "pointer" and fields["kind"] == "move":  # only where it is counts
            self.waiting = [w for w in self.waiting if w[1].get("kind") != "move"]
        self.waiting.append((op, fields))
        if c.now is not self:
            c.want(self, touched=True)

    def play(self) -> None:
        waiting, self.waiting = self.waiting, []
        for op, fields in waiting:
            self.charts.tg.send(op, view=self.charts.name, **fields)

    def zoom(self, start: float, end: float) -> None:
        self.do("update", update={"lane": {"zoom": [start, end]}})

    def stands(self, s: Event) -> None:
        stand = {k: s.get(k) for k in ("zoom", "hidden", "at", "y")}
        if stand != self.stand:
            self.stand = stand
            self.told(stand)

    def close(self) -> None:
        c = self.charts
        c.wants.pop(self, None)
        if c.now is self:
            c.now, c.drawing = None, False


PAGE = """
option = {};
// tgk #5: one page takes all charts in turn, an `update` {lane: …} has the next one
const lane = {chart: null, n: 0, pixels: [0, 0], at: null, y: null, mouse: null, set: myChart.setOption.bind(myChart), clear: myChart.clear.bind(myChart)};
const fit = o => {
    lane.ticks = {};  // the logarithmic axes that lane sees to
    [o.xAxis, o.yAxis].forEach((axes, at) => [axes].flat().forEach((a, i) => {  // as far as the values that are to be seen, not to the next power of ten
        if (!a || a.type !== "log" || a.min !== undefined || a.max !== undefined) return;
        Object.assign(a, {min: v => Number((v.min * 0.93).toPrecision(2)), max: v => Number((v.max * 1.07).toPrecision(2))});
        if (!(a.axisLabel || {}).customValues) (lane.ticks[["xAxis", "yAxis"][at]] ||= {})[i] = "";
    }));
    for (const l of [o.legend].flat()) if (l && l.formatter && typeof l.formatter === "object") {
        const called = l.formatter;
        l.formatter = name => called[name] || name;
    }
    const number = x => typeof x === "number" ? echarts.format.addCommas(Math.abs(x) < 1e4 ? Number(x.toPrecision(6)) : Number(x.toFixed(2))) : x ?? "-";
    for (const t of [o.tooltip].flat()) if (t && !t.formatter) {
        t.valueFormatter ||= v => [v].flat().map(number).join(", ");
        for (const s of [o.series].flat()) if (s.type === "heatmap") s.tooltip = {formatter: p => {  // ECharts itself tells x and the value
            const [x, y, value] = ["x", "y", "value"].map((of, i) => p.value[((p.encode || {})[of] || [i])[0]]);
            const at = (axes, i, v) => { const a = [axes].flat()[i || 0] || {}, name = (a.data || [])[v] ?? v; return `${a.name || ""} ${name.value ?? name}`.trim(); };
            return `${p.marker}${echarts.format.encodeHTML(`${at(o.xAxis, s.xAxisIndex, x)}, ${at(o.yAxis, s.yAxisIndex, y)}`)}&emsp;<b>${number(value)}</b>`;
        }, ...s.tooltip};
    }
    const all = lane.pixels[0] / devicePixelRatio;
    for (const t of [o.title].flat()) if (t && t.text) {  // none reaches into the next one
        const room = all * (parseFloat(((o.grid || [])[t.gridIndex] || {}).width) || 100) / 100 - 14;
        t.text = echarts.format.truncateText(String(t.text), room, `${(t.textStyle || {}).fontSize || 18}px sans-serif`, "…");
    }
    return o;
};
const ticks = () => {  // at least four of them, also where you have zoomed in
    const steps = [[1], [1, 2, 5], [1, 1.5, 2, 3, 5, 7], [1, 1.2, 1.4, 1.6, 1.8, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7, 8, 9]], news = {};
    for (const [which, axes] of Object.entries(lane.ticks || {})) for (const i in axes) {
        const [low, high] = myChart.getModel().getComponent(which, Number(i)).axis.scale.getExtent();
        const at = some => Array.from({length: 24}, (_, n) => some.map(m => Number(`${m}e${n - 12}`))).flat().filter(v => v >= low && v <= high);
        let customValues = steps.map(at).find(some => some.length > 3);
        if (!customValues) {
            const rough = (high - low) / 5, ten = 10 ** Math.floor(Math.log10(rough)), step = [1, 2, 5, 10].find(m => m * ten >= rough) * ten;
            customValues = Array.from({length: 7}, (_, n) => Number(((Math.ceil(low / step) + n) * step).toPrecision(10))).filter(v => v <= high);
        }
        if (axes[i] === (axes[i] = customValues.join())) continue;
        ((news[which] ||= [])[i] = {axisLabel: {customValues}, axisTick: {customValues}});
    }
    for (const which in news) news[which] = Array.from(news[which], a => a || {});
    if (Object.keys(news).length) lane.set(news);
};
// tgk #4: nothing tells the zoom, the legend and the pointer, so the page does, and has them again when the chart comes back
const under = () => {  // the place of the mouse in the numbers of the chart it is over
    for (let i = 0; lane.mouse && i < (myChart.getOption().grid || []).length; i++) if (myChart.containPixel({gridIndex: i}, [lane.mouse.x, lane.mouse.y])) {
        const y = (myChart.getOption().yAxis || []).findIndex(a => (a.gridIndex || 0) === i);
        return myChart.convertFromPixel({xAxisIndex: i, yAxisIndex: y}, [lane.mouse.x, lane.mouse.y])[1];
    }
    return null;
};
const tell = () => {
    const o = myChart.getOption() || {}, hidden = [];
    for (const l of o.legend || []) for (const [k, on] of Object.entries(l.selected || {})) if (!on) hidden.push(k);
    if (lane.mouse) lane.y = under();
    console.log("lane:" + JSON.stringify({chart: lane.chart, zoom: (o.dataZoom || []).map(z => [z.start, z.end, z.startValue, z.endValue]), hidden, at: lane.at, y: lane.y}));
};
const near = () => {  // the mouse is somewhere in a cell of the terminal, and seldom just on a point of a scatter: the next one counts
    const o = myChart.getOption() || {}, off = Object.assign({}, ...(o.legend || []).map(l => l.selected)), mouse = lane.mouse;
    if (!mouse || ((o.tooltip || [])[0] || {}).trigger !== "item") return;
    let least = 14, found = null;
    (o.series || []).forEach((s, seriesIndex) => s.type === "scatter" && off[s.name] !== false && (s.data || []).forEach((p, dataIndex) => {
        const [x, y] = myChart.convertToPixel({seriesIndex}, p.value || p) || [], far = Math.hypot(x - mouse.x, y - mouse.y);
        if (far < least) [least, found] = [far, {seriesIndex, dataIndex}];
    }));
    if (found) myChart.dispatchAction({type: "showTip", ...found});
};
const soon = () => { clearTimeout(lane.rests); lane.rests = setTimeout(() => { near(); tell(); }, 60); };  // when the mouse rests
// tgk #3: only the picture can say that it is complete, and of which drawing
const strip = document.createElement("div");
strip.style = "position: fixed; z-index: 99999; left: 0; top: 0; height: 2px; display: flex; pointer-events: none";
const [red, green, blue] = getComputedStyle(document.documentElement).backgroundColor.match(/[0-9.]+/g).map(Number), beside = v => v > 250 ? v - 3 : v + 3;
for (let i = 0; i < FIELDS; i++) strip.append(Object.assign(document.createElement("i"), {style: "width: 4px; height: 2px"}));
document.body.append(strip);
const mark = n => [0, 1, ...Array.from({length: FIELDS - 2}, (_, i) => n >> i & 1)].forEach((bit, i) => { strip.children[i].style.background = `rgb(${(bit ? [red, green, blue].map(beside) : [red, green, blue]).join()})`; });
const complete = () => {
    const fits = [innerWidth, innerHeight].every((side, i) => Math.abs(side * devicePixelRatio - lane.pixels[i]) < 3 && Math.abs(side - [myChart.getWidth(), myChart.getHeight()][i]) < 2);
    if (fits && !lane.points) mark(lane.n);
};
const point = () => {  // the tooltip again where the mouse is: after a zoom ECharts 6 has the value of another point there, after a new option none
    if (!lane.mouse || lane.points) return;
    mark(0);
    lane.points = setTimeout(() => {
        lane.points = 0;
        if (lane.mouse) myChart.dispatchAction({type: "showTip", ...lane.mouse});
        near();
        myChart.getZr().refresh();  // so that it is `rendered` in any case
    }, 30);
};
const zoomed = (dataZoomIndex, at) => myChart.dispatchAction({type: "dataZoom", dataZoomIndex, ...at});
const back = s => {
    (s.zoom || []).forEach((z, i) => {  // the same steps, not the same part of what has grown; what reached to the end still does
        if (z[0] > 0 || z[1] < 100) zoomed(i, z[2] == null ? {start: z[0], end: z[1]} : {startValue: z[2], endValue: z[1] < 100 ? z[3] : 1e15});
    });
    (s.hidden || []).forEach(name => myChart.dispatchAction({type: "legendUnSelect", name}));
};
myChart.getZr().on("mousemove", e => { lane.mouse = {x: e.offsetX, y: e.offsetY}; soon(); });
myChart.getZr().on("globalout", () => { if (lane.mouse) lane.y = under(); lane.mouse = null; });
myChart.on("updateAxisPointer", e => { const a = (e.axesInfo || [])[0]; if (a) lane.at = a.value; soon(); });
myChart.on("datazoom", () => { ticks(); point(); tell(); });
myChart.on("legendselectchanged", tell);
myChart.on("rendered", complete);
addEventListener("resize", () => {  // where the mouse is now is not known until it moves
    mark(0);
    if (lane.mouse) lane.y = under();
    lane.mouse = null;
    for (const type of ["hideTip", "downplay"]) myChart.dispatchAction({type, seriesIndex: (myChart.getOption().series || []).map((_, i) => i)});
});
myChart.setOption = (o, ...more) => {
    if (!o || !o.lane) return lane.set(o, ...more);
    const {draw, chart, stands, n, pixels, zoom} = o.lane;
    if (draw) {
        mark(0);
        if (chart !== lane.chart) {
            Object.assign(lane, {chart, at: stands.at, y: stands.y, mouse: null});
            lane.clear();  // else what the mouse was at in the last one is lit in this one
        }
        Object.assign(lane, {n, pixels});
        lane.set(fit(draw), true);
        back(stands);
        ticks();
        point();
        tell();
    }
    if (zoom) (myChart.getOption().dataZoom || []).forEach((_, i) => zoomed(i, {start: zoom[0], end: zoom[1]}));
};
""".replace("FIELDS", str(FIELDS))
