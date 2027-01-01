"""Charts: an option of ECharts in which the data may be a file, a DataFrame or rows. Here the data are put in, told as numbers and said in words.

Beyond ECharts an option can have four things: `source` of a dataset may be a file or a DataFrame; `encode` may have `by`, which makes a series
for each value of that column, and `smooth`, as 0.9, which draws the exponential mean of a line before what there is; a series with a name but no data and no encode gives its fields to the curves of that name; and the type
`histogram` counts the values of the column `x`."""

from __future__ import annotations

import base64
import copy
import itertools
import json
import math
import os
import pickle
import re
import sys
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

if __name__ == "__main__":  # beside the agent, as reading a large file would hold it up
    import tables  # the one in this folder  # ty: ignore[import-not-found]

    sys.path.pop(0)
else:
    from . import tables

MOST = 20_000  # points of a series that the screen gets, enough to zoom in
POINTS = 400  # of all together in the block, which is more than a terminal has columns
NAN, BELOW = "nan/inf", "values at 0 or below (log axis)"  # what a curve has no place for
LINES = 12  # curves in words, or drawn as text; more cannot be told apart
# the types that lane reads the data for
NEEDS = {
    "line": ("x", "y"),
    "scatter": ("x", "y"),
    "bar": ("x", "y"),
    "histogram": ("x",),
    "heatmap": ("x", "y", "value"),
}
Option = dict[str, Any]  # of ECharts, or a part of one: {"series": [{"type": …}, …], …}
Points = list[list[Any]]  # [[x, y], …]
Facts = dict[
    str, Any
]  # what a series is without: "nan" from where on, "gaps" how many, "why" if that is not NAN, "earlier" how many, "back" to where
Curves = dict[int, dict[str, tuple[Points, Facts]]]  # {place of a series: {name: its points and facts}}


def is_option(value: Any) -> bool:
    """{"series": [{"type": …}, …], …}"""
    s = many(value.get("series")) if isinstance(value, dict) else []
    return all(isinstance(x, dict) and ("type" in x or _fields_only(x)) for x in s) and any(
        "type" in x for x in s
    )


def _fields_only(s: Option) -> bool:
    """A name, but nothing to draw: what it says is for the curves of that name."""
    return "name" in s and "data" not in s and "encode" not in s


def many(x: Any) -> list[Any]:
    return [] if x is None else list(x) if isinstance(x, (list, tuple)) else [x]


def xy(
    kind: str,
    data: Any,
    y: str | Sequence[str] | None = None,
    x: str | None = None,
    by: str | None = None,
    **series: Any,
) -> Option:
    """The option for a kind with x and y: a series for each column y, and with data as {name: a source} for each name."""
    # else they are its columns
    several = isinstance(data, dict) and any(
        isinstance(v, (str, Path))
        or hasattr(v, "columns")
        or getattr(v, "ndim", 0) == 2
        or isinstance(v, (list, tuple))
        and v
        and isinstance(v[0], (dict, list, tuple))
        for v in data.values()
    )
    named = data if several else {None: data}
    out = {
        "dataset": [{"source": s} for s in named.values()]
        if len(named) > 1
        else {"source": next(iter(named.values()))},
        "xAxis": {},
        "yAxis": {},
        "series": [],
    }
    for i, name in enumerate(named):
        for one in many(y) or [None]:
            encode = {k: v for k, v in (("x", x), ("y", one), ("by", by)) if v is not None}
            called = {} if name is None else {"name": f"{name} {one}" if len(many(y)) > 1 else str(name)}
            out["series"].append(
                {"type": kind, **called, **({"datasetIndex": i} if i else {}), "encode": encode, **series}
            )
    return out


def files(option: Option) -> list[str]:
    """Those that it names as sources."""
    return list(
        dict.fromkeys(
            str(d["source"]) for d in many(option.get("dataset")) if isinstance(d.get("source"), (str, Path))
        )
    )


def moved(option: Option, to: Callable[[Any], object] = str) -> Option:
    """The same as JSON, with to(file) for each file; a DataFrame becomes rows."""

    def one(s: Any) -> Any:
        return (
            str(to(s))
            if isinstance(s, (str, Path))
            else plain([*tables.rows(s)] if hasattr(s, "columns") else s)
        )

    data = [
        {
            **plain({k: v for k, v in d.items() if k != "source"}),
            **({"source": one(d["source"])} if "source" in d else {}),
        }
        for d in many(option.get("dataset"))
    ]
    return plain({k: v for k, v in option.items() if k != "dataset"}) | ({"dataset": data} if data else {})


def plain(x: Any) -> Any:
    """Lists and numbers instead of what numpy and pandas have; what JSON cannot have becomes a text, also nan and infinite."""
    if isinstance(x, dict):
        return {str(k): plain(v) for k, v in x.items()}
    if hasattr(x, "tolist") or hasattr(x, "to_list"):
        return plain((getattr(x, "tolist", None) or x.to_list)())
    if isinstance(x, (list, tuple, range, set)) or hasattr(x, "__next__"):
        return [plain(v) for v in x]
    finite = not isinstance(x, float) or math.isfinite(x)
    return x if finite and (x is None or isinstance(x, (str, int, float, bool))) else str(x)


# -- an option with its data ---------------------------------------------------------------------------------------------
def filled(
    option: Option, root: Path | str = ".", most: int = MOST, so_far: dict[str, str] | None = None
) -> Option:
    """The option as ECharts takes it: each series has its data. A dataset stays only for what lane does not read. In "lane" is what there is to say of the reading.
    so_far: for a file that is read again and again, what was read of it, so that only what it has more is read."""
    out, given = plain({k: v for k, v in option.items() if k != "dataset"}), many(option.get("dataset"))
    notes: dict[str, Any] = {"later": []}
    by = any("by" in s.get("encode", ()) for s in many(out["series"]))
    series, named = [], []
    for s in many(out["series"]):
        (named if _fields_only(s) and (by or "type" not in s) else series).append(s)
    got: Curves = {}
    matrices: set[int] = set()
    for n, d in enumerate(given):
        its = {
            i: s
            for i, s in enumerate(series)
            if s.get("datasetIndex", 0) == n
            and s["type"] in NEEDS
            and "encode" in s
            and "data" not in s
            and "source" in d
        }
        for i in [i for i, s in its.items() if s["type"] == "heatmap" and "value" not in s["encode"]]:
            s = its.pop(i)
            matrices.add(i)
            axes = (axis(out, a, s) for a in ("xAxis", "yAxis"))
            got[i] = {"": (_matrix(d["source"], root, notes, *axes), {})}
        if its:
            logs = {i: _logs(out, s) for i, s in its.items()}
            got |= _read(its, d["source"], root, notes, most, logs, so_far, str(n))
    for which, at in (("xAxis", 0), ("yAxis", 1)):
        out[which] = out.get(which, {}) if got else out.get(which)
        for n, a in enumerate(many(out[which])):
            its = {i: series[i] for i in got if series[i].get(f"{which}Index", 0) == n}
            if at == 0 and (counted := [i for i in its if series[i]["type"] == "histogram"]):
                a.update({"type": "category", "data": _count(counted, series, got)})
            elif at == 0 or all(s["type"] == "heatmap" for s in its.values()):
                # a matrix has its places already, and two of its columns may have the same name
                _categories(a, at, {i: s for i, s in its.items() if i not in matrices}, got)
            called = {
                "count"
                if at and s["type"] == "histogram"
                else str(s["encode"].get("xy"[at]) or ("" if at or s["type"] == "heatmap" else "row"))
                for s in its.values()
            }
            if len(called) == 1 and called != {""}:
                a.setdefault("name", *called)  # all on this axis are the same
    out["series"] = [
        x
        for i, s in enumerate(series)
        for x in (_filled(s, got[i], most, _logs(out, s)[0]) if i in got else [_counted(s, _logs(out, s)[1])])
    ]
    for more in named:
        its = [
            s
            for s in out["series"]
            if s.get("name") == more["name"] and more.get("datasetIndex") in (None, s.get("datasetIndex", 0))
        ]
        for s in its:
            s.update({k: v for k, v in more.items() if k not in ("type", "datasetIndex")})
        if not its and any(k.startswith("mark") for k in more):
            out["series"].append(more)  # a line or an area of its own
        elif not its:
            notes.setdefault("unmatched", []).append(str(more["name"]))
    if any("data" not in s for s in out["series"]) and given:
        out["dataset"] = moved(
            {
                "dataset": [
                    {**d, "source": [*tables.rows(d["source"], root, notes)]}
                    if isinstance(d.get("source"), (str, Path))
                    else d
                    for d in given
                ]
            }
        )["dataset"]
    for v in many(out.get("visualMap")):  # ECharts would take 0 and 200
        if v.get("type") != "piecewise" and (
            values := [
                x
                for i in many(v.get("seriesIndex", [*range(len(out["series"]))]))
                for p in out["series"][i].get("data", [])
                if type(x := many(p)[-1]) in (int, float)
            ]
        ):
            v.setdefault("min", min(values)), v.setdefault("max", max(values))
    return {k: v for k, v in out.items() if v is not None} | {"lane": {k: v for k, v in notes.items() if v}}


def _counted(s: Option, log: bool) -> Option:
    """A series whose data the option has itself, with how many of its values are no number, or have no place on a logarithmic axis."""
    data: list[Any] = s["data"] if isinstance(s.get("data"), list) else []
    values = (p.get("value") if isinstance(p, dict) else p for p in data)
    last = [(many(v) or [None])[-1] for v in values]
    bad = sum(map(tables.no_number, last))
    below = sum(type(v) in (int, float) and v <= 0 for v in last) if log else 0
    return (
        {**s, "gaps": bad + below, **_why({NAN if bad else None, BELOW if below else None})}
        if bad or below
        else s
    )


def _weight(smooth: float | bool | None) -> float:
    """As encode has it: a number below 1, or True."""
    if smooth is not None and not 0 <= smooth <= 1:
        raise ValueError(f"smooth is a number from 0 to 1, as 0.9, not {smooth}")
    return 0.9 if smooth in (True, 1) else float(smooth or 0)


def _why(what: set[str | None]) -> dict[str, str]:
    return {"why": " or ".join(x for x in (NAN, BELOW) if x in what)} if BELOW in what else {}


def _logs(option: Option, s: Option) -> list[bool]:
    """Whether the x and the y of a series are on a logarithmic axis."""
    drawn = s["type"] in ("line", "scatter", "bar")
    return [
        drawn and bool(option.get(a)) and axis(option, a, s).get("type") == "log" for a in ("xAxis", "yAxis")
    ]


def _filled(s: Option, lines: dict[str, tuple[Points, Facts]], most: int, log: bool) -> Iterator[Option]:
    """The series that one with `encode` stands for."""
    s = {k: v for k, v in s.items() if k not in ("datasetIndex", "bins")}
    e = s.pop("encode")
    if s["type"] == "histogram" and not e.get("by"):
        lines = {"count": next(iter(lines.values()))}
    # those that never had a number last
    for name, (points, facts) in sorted(lines.items(), key=lambda x: not x[1][0]):
        called = {"name": s["name"] if len(lines) == 1 and "name" in s else name} if name else {}
        if s["type"] == "line":
            points = thin(sorted(points, key=lambda p: p[0]), most, log)
            if even := facts.pop("smoothed", None):  # what there is stands pale behind it
                yield {**s, **called, "data": points, "pale": True}
                points = thin(even, most, log)
        look = (
            {
                "type": "bar",
                "barGap": "-100%",
                "barCategoryGap": "4%",
                **({"itemStyle": {"opacity": 0.6}} if len(lines) > 1 or "name" in s else {}),
            }
            if s["type"] == "histogram"
            else {}
        )
        yield {
            **s,
            **look,
            **called,
            "data": points,
            **facts,
        }


def axis(out: Option, which: str, s: Option) -> Option:
    """The axis of a series: there may be one, or several."""
    axes = many(out.setdefault(which, {}))
    return axes[min(s.get(f"{which}Index", 0), len(axes) - 1)]


class _Reading:
    """What was read of a source for all of its series. A point is [x, y], of a histogram [x], of a heatmap [x, y, value]; where a line has no number
    between two others, [x, None]. logs: whether x and y of a series are logarithmic, where nothing at 0 or below has a place."""

    def __init__(self, series: dict[int, Option], most: int, logs: dict[int, list[bool]]) -> None:
        self.series, self.most, self.logs = series, most, logs
        self.columns = {i: many(s["encode"].get("y")) for i, s in series.items()}
        self.lines: dict[int, dict[str, _Line]] = {i: {} for i in series}
        self.seen: dict[str, None] = {}  # all columns
        self.n = 0  # rows
        self.place = tables.Place()

    def read(self, source: Any, root: Path | str, notes: dict[str, Any], again: bool) -> str | None:
        """Take in the rows from `place` on. again: returns what goes on from here when a file has more of them, without the last one, which may be half."""
        kept, rows = None, tables.rows(source, root, notes, self.place)
        row = next(rows, None)
        while row is not None:
            after = next(rows, None)
            if after is None and again:
                self.place.mark(Path(root) / Path(source).expanduser())
                kept = base64.b64encode(pickle.dumps(self)).decode()
            self.add(row)
            row = after
        return kept

    def add(self, row: dict[str, Any]) -> None:
        self.n += 1
        self.seen.update(dict.fromkeys(row))
        for i, s in self.series.items():
            e, lines, ys = s["encode"], self.lines[i], self.columns[i]
            if "x" not in e and not lines:
                usual = [*row][:1] if s["type"] == "histogram" else ["step"] if ys else ["step", "x"]
                if x := next(
                    (k for k in usual if k in row and (len(row) > 1 or s["type"] == "histogram")), None
                ):
                    e["x"] = x
            if s["type"] in ("histogram", "heatmap"):
                ys = [None]
            elif not ys:  # as DataFrame.plot() does: all columns with numbers
                ys = self.columns[i] = [
                    k
                    for k, v in row.items()
                    if k not in (e.get("x"), e.get("by")) and type(tables.cell(v)) in (int, float)
                ]
            for y in ys:
                name = (
                    ""
                    if s["type"] == "heatmap"
                    else " ".join(
                        [str(row.get(e.get("by")))] * ("by" in e)
                        + [str(y or e.get("x"))] * ("by" not in e or len(ys) > 1)
                    )
                )
                point = [
                    tables.cell(row.get(e[k] if k != "y" or y is None else y))
                    if k in e or k == "y"
                    else self.n
                    for k in NEEDS[s["type"]]
                ]
                if any(x in (None, "") for x in point[:-1]):
                    continue
                number = type(point[-1]) in (int, float)
                below = [
                    log and type(v) in (int, float) and v <= 0  # ty: ignore[unsupported-operator]
                    for v, log in zip(point, self.logs[i], strict=False)
                ]
                if not number and (
                    point[-1] in (None, "") or s["type"] != "histogram" and not tables.no_number(point[-1])
                ):
                    continue
                if not (line := lines.get(name)):
                    if s["type"] == "line":
                        stepped = str(e.get("x")).endswith("step")
                        line = _Line(self.most, stepped, self.logs[i][0], _weight(e.get("smooth")))
                    else:
                        line = _Line(None, log=self.logs[i][0])
                    lines[name] = line
                line.why.add(BELOW if any(below) else None if number else NAN)
                if any(tables.no_number(x) for x in point[:-1]) or any(below[:-1]):
                    line.lost += 1
                elif number and not any(below):
                    line.add(point)
                elif s["type"] == "line":
                    line.add([point[0], None])
                else:
                    line.lost += 1


def _read(
    series: dict[int, Option],
    source: Any,
    root: Path | str,
    notes: dict[str, Any],
    most: int,
    logs: dict[int, list[bool]],
    so_far: dict[str, str] | None,
    key: str,
) -> Curves:
    """The points of these series. so_far: what was read of files of lines that grow, which goes on from there."""
    lines = isinstance(source, (str, Path)) and Path(source).suffix.lower() not in (".json", ".parquet")
    again = lines and so_far is not None and all(s["type"] == "line" for s in series.values())
    key += f" {os.stat(__file__).st_mtime_ns}"  # an agent can change this file
    its, kept = _Reading(series, most, logs), so_far.get(key) if again and so_far else None
    if kept:
        old: _Reading = pickle.loads(base64.b64decode(kept))
        if old.place.holds(Path(root) / Path(source).expanduser()):
            its = old
            for i, s in series.items():  # with the columns that it has found
                s["encode"] = old.series[i]["encode"]
    if (kept := its.read(source, root, notes, again)) and so_far is not None:
        so_far[key] = kept
    seen = its.seen
    if not seen:
        raise tables.Half("none of its lines can be read" if notes.get("damaged") else "it is empty")
    got = {i: {name: line.done() for name, line in lines.items()} for i, lines in its.lines.items()}
    drawn = any(points for lines in got.values() for points, _ in lines.values())
    asked = [
        (k, e[k]) for s in series.values() if (e := s["encode"]) for k in ("x", "y", "value", "by") if k in e
    ]
    later = [k for at, k in asked if at in ("y", "value") for k in many(k) if k not in seen]
    if missing := [k for at, k in asked if at in ("x", "by") and k not in seen] + ([] if drawn else later):
        raise ValueError(f"there is no column {missing[0]!r}, but {', '.join(map(str, seen))}")
    if not drawn:
        above = " above 0, as its axis is logarithmic," if any(map(any, logs.values())) else ""
        raise ValueError(
            f"there are no numbers{above} in {', '.join(dict.fromkeys(str(k) for at, ks in asked if at != 'by' for k in many(ks) if at == 'y' or not any(a == 'y' for a, _ in asked)))}"
        )
    notes["later"] += later
    return got


class _Stretch:
    """A part of an axis: how many points it has, the first, last, lowest and highest of them, and where it is no number (`None`): `gaps` of these
    have a number after them, the other `nans`, from `nan` on, have none."""

    __slots__ = ("end", "first", "gap", "gaps", "high", "last", "low", "n", "nan", "nans", "start", "sum")

    def __init__(self) -> None:
        self.n = self.gaps = self.nans = 0
        self.sum = 0.0
        self.start: Any = None
        self.end: Any = None
        self.first = self.last = self.low = self.high = self.gap = self.nan = None

    def add(self, p: list[Any]) -> None:
        x, y = p[0], p[1]
        self.n += 1
        if self.start is None or x < self.start:
            self.start = x
        if self.end is None or x > self.end:
            self.end = x
        if y is None:
            if self.last and x <= self.last[0]:
                self.gaps, self.gap = self.gaps + 1, p
            else:
                self.nans += 1
                self.nan = p if not self.nan or x < self.nan[0] else self.nan
            return
        if self.nan and x >= self.nan[0]:
            self.gaps, self.gap, self.nans, self.nan = self.gaps + self.nans, self.nan, 0, None
        self.sum += y
        if not self.last:
            self.first = self.last = self.low = self.high = p
            return
        if x < self.first[0]:
            self.first = p
        if x >= self.last[0]:
            self.last = p
        if y < self.low[1]:
            self.low = p
        if y > self.high[1]:
            self.high = p

    def kept(self) -> Points:
        """What is known of its points, in their order."""
        some = (self.first, self.low, self.high, self.last, self.gap, self.nan)
        return sorted({id(p): p for p in some if p}.values(), key=lambda p: p[0])

    def join(self, after: _Stretch) -> None:
        """Take in the one after it."""
        n, holes = self.n + after.n, self.gaps + self.nans + after.gaps + after.nans
        nans, total = after.nans + (0 if after.last else self.nans), self.sum + after.sum
        for p in after.kept():
            self.add(p)
        self.start, self.end = min(self.start, after.start), max(self.end, after.end)
        self.n, self.gaps, self.nans, self.sum = n, holes - nans, nans, total

    def cut(self, x: float) -> int:
        """Forget what is at x or after it. Returns how many points that are, if they have the same distance."""
        mean = self.mean()
        n, start, end, rest = self.n, self.start, self.end, [p for p in self.kept() if p[0] < x]
        left = min(n, max(1, math.ceil(round((x - start) / (end - start) * (n - 1), 6))))
        self.__init__()
        for p in rest:
            self.add(p)
        self.start, self.end, self.n = start, start + (end - start) * (left - 1) / max(1, n - 1), left
        self.sum = mean[1] * (left - self.gaps - self.nans)
        return n - left

    def mean(self) -> tuple[Any, float, int]:
        """Where it ends, the mean of its numbers, and how many these are."""
        numbers = self.n - self.gaps - self.nans
        return self.last and self.last[0], self.sum / max(1, numbers), numbers


class _Line:
    """The points of one series as they are read, [x, None] where it is no number: all of them, or if they are more than `most`, of equal stretches of the axis the
    lowest and the highest, so that no peak gets lost however long it is. Of a line along steps only the run as it counts: a step that goes back is
    that of a run which went on from there, and what was at or after it no longer counts. A step that repeats is one more point."""

    def __init__(self, most: int | None, stepped: bool = False, log: bool = False, smooth: float = 0) -> None:
        self.most, self.stepped, self.log, self.smooth = most, stepped, log, smooth
        self.points: Points = []  # that are in no stretch yet
        self.stretches: dict[int, _Stretch] = {}  # {its place on the axis, in units of `wide`: …}
        self.wide = 0.0
        self.lost = 0  # values that are no number and have no place
        self.named = False  # a name has no place by itself, so all of them stay
        self.why: set[str | None] = set()  # what there was instead of numbers
        self.all: _Line | None = None  # also with what no longer counts, once there is something
        self.end: Any = None  # the last step
        self.added = self.falls = self.earlier = 0
        self.back: Any = None  # the earliest step it went back to

    def add(self, point: list[Any]) -> None:
        if self.stepped:
            self.added, x = self.added + 1, point[0]
            if isinstance(x, str):  # names have no order to go back in
                self.stepped = False
            elif self.end is not None and x < self.end:
                self._back_to(x)
            self.end = x
        if self.all:
            self.all.add(point)
        self.named = self.named or isinstance(point[0], str)
        self.points.append(point)
        if self.most and len(self.points) > self.most and not self.named:
            self._fold()

    def _back_to(self, x: float) -> None:
        if not self.all:
            self.all = _Line(self.most, log=self.log, smooth=self.smooth)
            self.all.points, self.all.wide = [*self.points], self.wide
            self.all.stretches = {k: copy.copy(s) for k, s in self.stretches.items()}
        self.falls += 1
        self.back = x if self.back is None else min(x, self.back)
        while self.points and self.points[-1][0] >= x:
            self.points.pop()
            self.earlier += 1
        while not self.points and self.stretches:
            k = next(reversed(self.stretches))
            if self.stretches[k].start < x:
                if self.stretches[k].end >= x:
                    self.earlier += self.stretches[k].cut(x)
                break
            self.earlier += self.stretches.pop(k).n

    def _fold(self) -> None:
        """Put the points into the stretches. If these get too many, each two become one."""
        most = max(2, (self.most or MOST) // 2 - 1)
        at = [math.log(p[0]) if self.log else p[0] for p in self.points]
        self.wide = self.wide or (max(at) - min(at)) / (most - 1) or 1.0
        for x, p in zip(at, self.points, strict=True):
            k = math.floor(x / self.wide)
            if not (s := self.stretches.get(k)):
                s = self.stretches[k] = _Stretch()
            s.add(p)
            while len(self.stretches) > most:
                old, self.stretches, self.wide = self.stretches, {}, 2 * self.wide
                for k, s in sorted(old.items()):
                    if there := self.stretches.get(k // 2):
                        there.join(s)
                    else:
                        self.stretches[k // 2] = s
        self.points = []

    def thinned(self) -> Points:
        """In the order of x: of each stretch the lowest, the highest and a gap, and always the first and the last."""
        parts = [s for _, s in sorted(self.stretches.items())]
        ends = [s for s in parts if s.last]
        keep = [p for s in parts for p in (s.low, s.high, s.gap)]
        keep += [ends[0].first, ends[-1].last] if ends else []
        return sorted({id(p): p for p in keep if p}.values(), key=lambda p: p[0])

    def done(self) -> tuple[Points, Facts]:
        # if steps go back often, the rows have another order, such as the newest first
        if self.all and (not self.stepped or self.falls > max(1, self.added / 3)):
            return self.all.done()
        if self.most is None:
            return self.points, {"gaps": self.lost, **_why(self.why)} if self.lost else {}
        whole = _Stretch()
        if self.stretches:
            self.points = [p for p in self.points if not isinstance(p[0], str)]
            self._fold()
            for _, s in sorted(self.stretches.items()):
                whole.join(s)
            points = self.thinned()
            parts = [s.mean() for _, s in sorted(self.stretches.items()) if s.last]
        else:
            place = lambda x: (1, tables.counted(x)) if isinstance(x, str) else (0, x)
            rows = sorted(self.points, key=lambda p: (place(p[0]), p[1] is not None))
            for i, p in enumerate(rows):
                whole.add([i, p[1], p[0]])
            whole.nan = whole.nan and [whole.nan[2]]
            last = whole.last[0] if whole.last else 0
            parts = [(p[0], p[1], 1) for p in rows if p[1] is not None]
            points = [p for p in self.points if p[1] is not None]
            points += [p for p in rows[:last] if p[1] is None]
        facts = {
            **({"nan": whole.nan[0]} if whole.nan else {}),
            **({"gaps": whole.gaps + self.lost} if whole.gaps or self.lost else {}),
            **_why(self.why),
            **(
                {"mean": self.smooth, "smoothed": smoothed(parts, self.smooth)}
                if self.smooth and parts
                else {}
            ),
            **({"earlier": self.earlier, "back": self.back} if self.earlier else {}),
        }
        return points, facts


def _matrix(source: Any, root: Path | str, notes: dict[str, Any], ax: Option, ay: Option) -> Points:
    """The points of a matrix, a wide table or {row: {column: number}}; the axes get the names of its columns and rows, unless they have some."""
    v, rows = source, None
    if isinstance(v, (str, Path)):
        path = Path(root) / Path(v).expanduser()
        whole = path.suffix.lower() in (".json", ".parquet")
        v = tables.whole(path)[0] if whole else [*tables.rows(path, notes=notes)]
    if hasattr(v, "columns") and hasattr(v, "index"):  # pandas
        rows, columns, v = [*map(str, v.index)], [*map(str, v.columns)], plain(v.values)  # ty: ignore[invalid-argument-type]
    else:
        v = plain([*tables.rows(v)] if hasattr(v, "columns") else v)
        rows, v = ([*v], [*v.values()]) if isinstance(v, dict) else (None, v)
        if v and all(isinstance(r, dict) for r in v):
            columns = [*dict.fromkeys(k for r in v for k in r)]
            v = [[r.get(c) for c in columns] for r in v]
        else:
            columns = [*map(str, range(len(v[0])))] if v and isinstance(v[0], list) else []
    if not v or not all(isinstance(r, list) and len(r) == len(columns) for r in v):
        raise ValueError("a heatmap is a matrix, or rows with the columns x, y and value")
    for a, own, what in ((ax, columns, "columns"), (ay, rows or [*map(str, range(len(v)))], "rows")):
        a.update({"type": "category", "data": a.get("data") or own})
        if len(a["data"]) != len(own):
            raise ValueError(f"{len(a['data'])} labels for {len(own)} {what}")
    return [[i, j, x] for j, r in enumerate(v) for i, x in enumerate(r)]


def _categories(ax: Option, at: int, series: dict[int, Option], got: Curves) -> None:
    """Names have no distance: they stand one after the other, those of bars in the order of the rows. All series on the axis share them."""
    if not series:
        return
    points = [p for i in series for ps, facts in got[i].values() for p in (*ps, *facts.get("smoothed", ()))]
    bars, cells = (any(s["type"] == x for s in series.values()) for x in ("bar", "heatmap"))
    texts = any(isinstance(p[at], str) for p in points)
    # ECharts draws nothing of a heatmap between axes of numbers
    if ax.get("type", "category") != "category" or not (bars or cells or texts):
        return
    names = [
        *dict.fromkeys(
            str(x)
            for x in (
                (p[at] for p in points)
                if bars
                else sorted((p[at] for p in points), key=tables.counted if texts else None)
            )
        )
    ]
    names = [*dict.fromkeys([*map(str, ax.get("data") or []), *names])]
    place = {k: i for i, k in enumerate(names)}
    ax.update({"type": "category", "data": names})
    for p in points:
        p[at] = place[str(p[at])]


def _count(places: list[int], series: list[Option], got: Curves) -> list[str]:
    """How many values are in each of some equal ranges, the same for all: the names of the ranges, and in `got` the counts."""
    every = [p[0] for i in places for ps, _ in got[i].values() for p in ps]
    bins = next(
        (series[i]["bins"] for i in places if series[i].get("bins")),
        min(60, 2 * math.ceil(math.log2(len(every)) + 1)),
    )
    wide = (max(every) - min(every)) / bins or 1
    power = 10 ** math.floor(math.log10(wide))
    wide = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= wide * 0.999)
    first, last = (math.floor(f(every) / wide) for f in (min, max))
    for i in places:
        for ps, _ in got[i].values():
            counts = [[n, 0] for n in range(last - first + 1)]
            for (v,) in ps:
                counts[math.floor(v / wide) - first][1] += 1
            ps[:] = counts
    return [f"{n * wide:.6g}" for n in range(first, last + 1)]


def smoothed(parts: Iterable[tuple[Any, float, int]], weight: float) -> Points:
    """The exponential mean of TensorBoard: each value counts `weight` as much as the one after it. A part is (x, the mean of so many values, how many)."""
    out, mean, all_ = [], 0.0, 0.0
    for x, y, n in parts:
        mean, all_ = (weight**n * old + (1 - weight**n) * new for old, new in ((mean, y), (all_, 1)))
        out.append([x, mean / all_])
    return out


def thin(points: Points, most: int, log: bool = False) -> Points:
    """At most about this many points, as _Line keeps them. Those that are not in the order of x, such as a spiral, and names have their place by number."""
    if len(points) <= most:
        return points
    placed = all(type(p[0]) in (int, float) for p in points) and all(
        a[0] <= b[0] for a, b in itertools.pairwise(points)
    )
    line = _Line(most, log=log and placed and points[0][0] > 0)
    line.points = points if placed else [[i, p[1], p] for i, p in enumerate(points)]
    line._fold()
    return line.thinned() if placed else [p[2] for p in line.thinned()]


# -- the same as numbers and in words -----------------------------------------------------------------------------------------
def names(option: Option, which: str, s: Option) -> list[Any] | None:
    """The names on the axis of a series, None if there are numbers."""
    a = axis({**option}, which, s)
    return a.get("data") if a.get("type") == "category" else None


def pairs(s: Option) -> list[tuple[Any, float]]:
    """[(x, y)] of a series, those with a number."""
    points = [p.get("value") if isinstance(p, dict) else p for p in s.get("data") or []]
    points = [(p[0], p[1]) if isinstance(p, list) and len(p) > 1 else (i, p) for i, p in enumerate(points)]
    return [p for p in points if type(p[1]) in (int, float)]


def distinct(names: Iterable[str], most: int) -> dict[str, str]:
    """The names, each in about so many characters if they still differ then: where the long ones begin and end alike goes first, then the middle."""
    names = [*dict.fromkeys(names)]
    parts = {n: re.findall(r"[^-_/ ,=.]*[-_/ ,=.]?", n)[:-1] for n in names if len(n) > most}
    least = min(map(len, parts.values()), default=1) - 1  # something is left of each
    same = lambda some: len(os.path.commonprefix(some)) if len(some) > 1 else 0  # of lists, too
    a = min(least, same([*parts.values()]))
    b = min(least - a, same([p[::-1] for p in parts.values()]))
    out = {n: n for n in names}
    for n, p in parts.items():
        new = "…" * bool(a) + "".join(p[a : len(p) - b]) + "…" * bool(b)
        out[n] = new if len(new) <= most else f"{new[: most // 2]}…{new[most // 2 + 1 - most :]}"
    often = Counter(out.values())
    return {n: new if often[new] == 1 else n for n, new in out.items()}


def left_out(s: Option) -> str:
    """What this series does not show of its data, else ""."""
    out, kind, gaps, why = [], s.get("type"), s.get("gaps"), s.get("why", NAN)
    if "nan" in s:
        out.append(f"{why} from {s['nan']} on")
    if gaps:
        out.append(f"gaps at {gaps} {why}" if kind == "line" else f"{gaps} {why} left out")
    if "earlier" in s:
        out.append(f"without {s['earlier']} earlier points, as the steps went back to {s['back']}")
    if kind == "bar" and (n := len(pairs(s)) - len({x for x, _ in pairs(s)})):
        out.append(f"{n} bars lie over others of the same x")
    return ", ".join(out)


def lacking(series: list[Option], most: int = 3) -> str:
    """The same of a chart, in one phrase."""
    out = [
        f"{s['name']}: {what}" if s.get("name") and len(series) > 1 else what
        for s in series
        if (what := left_out(s))
    ]
    return "; ".join(out[:most] + [f"and more in {len(out) - most} series"] * (len(out) > most))


def table(option: Option) -> tables.Table | None:
    """{columns, rows, total} of what a filled option draws. None: lane does not know this kind of chart."""
    series, out = option["series"], None
    called = [str(s.get("name") or f"series {i}") for i, s in enumerate(series)]
    if len({*called}) < len(called):  # the same runs on other axes, or smoothed
        y = lambda s: axis(option, "yAxis", s).get("name", "")
        called = [
            f"{n} {y(s)}".rstrip() + " smoothed" * ("mean" in s) for n, s in zip(called, series, strict=True)
        ]
    if not all(s.get("data") or left_out(s) for s in series) or not any(s.get("data") for s in series):
        return None
    if all(s["type"] in ("line", "scatter", "bar") for s in series):
        cats = names(option, "xAxis", series[0])
        at: dict[Any, dict[int, list[float]]] = {}  # x → series → its values there
        for i, one in enumerate(series):
            for x, y in pairs(one):
                at.setdefault(x, {}).setdefault(i, []).append(y)
        keys = sorted(at) if not any(isinstance(x, str) for x in at) else at
        out = (
            [axis({**option}, "xAxis", series[0]).get("name") or "x", *called],
            [
                [
                    cats[x] if cats and type(x) is int and x < len(cats) else x,
                    *(at[x][i][j] if j < len(at[x].get(i, ())) else None for i in range(len(series))),
                ]
                for x in keys
                for j in range(max(map(len, at[x].values())))
            ],
        )
    elif (
        len(series) == 1
        and series[0]["type"] == "heatmap"
        and (xs := names(option, "xAxis", series[0]))
        and (ys := names(option, "yAxis", series[0]))
    ):
        at = {(p[0], p[1]): p[2] for p in series[0]["data"]}
        out = ["", *xs], [[y, *(at.get((i, j)) for i in range(len(xs)))] for j, y in enumerate(ys)]
    elif all(
        isinstance(p, dict) and "name" in p and type(p.get("value")) in (int, float)
        for s in series
        for p in s["data"]
    ):
        out = ["name", "value"], [[p["name"], p["value"]] for s in series for p in s["data"]]
    return out and {"columns": out[0], "rows": out[1], "total": len(out[1])}


def said(option: Option) -> str:
    """The chart in words, short: for the agent, and for those who cannot draw it."""
    series, notes = option["series"], option.get("lane") or {}
    titles = [t for t in many(option.get("title")) if t.get("text")]
    title = next((f": {t['text']}" for t in titles if "gridIndex" not in t), "")
    out, t = [f"{' and '.join(dict.fromkeys(s['type'] for s in series))} chart{title}"], table(option)
    curves = all(s["type"] in ("line", "scatter") for s in series)
    large = t and series[0]["type"] == "heatmap" and len(t["rows"]) * len(t["columns"]) > 150
    if curves:
        shown, parts = [(i, s) for i, s in enumerate(series) if not s.get("pale")], {}
        for i, s in shown[:LINES]:
            called = str(s.get("name") or f"series {i}") + (
                f", smoothed by {s['mean']}" if "mean" in s else ""
            )
            if s.get("data") or left_out(s):
                at = s.get("xAxisIndex", 0), s.get("yAxisIndex", 0)
                parts.setdefault(at, []).append(f"- {_line(s, called, names(option, 'xAxis', s))}")
        for (_, y), lines in parts.items():
            ax = axis(
                option, "yAxis", {"yAxisIndex": y}
            )  # two charts beside each other may have the same runs
            head = [t["text"] for t in titles if t.get("gridIndex", -1) == ax.get("gridIndex", 0)]
            head += filter(None, [ax.get("name")])
            out += [f"{', '.join(head) or f'y axis {y}'}:"] * (len(parts) > 1) + lines
        out += [f"… {len(shown) - LINES} more"] * (len(shown) > LINES)
    elif t and large and any(type(x) in (int, float) for r in t["rows"] for x in r[1:]):
        low, high = (
            f(
                (
                    (x, c, r[0])
                    for r in t["rows"]
                    for c, x in zip(t["columns"][1:], r[1:], strict=True)
                    if type(x) in (int, float)
                ),
                key=lambda q: q[0],
            )
            for f in (min, max)
        )
        out.append(
            f"- {len(t['rows'])} × {len(t['columns']) - 1}: lowest {low[0]:.4g} at x {low[1]}, y {low[2]}; highest {high[0]:.4g} at x {high[1]}, y {high[2]}"
        )
    elif t:
        out.append("\n" + tables.markdown(t))
    if not curves and (lost := lacking(series, LINES)):
        out.append(f"[{lost}]")
    out += [f"[{lost}]"] if (lost := tables.damaged(notes)) else []
    out += [f"no column so far: {', '.join(notes['later'])}"] if notes.get("later") else []
    out += [f"no curve named {', '.join(notes['unmatched'])}"] if notes.get("unmatched") else []
    return "\n".join(out)


def _line(s: Option, name: str, names: list[Any] | None = None, some: int = 8) -> str:
    """A curve in words: a few points, evenly, then the lowest and the highest."""
    if not (p := pairs(s)):
        return f"{name}: no number, {left_out(s)}"
    pick = [p[round(i * (len(p) - 1) / (some - 1))] for i in range(some)] if len(p) > some else p
    xs = [q[0] for q in p]
    if (
        len(p) > some
        and s["type"] == "line"
        and all(type(x) in (int, float) for x in xs)
        and xs == sorted(xs)
    ):
        # evenly along x, as a long one is thinned
        at = [bisect_left(xs, xs[0] + (xs[-1] - xs[0]) * i / (some - 1)) for i in range(some)]
        pick = [p[i] for i in dict.fromkeys([*at[:-1], len(p) - 1])]
    word = lambda q: (
        f"{q[1]:.4g} at {names[q[0]] if names and type(q[0]) is int else q[0] if isinstance(q[0], str) else format(q[0], '.10g')}"
    )
    low, high = (f(p, key=lambda q: q[1]) for f in (min, max))
    end = f"; {what}" if (what := left_out(s)) else ""
    return f"{name}: {', '.join(map(word, pick))} (last){end}; lowest {word(low)}, highest {word(high)}"


def block(option: Option, out: Path) -> dict[str, Any]:
    """The fields of its block: with as many points as a terminal can show, and if there are more, the name of the file `out` that has them all."""
    notes, n = option.pop("lane"), max(20, POINTS // len(option["series"]))
    small = {
        **option,
        "series": [
            {**s, "data": thin(s["data"], n, _logs(option, s)[0])}
            if s["type"] in ("line", "scatter")
            and len(s.get("data") or []) > n
            and all(
                isinstance(p, list) and len(p) == 2 and (p[1] is None or type(p[1]) in (int, float))
                for p in s["data"]
            )
            else s
            for s in option["series"]
        ],
    }
    return {
        "option": small,
        "md": said({**option, "lane": notes}),
        **notes,
        **({"without": lost} if (lost := lacking(option["series"])) else {}),
        **(tables.aside(option, out) if small != option else {}),
    }


def _made(root: str, out: Path) -> dict[str, Any]:
    option, so_far = json.load(sys.stdin)  # there, as it may be long
    return {**block(filled(option, root, so_far=so_far), out), "so_far": so_far}


if __name__ == "__main__":
    tables.answer(lambda: _made(sys.argv[1], Path(sys.argv[2])))
