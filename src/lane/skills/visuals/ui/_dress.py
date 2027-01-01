"""How a chart looks unless its option says otherwise."""

from collections import Counter
from collections.abc import Mapping
from typing import Any

from lane.live.charts import distinct, many, pairs

DARK = ["#83a598", "#fe8019", "#b8bb26", "#d3869b", "#8ec07c", "#fabd2f", "#fb4934", "#a89984"]
LIGHT = ["#076678", "#af3a03", "#79740e", "#8f3f71", "#427b58", "#b57614", "#9d0006", "#7c6f64"]
HEAT = {True: ["#fbf1c7", "#fe8019", "#9d0006"], False: ["#3c3836", "#b57614", "#fbf1c7"]}


def dressed(
    option: Mapping[str, Any], light: bool = False, colours: list[str] | None = None
) -> dict[str, Any]:
    """With a tooltip, zoom, a legend and room for all of it, in colours that go with a terminal. What the option has stays."""
    o = {k: v for k, v in option.items() if k != "lane"}
    series, kinds = many(o["series"]), {s["type"] for s in many(o["series"])}
    flat, many_ = (
        kinds <= {"line", "bar", "scatter", "effectScatter", "candlestick", "boxplot", "custom"},
        len(series) > 1,
    )
    o.setdefault("color", colours or (LIGHT if light else DARK))
    o.setdefault("animation", False)
    o.setdefault("backgroundColor", "transparent")  # the page has that of the terminal
    o.setdefault("textStyle", {"fontSize": 13})
    title = any(t.get("text") for t in many(o.get("title")))
    if title:
        o["title"] = [
            {"left": "center", "top": 0, "textStyle": {"fontSize": 14, "fontWeight": "normal"}, **t}
            for t in many(o["title"])
        ]
    named = [s["name"] for s in series if s.get("name")]
    legend = many_ and len({*named}) > 1 and flat
    if legend:
        short = distinct(map(str, named), 24)
        often = Counter(s.get("name") for s in series if not s.get("pale"))
        now = {str(s["name"]): _now(s) if often[s["name"]] == 1 else "" for s in series if s.get("name")}
        o.setdefault(
            "legend",
            {
                "top": 24 if title else 2,
                "type": "scroll",
                "textStyle": {"fontSize": 13},
                # the page makes a function of it
                "formatter": {n: f"{short[n]} {last}".rstrip() for n, last in now.items()},
            },
        )
    if flat:
        o.setdefault(
            "tooltip",
            {
                "trigger": "item" if kinds <= {"scatter"} else "axis",
                "confine": True,
                "transitionDuration": 0,
            },
        )
        xs = [str(a.get("name")) for a in many(o.get("xAxis"))]
        if alike := [[i for i, x in enumerate(xs) if x == name] for name, n in Counter(xs).items() if n > 1]:
            o.setdefault("axisPointer", {"link": [{"xAxisIndex": some} for some in alike]})
        o.setdefault("dataZoom", [{"type": "inside", "xAxisIndex": "all"}])
    else:
        o.setdefault("tooltip", {"confine": True, "transitionDuration": 0})
    if flat or "heatmap" in kinds:
        top = 14 + 22 * title + 26 * ("legend" in o) + 20 * any(a.get("name") for a in many(o.get("yAxis")))
        side = (
            14 + 62 * any(v.get("orient") == "vertical" for v in many(o.get("visualMap")))
            if not isinstance(o.get("grid"), list)
            else 0
        )
        o["grid"] = [
            {
                "left": 14,
                "right": side or 14,
                "top": top,
                "bottom": 12
                + 14 * any(a.get("name") for a in many(o.get("xAxis")))
                + 48 * any(z.get("type") == "slider" for z in many(o.get("dataZoom"))),
                "containLabel": True,
                **g,
            }
            for g in many(o.get("grid")) or [{}]
        ]
        o["xAxis"] = [_axis(a, True, "heatmap" in kinds, kinds) for a in many(o.get("xAxis")) or [{}]]
        if kinds <= {"line", "scatter"} and all(
            isinstance(p, list) and isinstance(p[0], int) for s in series for p in s.get("data") or []
        ):
            o["xAxis"] = [{"axisPointer": {"label": {"precision": 0}}, **a} for a in o["xAxis"]]
        o["yAxis"] = [_axis(a, False, "heatmap" in kinds, kinds) for a in many(o.get("yAxis")) or [{}]]
    if "visualMap" in o:
        o["visualMap"] = [
            {
                "inRange": {"color": HEAT[light]},
                "itemHeight": 90,
                "itemWidth": 12,
                "precision": 2,
                "textStyle": {"fontSize": 12},
                **v,
            }
            for v in many(o["visualMap"])
        ]
    more = {
        "line": {
            "showSymbol": False,
            "sampling": "minmax",
            "lineStyle": {"width": 1.8},
            "emphasis": {"focus": "series"},
            "blur": {"lineStyle": {"opacity": 0.6}},
        },
        "scatter": {"symbolSize": 6, "itemStyle": {"opacity": 0.8}, "encode": {"tooltip": [0, 1]}},
        "bar": {"barMaxWidth": 60},
        "boxplot": {"itemStyle": {"color": "transparent", "borderWidth": 1.5}, "boxWidth": [20, 60]},
    }
    for s in series:
        if isinstance(s.get("markLine"), dict):
            s["markLine"] = {
                "symbol": "none",
                **s["markLine"],
                "label": {"position": "insideEndTop", **(s["markLine"].get("label") or {})},
            }
    o["series"] = [
        {
            **more.get(s["type"], {}),
            **s,
            **(_pale(s) if s.get("pale") else {}),
            # a point with gaps on both sides is no line, and would not be seen
            **(
                {"showSymbol": True, "symbolSize": 4} if s["type"] == "line" and _alone(s.get("data")) else {}
            ),
        }
        for s in series
    ]
    return o


def _pale(s: Mapping[str, Any]) -> dict[str, Any]:
    """What there is, behind its mean: it has the same name and colour, and no values of its own in the tooltip."""
    look = {"width": 1.2, **(s.get("lineStyle") or {}), "opacity": 0.3}
    return {
        "lineStyle": look,
        "blur": {"lineStyle": {"opacity": 0.2}},
        "tooltip": {"show": False},
        "emphasis": {"disabled": True},
        "silent": True,
    }


def _now(s: Mapping[str, Any]) -> str:
    """The last value of a line."""
    return "nan" if "nan" in s else f"{p[-1][1]:.4g}" if s["type"] == "line" and (p := pairs({**s})) else ""


def _alone(data: object) -> bool:
    """Whether a point of a line stands by itself."""
    if not isinstance(data, list):
        return False
    gap = [True, *(isinstance(p, list) and p[-1] is None or p == "nan" for p in data), True]
    return any(
        before and not here and after for before, here, after in zip(gap, gap[1:], gap[2:], strict=False)
    )


def _axis(a: Mapping[str, Any], x: bool, heat: bool, kinds: set[str]) -> dict[str, Any]:
    type = a.get("type") or ("category" if a.get("data") else "value")
    slots = type == "category" and a.get("boundaryGap") is not False  # each name in the middle of its own
    d = {
        "nameTextStyle": {"fontSize": 13},
        "axisLabel": {
            "fontSize": 13,
            "hideOverlap": True,
            **({"alignMinLabel": "left", "alignMaxLabel": "right"} if x and not slots else {}),
        },
        "type": type,
    }
    if d["type"] in ("value", "log"):
        d |= {"scale": "bar" not in kinds, "splitLine": {"show": not x, "lineStyle": {"opacity": 0.6}}}
        d |= {"min": "dataMin", "max": "dataMax"} if x and kinds == {"line"} else {}
    if heat:
        d |= {"splitArea": {"show": False}, "axisTick": {"show": False}}
    if x:
        d |= {"nameLocation": "middle", "nameGap": 24}
    elif a.get("position") != "right":
        d |= {"nameLocation": "start"} if a.get("inverse") else {}
        d |= {"nameTextStyle": {"fontSize": 13, "align": "left"}} if not heat else {}
    return {**d, **a}
