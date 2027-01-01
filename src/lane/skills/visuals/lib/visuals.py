"""Charts as options of ECharts, and what the user has on the screen of them. SKILL.md beside this folder says more.

loss = line("runs.jsonl", y="loss", x="step", by="run")  # an option: {"dataset": …, "xAxis": {}, "yAxis": {}, "series": […]}
loss["yAxis"]["type"] = "log"
loss["series"].append({"name": "sparse", "lineStyle": {"type": "dashed"}})  # for that one curve of `by`
show(loss, "loss")  # follows the file; the same name again changes it in place
"""

import copy
import queue
import shutil
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from lane.live import state as state_
from lane.live.charts import many, xy
from lane.live.display import ui

Option = dict  # an option of ECharts; what it can have beyond that is in SKILL.md


def line(
    data: object,
    *,
    y: str | list[str] | None = None,
    x: str | None = None,
    by: str | None = None,
    smooth: float | bool = False,
    **series: object,
) -> Option:
    """The curves that show(data, y=…, x=…, by=…) draws. smooth=0.9: their exponential mean, as in TensorBoard, and pale behind it what there is."""
    out = xy("line", data, y, x, by, **series)
    for s in out["series"] if smooth else ():
        s["encode"]["smooth"] = smooth
    return out


def bar(
    data: object,
    *,
    y: str | list[str] | None = None,
    x: str | None = None,
    by: str | None = None,
    **series: object,
) -> Option:
    """Bars in the order of the rows, one group for each value of `by`."""
    return xy("bar", data, y, x, by, **series)


def scatter(
    data: object,
    *,
    y: str | list[str] | None = None,
    x: str | None = None,
    by: str | None = None,
    **series: object,
) -> Option:
    """Points, a colour for each value of `by`."""
    return xy("scatter", data, y, x, by, **series)


def histogram(
    data: object, *, x: str | None = None, by: str | None = None, bins: int | None = None, **series: object
) -> Option:
    """How often the values of the column x occur."""
    return xy("histogram", data, None, x, by, **({"bins": bins} if bins else {}), **series)


def heatmap(
    data: object,
    *,
    x: str | list | None = None,
    y: str | list | None = None,
    value: str | None = None,
    **series: Any,
) -> Option:
    """A matrix or a wide table, x and y then name its columns and rows; or rows with the columns x, y and value."""
    out: dict[str, Any] = xy("heatmap", data, **series) | {
        "dataset": {"source": data}
    }  # {row: {column: number}} is a matrix, too
    if value:
        out["series"][0]["encode"] = {"x": x, "y": y, "value": value}
    else:
        out["xAxis"], out["yAxis"] = ({"data": list(a)} if a is not None else {} for a in (x, y))
        out["yAxis"]["inverse"] = True  # the first row on top, as a matrix is written  # ty: ignore[invalid-assignment]
    out["visualMap"] = {"calculable": True, "orient": "vertical", "right": 0, "top": "center"}
    return out


def beside(*charts: Option) -> Option:
    """Charts side by side in one, with one zoom."""
    n, out = len(charts), {"dataset": [], "grid": [], "xAxis": [], "yAxis": [], "series": []}
    for i, c in enumerate(copy.copy(c) for c in charts):
        at = {k: len(out[k]) for k in out}
        grids = many(c.get("grid")) or [{}]
        out["grid"] += [
            {"left": f"{100 * i / n + 5:.1f}%", "width": f"{100 / n - 8:.1f}%", **g} for g in grids
        ]
        out["dataset"] += many(c.get("dataset"))
        for a in ("xAxis", "yAxis"):
            out[a] += [{**x, "gridIndex": x.get("gridIndex", 0) + at["grid"]} for x in many(c.get(a)) or [{}]]
        out["series"] += [
            {
                **s,
                **{
                    f"{k}Index": s.get(f"{k}Index", 0) + at[k]
                    # one that only says how a curve looks stays with it, on whichever axis that is
                    for k in ("dataset", "xAxis", "yAxis")
                    if k == "dataset" or "type" in s
                },
            }
            for s in many(c["series"])
        ]
        for k in ("title", "visualMap"):
            for x in many(c.get(k)):
                out.setdefault(k, []).append(
                    {
                        **x,
                        **(
                            {"left": f"{100 * i / n + 5:.1f}%", "gridIndex": at["grid"]}
                            if k == "title"
                            else {"seriesIndex": [at["series"] + j for j in range(len(many(c["series"])))]}
                        ),
                    }
                )
    out["dataZoom"] = [{"type": "inside", "xAxisIndex": "all"}]
    return out


def look(name: str | None = None) -> dict:
    """The picture that the user sees of the visual with this name, for you to look at; without a name of the last one. Returns state(name)."""
    from lane.live import pictures

    got = _ask("look", name)
    if got.get("picture"):
        p = {
            **pictures.of(got["picture"]),  # ty: ignore[invalid-argument-type]
            "title": f"that the user sees of {name}" if name else "that the user sees",
        }
        pictures.give(p)
        print(pictures.for_agent(p))
    return got.get("state") or {}


def state(name: str | None = None) -> dict:
    """What the user sees of it: {"x": [from, to], "zoomed", "pointer": {"x", "y", "nearest"}, "hidden", "text": the numbers in short}, of a page {"url", "title", "console"}."""
    return _ask("state", name).get("state") or {}


def save(name: str, path: str) -> str:
    """Write that picture as a PNG file."""
    got = _ask("save", name)
    if not got.get("picture"):
        raise LookupError(f"the user's window draws {name!r} as text, so there is no picture")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return str(shutil.copyfile(got["picture"], path))


def _ask(what: str, name: str | None) -> dict[str, Any]:
    """Of the windows that show it the one that the user was in last answers for all."""
    rid, got = uuid.uuid4().hex[:8], queue.SimpleQueue()
    rule = state_.loop.on("ui.visual", lambda e: got.put(dict(e)), rid=rid)
    try:
        ui.do(f"visual {what} {rid} {name or ''}")
        all_ = [got.get(timeout=6)]
        with suppress(queue.Empty):
            while True:
                all_.append(got.get(timeout=0.3))
    except queue.Empty:
        raise LookupError("no window shows this conversation now") from None
    finally:
        state_.loop.rules.take(lambda r: r is rule)
    best = max(all_, key=lambda a: ("error" not in a, a.get("used") or 0))
    if "error" in best:
        raise LookupError(best["error"])
    return best
