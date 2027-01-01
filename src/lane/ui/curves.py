"""Curves as text: each character has 2 x 4 dots."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from typing import Any

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions
from rich.text import Text

from ..core.wire import BlockInfo
from ..live import charts
from .choices import cut, safe

COLOURS = (
    "cyan",
    "yellow",
    "green",
    "magenta",
    "red",
    "blue",
)  # of the terminal; from the seventh on again, dim
DOTS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))  # [column][row] in U+2800


def frames(b: BlockInfo) -> list[dict[str, Any]] | None:
    """What a chart draws as text: for each pair of axes its lines, as draw() takes them. None: it has others than lines and points."""
    o, out = b["option"], {}
    below: dict[
        tuple[Any, ...], float
    ] = {}  # (stack and its axes, x, is it negative?): how high it is so far
    for i, s in enumerate(o["series"]):
        if s["type"] not in ("line", "scatter"):
            return None
        if s.get("pale"):
            continue
        named = charts.names(o, "xAxis", s)
        axes = [charts.axis(o, which, s) for which in ("xAxis", "yAxis")]
        f = out.setdefault(
            (s.get("xAxisIndex", 0), s.get("yAxisIndex", 0)),
            {
                "lines": [],
                "x": axes[0].get("name") or "",
                "log": [a.get("type") == "log" for a in axes],
                "ends": named and [named[0], named[-1]],
                "more": 0,
                "later": b.get("later"),
                "bands": [],
            },
        )
        points = [p for p in charts.pairs(s) if type(p[0]) in (int, float)]
        if stack := s.get("stack"):
            at = lambda x, y: (stack, s.get("xAxisIndex", 0), s.get("yAxisIndex", 0), x, y < 0)
            points = [(x, below.setdefault(at(x, y), 0) + y) for x, y in points]
            below |= {at(x, y): y for x, y in points}
        if (s.get("lineStyle") or {}).get("opacity") == 0:  # the edge of a band
            if (s.get("areaStyle") or {"opacity": 0}).get("opacity") != 0:
                f["bands"].append(str(s.get("name") or f"series {i}"))
            continue
        if len(f["lines"]) < charts.LINES:
            f["lines"].append(
                {
                    "name": str(s.get("name") or f"series {i}"),
                    "points": points,
                    **({"dots": True} if s["type"] == "scatter" else {}),
                    **(
                        {"dashed": True}
                        if (s.get("lineStyle") or {}).get("type") in ("dashed", "dotted")
                        else {}
                    ),
                    # where the line has no number between two others
                    **(
                        {"gaps": gaps}
                        if (
                            gaps := [
                                p[0] for p in s.get("data") or [] if isinstance(p, list) and p[-1] is None
                            ]
                        )
                        else {}
                    ),
                    **({"nan": s["nan"]} if "nan" in s else {}),
                    **({"why": s["why"]} if "why" in s else {}),
                }
            )
        else:
            f["more"] += 1
    return [f for f in out.values() if any(x["points"] for x in f["lines"])] or None


class Curves:
    """For Rich: one below the other, as wide as there is room. room: the lines they may take, and whether they take them all."""

    def __init__(self, *frames: Mapping[str, Any], room: tuple[int | None, bool] = (None, False)) -> None:
        self.frames, self.room = frames, room

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Text]:
        lines, full = self.room
        for i, f in enumerate(self.frames):
            yield from [Text("")] * bool(i)
            yield draw(
                f, options.max_width, lines and (lines - len(self.frames) + 1) // len(self.frames), full
            )


def short(x: float, digits: int = 4) -> str:
    return f"{x:.{digits}g}" if abs(x) < 9999.5 else f"{x:,.0f}" if abs(x) < 1e9 else f"{x:.{digits}g}"


def legend(b: dict[str, Any], width: int) -> Text:
    """The names with their last values. If one is too long its middle goes, as names of runs often differ at the end."""
    names: list[tuple[str, str]] = []
    for i, o in enumerate(b["lines"]):
        name, now = (
            f"{'╌' if o.get('dashed') else '━'} {safe(o['name'])}",
            [short(y) for _, y in o["points"][-1:]],
        )
        if "nan" in o:
            now.append(f"{safe(o.get('why', 'nan'))} from {safe(o['nan'])}")
        last = f" {', '.join(now)}"
        if cell_len(name) > (left := max(8, width - cell_len(last))):
            name = cut(name, left // 2) + cut(name, left - left // 2 + 1, end=True)[1:]
        names.append((name + last, style(i)))
    rest = [f"… {b['more']} more"] if b.get("more") else []
    rest += (
        [f"log {' and '.join(a for a, on in zip('xy', b['log'], strict=True) if on)}"]
        if any(b.get("log", ()))
        else []
    )
    rest += [f"{b['off']} points at 0 or below are not on it"] if b.get("off") else []
    rest += [f"without the bands {safe(', '.join(b['bands']))}"] if b.get("bands") else []
    rest += [f"no column so far: {safe(', '.join(b['later']))}"] if b.get("later") else []
    out, room = Text(no_wrap=True), 0
    for label, colour in [*names, *((cut(x, width), "dim") for x in rest)]:
        if room and room + 2 + cell_len(label) > width:
            out.append("\n")
            room = 0
        out.append("  " * bool(room)).append(label, colour)
        room += cell_len(label) + 2 * bool(room)
    return out


def draw(b: Mapping[str, Any], width: int, room: int | None = None, full: bool = False) -> Text:
    """A picture of b["lines"] as Text: names with their last values, the curves with the axis at the left, and the ends of x."""
    logs = b.get("log") or (False, False)
    on = lambda p: all(v > 0 for v, log in zip(p, logs, strict=True) if log)
    place = lambda p: tuple(math.log10(v) if log else v for v, log in zip(p, logs, strict=True))
    value = lambda v, axis: 10**v if logs[axis] else v
    off = sum(not on(p) for o in b["lines"] for p in o["points"])
    out, height = legend({**b, "off": off}, width), max(6, min(width // 6, 20))
    if room:
        rest = max(4, room - out.plain.count("\n") - 2)  # without the names and the ends of x
        height = rest if full else min(rest, height)
    lines = []  # (the parts of one, each without a gap; its colour; whether only dots)
    for i, o in enumerate(b["lines"]):
        gaps, parts = sorted(o.get("gaps") or ()), [[]]
        for p in o["points"]:
            if gaps and p[0] > gaps[0]:
                gaps = [g for g in gaps if g >= p[0]]
                parts.append([])
            if on(p):
                parts[-1].append(place(p))
            else:
                parts.append([])
        if any(parts):
            lines.append(([x for x in parts if x], style(i), o.get("dots"), o.get("dashed")))
    if not lines:
        return out
    xs, ys = ([p[i] for parts, *_ in lines for part in parts for p in part] for i in (0, 1))
    (left, right), (low, high) = (min(xs), max(xs)), (min(ys), max(ys))
    marks = ["", short(value(low, 1)), ""]
    if high > low:
        marks = next(
            m
            for d in range(4, 18)
            if len({*(m := [short(value(high - (high - low) * i / 2, 1), d) for i in range(3)])}) == 3
            or d == 17
        )
    edge = max(map(len, marks)) + 1
    wide = max(4, width - edge - 1)
    cells: dict[tuple[int, int], Any] = {}  # (line, column) -> [dots, style]

    def dot(x: int, y: int, colour: str) -> None:
        c = cells.setdefault((y // 4, x // 2), [0, colour])
        c[0], c[1] = c[0] | DOTS[x % 2][y % 4], colour

    for parts, colour, dots, dashed in lines:
        drawn = 0  # dots along it, for the dashes
        for part in parts:
            at = [
                (
                    round((x - left) / ((right - left) or 1) * (wide * 2 - 1)),
                    round((high - y) / (high - low) * (height * 4 - 1))
                    if high > low
                    else (height - 1) // 2 * 4 + 1,
                )
                for x, y in part
            ]
            for p in at if dots else at[:1]:
                dot(*p, colour)
            for (x0, y0), (x1, y1) in zip(at, () if dots else at[1:], strict=False):
                n = max(abs(x1 - x0), abs(y1 - y0))
                for i in range(1, n + 1):
                    drawn += 1
                    if not dashed or drawn % 8 < 4:
                        dot(x0 + round((x1 - x0) * i / n), y0 + round((y1 - y0) * i / n), colour)
    for y in range(height):
        mark = {0: marks[0], (height - 1) // 2: marks[1], height - 1: marks[2]}.get(y, "")
        out.append(f"\n{mark:>{edge - 1}} │", "dim")
        for x in range(wide):
            c = cells.get((y, x))
            out.append(chr(0x2800 + c[0]) if c else " ", c and c[1])
    first, last = (
        cut(safe(x), wide // 2)
        for x in b.get("ends") or (f"{value(left, 0):.10g}", f"{value(right, 0):.10g}")
    )
    gap = wide - cell_len(first) - cell_len(last)
    name = cut(safe(b.get("x", "")), max(1, gap - 2)) if gap > 3 else ""
    before = max(1, gap - cell_len(name)) // 2
    out.append(
        f"\n{'':{edge}}└{first}{'':{before}}{name}{'':{max(1, gap) - before - cell_len(name)}}{last}", "dim"
    )
    return out


def style(i: int) -> str:
    return COLOURS[i % len(COLOURS)] + (" dim" if i >= len(COLOURS) else "")
