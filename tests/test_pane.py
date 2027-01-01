"""show(): values as tables, in the conversation or in the pane; and what one is used to from notebooks."""

import ast
import dataclasses
import hashlib
import io
import itertools
import json
import os
import re
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

import pytest
from rich.console import Console
from test_review_ui import burst, seen, settle, ui  # noqa: F401
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say
from test_visuals import _tg

from lane.live import charts, tables
from lane.ui.curves import draw, frames

SEEN = "[shown to the user]"


@dataclasses.dataclass
class Job:
    name: str
    n: int


class Index(list):
    names = [None]

    def to_frame(self, index=True):
        return Frame(["0"], [(x,) for x in self], self if index else None)


class Column(list):
    """A pandas.Series gives its rows as attributes, too; one of them is called names."""

    def __getattr__(self, name):
        if name == "names":
            return 1
        raise AttributeError(name)

    def to_frame(self):
        return Frame(["0"], [(x,) for x in self])


class RangeIndex(Index):
    name, names = "step", ["step"]


class MultiIndex(Index):
    names = ["model", "task"]


class Frame:
    """As much of a pandas.DataFrame as is used."""

    ndim = 2

    def __init__(self, columns, rows, index=None):
        self.columns, self.rows_, self.index = columns, rows, index or type("RangeIndex", (), {})()

    def __len__(self):
        return len(self.rows_)

    def head(self, n):
        return Frame(self.columns, self.rows_[:n], self.index)

    def __getitem__(self, names):
        at = [self.columns.index(c) for c in names]
        return Frame(names, [tuple(r[i] for i in at) for r in self.rows_], self.index)

    def itertuples(self, index, name):
        return iter([(i, *r) for i, r in zip(self.index, self.rows_, strict=False)] if index else self.rows_)


@pytest.mark.parametrize(
    ("value", "columns", "rows"),
    [
        (
            [{"job": "a", "n": 1}, {"job": "b", "ok": True}],
            ["job", "n", "ok"],
            [["a", 1, None], ["b", None, "True"]],
        ),
        ([("a", 1), ("b", 2.5)], ["1", "2"], [["a", 1], ["b", 2.5]]),
        ([Job("a", 1)], ["name", "n"], [["a", 1]]),
        ({"a": 1, "b": [2]}, ["", "value"], [["a", 1], ["b", "[2]"]]),
        (Frame(["x", ("y", "z")], [(1, float("nan"))]), ["x", "y z"], [[1, None]]),
        (Frame(["x"], [(1,), (2,)], Index(["p", "q"])), ["", "x"], [["p", 1], ["q", 2]]),
        (Frame(["loss"], [(3,), (2,)], RangeIndex([100, 200])), ["step", "loss"], [[100, 3], [200, 2]]),
        (
            Frame(["acc"], [(1,), (2,)], MultiIndex([("q", "a"), ("q", "b")])),
            ["model", "task", "acc"],
            [["q", "a", 1], ["q", "b", 2]],
        ),
        (Index(["a", "b"]), ["0"], [["a"], ["b"]]),
        (Column(["a", "b"]), ["0"], [["a"], ["b"]]),
    ],
)
def test_what_is_a_table(value, columns, rows):
    assert tables.table(value) == {"columns": columns, "rows": rows, "total": len(rows)}


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        "ab",
        3,
        [1, 2],
        [(1, 2), (1,)],
        None,
        Frame,
        Job,
        dict,
        [[]],
        (1, 2),
        object(),
        [ElementTree.Element("a", b="c")],
    ],
)
def test_what_is_none(value):
    assert tables.table(value) is None


def test_long_ones_and_csv(tmp_path):
    t = tables.table([{"n": i} for i in range(50_000)])
    assert (
        len(t["rows"]) == tables.MOST and t["total"] == 50_000 and "… 49,950 more rows" in tables.markdown(t)
    )
    (tmp_path / "a.csv").write_text("name,n,zip\na,1.5,007\n\n'b|c',-2\n")
    t, _ = tables.read(tmp_path / "a.csv")
    assert t["rows"] == [["a", 1.5, "007"], ["'b|c'", -2, ""]] and "'b\\|c'" in tables.markdown(t)
    json.dumps(tables.table([{"x": float("inf"), "y": 10**400}]), allow_nan=False)


def test_very_many_columns(tmp_path):
    run = {
        f"q{q}": {f"d{q * 100 + i}": q for i in range(100)} for q in range(50)
    }  # {query: {document: score}}
    t = tables.table(run)
    assert len(t["columns"]) == tables.WIDE + 1 and t["columns"][-1] == "… 4,801 more columns"
    assert (
        t["rows"][1][:2] == ["q1", None]
        and {len(r) for r in t["rows"]} == {tables.WIDE + 1}
        and t["total"] == 50
    )
    assert lines_of(curves(run, "d4999"))[0]["points"] == [(50, 49)]
    (tmp_path / "a.csv").write_text("\n".join(",".join(f"{x}{i}" for i in range(1000)) for x in ("c", 1)))
    t, _ = tables.read(tmp_path / "a.csv")
    assert t["columns"][-2:] == ["c199", "… 800 more columns"] and t["rows"][0][-2:] == [1199, None]


class NAType:
    def __bool__(self):
        raise TypeError("boolean value of NA is ambiguous")

    __eq__ = __ne__ = lambda self, other: self


class Array(list):
    def __eq__(self, other):
        raise ValueError("ambiguous")

    __ne__ = __eq__


def test_cells_that_do_not_compare():
    assert tables.table([{"n": 1, "a": Array([1, 2])}, {"n": NAType(), "a": 2}, {"n": float("nan")}])[
        "rows"
    ] == [[1, "[1, 2]"], [None, 2], ["nan", None]]


@pytest.mark.parametrize(
    ("text", "rows"),
    [
        (
            "python,commit,v\n3.9,1234e5,1.0\n3.10,7,0.25\n",
            [["3.9", "1234e5", 1.0], ["3.10", "7", 0.25]],
        ),  # versions and hashes stay as they are
        ("\ufeffa,b\n0.50,1e-05\n0.25,2.5E3\n", [[0.5, 1e-05], [0.25, 2500.0]]),
        (
            "a,b\n1,x\n,2\nnan,3\n",
            [[1, "x"], [None, "2"], ["nan", "3"]],
        ),  # a run that has diverged is not one without a value
        ("a, b\n1, 2.5\n2, 10.5\n", [[1, 2.5], [2, 10.5]]),
        ("a,b\n1, x\n", [[1, " x"]]),
        ("p\n0.25\n1.5e-10\n0.031\n", [[0.25], [1.5e-10], [0.031]]),
    ],
)
def test_numbers_of_a_csv_file(tmp_path, text, rows):
    (tmp_path / "a.csv").write_text(text)
    t, _ = tables.read(tmp_path / "a.csv")
    assert t["rows"] == rows and not t["columns"][0].startswith("\ufeff")


def test_lines_that_are_still_being_written(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_text('{"n": 1}\n{"n": 2}\n{"n"')
    assert tables.read(f)[0]["rows"] == [[1], [2]]
    f.write_text('{"n": 1}\n{"n"\n{"n": 3}\n')  # a run was killed while it wrote, and resumed
    assert tables.read(f) == ({"columns": ["n"], "rows": [[1], [3]], "total": 2, "damaged": 1}, "")
    f.write_text("no JSON\n" * 100)
    with pytest.raises(ValueError, match="these are no JSON lines, such as line 20: no JSON"):
        tables.read(f)


def log(n):
    """As a trainer writes it: a loss in each line, now and then one with eval_loss instead."""
    return [
        {"step": i, "eval_loss": 2 / (i + 1)}
        if i % 500 == 499
        else {"step": i, "loss": 50.0 if i == 777 else 1 / (i + 1)}
        for i in range(n)
    ]


def test_long_cells_say_that_they_are_cut(tmp_path):
    (tmp_path / "a.csv").write_text(f"a\n{'x' * 3000}\n")
    assert tables.read(tmp_path / "a.csv")[0] == tables.table([{"a": "x" * 3000}])
    assert tables.table([{"a": "x" * 3000}])["rows"][0][0].endswith("x … 1,000 more characters")


def curves(source, y, root=".", **kw):
    """The block of show(source, y=…)."""
    return {
        "kind": "chart",
        **charts.block(
            charts.filled(charts.xy("line", source, y, **kw), root),
            Path(tempfile.gettempdir(), f"lane-pane-{os.getpid()}/all.json"),
        ),
    }


def lines_of(b):
    return [
        {**x, "points": [*map(tuple, x["points"])]}
        for f in frames(b)
        or [{"lines": [{"name": s["name"], "points": [], "nan": s["nan"]} for s in b["option"]["series"]]}]
        for x in f["lines"]
    ]


def test_curves(tmp_path):
    c = curves(log(100_000), ["loss", "eval_loss"], tmp_path)
    loss, other = lines_of(c)
    assert (
        frames(c)[0]["x"] == "step"
        and [loss["name"], other["name"]] == ["loss", "eval_loss"]
        and len(loss["points"]) <= 200
    )
    assert (
        [777, 50.0] in map(list, loss["points"])
        and loss["points"][-1][0] == 99_998
        and len(other["points"]) == 200
    )  # no peak is lost, nor the end
    assert "highest 50 at 777" in c["md"] and "at 99998 (last)" in c["md"]
    c = curves([{"run": r, "n": n, "v": n * r} for n in range(3) for r in (2, 1)], "v", x="n", by="run")
    assert [(o["name"], o["points"]) for o in lines_of(c)] == [
        ("2", [(0, 0), (1, 2), (2, 4)]),
        ("1", [(0, 0), (1, 1), (2, 2)]),
    ]
    c = curves([{"day": "b", "v": 1}, {"day": "a", "v": 2}], "v", x="day")
    assert frames(c)[0]["ends"] == ["a", "b"] and lines_of(c)[0]["points"] == [(0, 2), (1, 1)]
    assert lines_of(curves([{"v": 3}, {"v": 4}], "v"))[0]["points"] == [(1, 3), (2, 4)]
    assert "… 3 more" in curves([{"run": r, "v": 1} for r in range(15)], "v", by="run")["md"]
    for rows, y, text in (([{"a": 1}], "b", "no column 'b', but a"), ([{"a": "x"}], "a", "no numbers in a")):
        with pytest.raises(ValueError, match=text):
            curves(rows, y)
    (tmp_path / "a.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log(2000)) + '{"st')
    (tmp_path / "a.csv").write_text("step,loss\n1,2.5\n2,nan\n3,1.5\n")
    (tmp_path / "a.json").write_text(json.dumps({"best": 1, "log_history": log(10)}))
    assert lines_of(curves("a.jsonl", "loss", tmp_path))[0]["points"][-1] == (1998, 1 / 1999)
    assert lines_of(curves("a.csv", "loss", tmp_path))[0]["points"] == [(1, 2.5), (3, 1.5)]
    assert curves("a.json", "loss", tmp_path)["what"] == "#log_history"


def one(rows, y="loss", **kw):
    c = curves(rows, y, **kw)
    return lines_of(c)[0], c["md"]


def test_curves_of_runs_that_do_not_go_smoothly(tmp_path):
    line, _ = one(
        [
            *({"step": i, "loss": 1} for i in range(0, 1001, 100)),
            *({"step": i, "loss": 4} for i in (600, 700, 800)),
        ]
    )
    assert line["points"][-4:] == [(500, 1), (600, 4), (700, 4), (800, 4)]  # it was resumed from step 600
    line, _ = one([{"step": n, "loss": i} for i, n in enumerate([100, 200, 300, 200, 300, 400, 300, 400])])
    assert line["points"] == [(100, 0), (200, 3), (300, 6), (400, 7)]  # twice, with few points
    nan = float("nan")
    line, md = one([{"step": i, "loss": 0.5 if i < 4 else nan} for i in range(50)])
    assert line["nan"] == 4 and "0.5 at 3 (last); nan/inf from 4 on" in md
    line, md = one([{"loss": x} for x in (1, nan, 2)])
    assert "nan" not in line and "gaps at 1 nan/inf" in md  # only for a moment
    c = curves(
        [
            {"run": r, "step": i, "loss": nan if r == "lr10" else i}
            for i in range(3)
            for r in ("lr10", "base")
        ],
        "loss",
        by="run",
    )
    assert [(o["name"], len(o["points"]), o.get("nan")) for o in lines_of(c)] == [
        ("base", 3, None),
        ("lr10", 0, 0),
    ] and "- lr10: no number" in c["md"]
    with pytest.raises(ValueError, match="there are no numbers in loss"):
        curves([{"loss": nan}], "loss")
    (tmp_path / "a.csv").write_text("epoch,loss\n1,3\n2,2\n,9\n10,1\ninf,7\n11,inf\n")
    line = lines_of(curves("a.csv", "loss", tmp_path, x="epoch"))[0]
    assert line["points"] == [(1, 3), (2, 2), (10, 1)] and line["nan"] == 11
    line, md = one([{"at": f"checkpoint-{n}", "loss": n} for n in (500, 1000, 1500, 2000)], x="at")
    assert [v for _, v in line["points"]] == [
        500,
        1000,
        1500,
        2000,
    ] and "highest 2000 at checkpoint-2000" in md
    assert (
        frames(curves([{"config": {"lr": 1}}, {"step": 100, "loss": 1}, {"step": 200, "loss": 2}], "loss"))[
            0
        ]["x"]
        == "step"
    )
    c = curves(Frame(["step", "loss", "text"], [(1, 2.5, "a"), (2, nan, "b")]), "loss")
    assert lines_of(c)[0] == {"name": "loss", "points": [(1, 2.5)], "nan": 2}
    rows = [{"loss": i, **{f"m{k}": k for k in range(20)}} for i in range(50_000)]
    began = time.process_time()
    curves(rows, "loss")
    assert time.process_time() - began < 2


@pytest.mark.parametrize("order", [lambda r: -r["step"], lambda r: r["loss"]])
def test_curves_of_rows_in_another_order(order):
    line, _ = one(sorted([{"step": i, "loss": i * 37 % 100} for i in range(100)], key=order))
    assert line["points"] == [(i, i * 37 % 100) for i in range(100)]


def test_curves_of_what_comes_later(tmp_path):
    line, md = one(log(50), ["loss", "eval_loss"])
    assert line["name"] == "loss" and md.endswith("no column so far: eval_loss")
    (tmp_path / "a.jsonl").write_text("")
    with pytest.raises(tables.Half, match="it is empty"):
        curves("a.jsonl", "loss", tmp_path)


def drawn_as_text(b, width=60):
    console = Console(width=width, record=True, file=io.StringIO())
    for f in frames(b) or []:
        console.print(draw(f, width))
    return console.export_text()


def dots(text):
    return sum(bin(ord(c) - 0x2800).count("1") for c in text if "\u2800" < c <= "\u28ff")


def test_what_is_no_number_is_said_from_rows_and_files_alike(tmp_path):
    nan = float("nan")
    for bad, said in ((range(50, 100), "nan/inf from 50 on"), (range(20, 80), "gaps at 60 nan/inf")):
        rows = [{"step": i, "loss": nan if i in bad else 1 / (i + 1)} for i in range(100)]
        (tmp_path / "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        from_rows, from_file = curves(rows, "loss", tmp_path), curves("a.jsonl", "loss", tmp_path)
        assert said in from_rows["md"] and said in from_file["md"]
        assert from_rows["md"].splitlines()[1] == from_file["md"].splitlines()[1]
    # the line has a gap there, also in characters
    assert dots(drawn_as_text(from_rows)) < 0.8 * dots(
        drawn_as_text(curves([r for r in rows if r["loss"] == r["loss"]], "loss", tmp_path))
    )


def test_a_step_that_repeats_loses_nothing_and_one_that_goes_back_is_said(tmp_path):
    sets = [{"step": n, "set": e, "acc": n + len(e)} for n in (100, 200, 300) for e in ("gsm", "mmlu")]
    c = curves(sets, "acc", tmp_path)
    assert len(lines_of(c)[0]["points"]) == 6 and "earlier" not in c["md"]
    two_runs = [{"step": i, "loss": i + 100 * r} for r in (0, 1) for i in range(0, 100, 10)]
    c = curves(two_runs, "loss", tmp_path)
    assert "without 10 earlier points, as the steps went back to 0" in c["md"]


@pytest.mark.parametrize("log", [False, True])
@pytest.mark.parametrize("order", [lambda x: x, lambda x: -x, lambda x: x * 7919 % 40_009])
def test_a_long_curve_is_true_in_each_part_of_its_axis(order, log):
    """However long: nothing is invented, each part keeps its lowest and highest, and what it takes does not grow."""
    xs = [*range(1, 40_001)]
    ys = {x: 1 / x + x * 31 % 101 / 1000 + 9 * (x % 9973 == 0) for x in xs}
    o = charts.xy("line", [{"at": x, "loss": ys[x]} for x in sorted(xs, key=order)], "loss", x="at")
    points = charts.filled(o | {"xAxis": {"type": "log" if log else "value"}}, most=2000)["series"][0]["data"]
    assert len(points) <= 2000 and all(y == ys[x] for x, y in points)
    assert points == sorted(points) and points[0][0] == 1 and points[-1][0] == 40_000
    edges = [1, 10, 100, 1000, 10_000, 40_000] if log else range(0, 40_001, 1000)
    for a, b in itertools.pairwise(edges):
        near = [y for x, y in points if a * 0.99 - 50 * (not log) <= x <= b * 1.01 + 50 * (not log)]
        there = [ys[x] for x in range(max(a, 1), b + 1)]
        assert near and min(near) <= min(there) and max(near) >= max(there), (a, b)


def test_a_long_curve_keeps_what_is_said_of_it():
    """As if no point had been left out: where it went back, its gaps, and from where on it is nan."""
    nan = float("nan")
    rows = [{"step": i, "loss": nan if i % 1000 == 7 else 1} for i in range(30_000)]
    rows += [{"step": i, "loss": 2 if i < 50_000 else nan} for i in range(20_011, 60_000)]
    for most in (1000, 10**6):
        s = charts.filled(charts.xy("line", rows, "loss"), most=most)["series"][0]
        assert (s["earlier"], s["back"], s["gaps"], s["nan"]) == (9989, 20_011, 21, 50_000)
        assert {y for x, y in s["data"] if x < 20_011} == {1, None}
        assert {y for x, y in s["data"] if x >= 20_011} == {2}


def test_what_has_no_place_on_a_log_axis_is_said():
    rows = [{"step": i, "loss": 1 - i / 50, "kl": i % 10} for i in range(100)]
    o = charts.xy("line", rows, ["loss", "kl"])
    o["yAxis"]["type"] = "log"
    md = charts.said(charts.filled(o))
    assert "0 or below (log axis) from 50 on" in md and "gaps at 10 values at 0 or below" in md
    own = {"yAxis": {"type": "log"}, "series": [{"type": "bar", "data": [3, 0, -1]}]}
    assert "2 values at 0 or below (log axis) left out" in charts.said(charts.filled(own))
    with pytest.raises(ValueError, match="no numbers above 0"):
        charts.filled(charts.xy("line", [{"loss": -1}], "loss") | {"yAxis": {"type": "log"}})


def test_points_with_the_same_x_are_all_told_and_copied(tmp_path):
    for kind in ("scatter", "bar"):
        o = charts.filled(charts.xy(kind, [{"m": "m", "acc": a} for a in (0.9, 0.5, 0.1)], "acc", x="m"))
        t = charts.table(o)
        assert t and [r[1] for r in t["rows"]] == [0.9, 0.5, 0.1]
    assert "bars lie over others" in charts.said(o)


def test_values_left_out_of_a_histogram_and_damaged_lines_are_said(tmp_path):
    rows = [{"v": float("nan") if i < 9 else i} for i in range(100)]
    assert "9 nan/inf left out" in charts.said(charts.filled(charts.xy("histogram", rows, x="v")))
    (tmp_path / "a.jsonl").write_text('{"step":1,"loss":1}\n{"step":2,"lo\n{"step":3,"loss":3}\n')
    assert "without 1 damaged line" in curves("a.jsonl", "loss", tmp_path)["md"]


def test_dots_and_a_log_axis_in_characters(tmp_path):
    rows = [{"x": x, "y": (x * 7) % 10} for x in (0, 9, 1, 8, 2, 7)]
    o = charts.filled(charts.xy("scatter", rows, "y", x="x"))
    assert dots(drawn_as_text({"option": o})) == 6
    o = charts.filled(charts.xy("line", [{"step": i, "loss": 10**-i} for i in range(5)], "loss"))
    o["yAxis"]["type"] = "log"
    text = drawn_as_text({"option": o})
    assert "log y" in text and "0.01 " in text  # in the middle of 1 and 0.0001
    o["series"][0]["data"].append([5, 0])
    assert "1 points at 0 or below are not on it" in drawn_as_text({"option": o})


def test_a_long_option_and_one_that_cannot_be_read(lane, tmp_path):
    (tmp_path / "a.jsonl").write_text('{"step": 1, "loss": 1}\n{"step": 2, "loss": 2}\n')
    s = lane()
    out = s.py(
        "from lane.live import charts\n"
        "base = [{'step': i, 'loss': 1.0} for i in range(20000)]\n"
        "show(charts.xy('line', {'run': 'a.jsonl', 'base': base}, 'loss'), 'cmp')",
        30,
    )
    assert "[shown to the user, in the pane]" in out and "- run: " in out
    out = s.py("show(charts.xy('line', 'a.jsonl', 'nothing'), 'bad')", 30)
    assert "could not be shown" in out and "no column 'nothing'" in out and "shown to the user" not in out


def test_a_file_that_is_read_only_now_and_then_has_its_time(lane, tmp_path):
    (tmp_path / "a.jsonl").write_text('{"step": 1, "loss": 1}\n')
    s = lane()
    s.py("from lane.live import display; display.SLOW = 0; show('a.jsonl', 'l', y='loss')", 30)
    s.wait_for(lambda: any(b.get("asof") for b in s.blocks.values()))
    assert re.fullmatch(
        r"data of \d\d:\d\d", tables.damaged(next(b for b in s.blocks.values() if "asof" in b))
    )


def test_one_curve_of_by_is_drawn_differently(lane, tmp_path):
    """As the docstring of the skill `visuals` shows it, with rows that come later."""
    lib = Path(charts.__file__).parents[1] / "skills/visuals/lib/visuals.py"
    example = ast.get_docstring(ast.parse(lib.read_text())).split("\n\n", 1)[1]
    log = tmp_path / "runs.jsonl"
    row = lambda run, i: json.dumps({"run": run, "step": i, "loss": 1 / i}) + "\n"
    log.write_text("".join(row("dense", i) for i in range(1, 50)))
    s = lane()
    line = "from lane.live.charts import xy\nline = lambda d, *, y, x, by: xy('line', d, y, x, by)\n"
    out = s.py(line + example, 30)
    assert "no curve named sparse" in out
    chart = lambda: next(b for b in s.blocks.values() if b.get("pane") == "loss")
    with log.open("a") as f:
        f.write("".join(row("sparse", i) for i in range(1, 50)))
    s.wait_for(lambda: len(chart()["option"]["series"]) == 2, 30)
    dense, sparse = chart()["option"]["series"]
    assert chart()["option"]["yAxis"]["type"] == "log" and "unmatched" not in chart()
    assert sparse["lineStyle"] == {"type": "dashed"} and "lineStyle" not in dense
    text = drawn_as_text(chart())
    assert "╌ sparse" in text and "━ dense" in text and "log y" in text


def shown(s):
    return [b for b in s.blocks.values() if b["kind"] in ("table", "say", "file", "")]


def test_show(lane, tmp_path):
    s = lane()
    (tmp_path / "r.csv").write_text("a,b\n1,2\n")
    assert s.py("show([{'job': 'train', 'n': 1}]); show('r.csv'); show('**hi**')").splitlines() == [
        SEEN,
        "job,n",
        "train,1",
        SEEN,
        "a,b",
        "1,2",
        SEEN,
        "**hi**",
    ]
    s.wait_for(lambda: len(shown(s)) == 3)
    (tmp_path / "l.jsonl").write_text('{"a": 1}\nbroken\n{"a": 3}\n')
    assert s.py("show('l.jsonl', 'l')").splitlines()[1:5] == ["a", "1", "3", "[without 1 damaged line]"]
    csv = next(b for b in shown(s) if b.get("title") == "r.csv")
    assert sorted(b["kind"] for b in shown(s)) == ["say", "table", "table", "table"] and csv["rows"] == [
        [1, 2]
    ]
    assert (
        s.py("show([{'n': 1}], 'x')")
        == s.py("for i in 1, 2, 3: show([{'n': 1}], 'x')")
        == "[shown to the user, in the pane]\nn\n1"
    )  # once per cell


def test_parquet(lane, tmp_path):
    """With a made-up polars, as none is installed here."""
    (tmp_path / "x").mkdir()
    (tmp_path / "x/polars.py").write_text("def read_parquet(path): return [{'n': len(path.read_bytes())}]\n")
    (tmp_path / "a.parquet").write_bytes(b"\xff\xfe\x00")
    s = lane()
    s.py(f"import os; os.environ['PYTHONPATH'] = {str(tmp_path / 'x')!r}; show('a.parquet')")
    s.wait_for(lambda: shown(s) and shown(s)[0].get("rows") == [[3]])


def test_a_half_file_does_not_take_the_curves_away(lane, tmp_path):
    f = tmp_path / "state.json"
    f.write_text(json.dumps({"log_history": log(10)}))
    s = lane()
    s.py("show('state.json', 'c', y='loss')")
    s.wait_for(lambda: shown(s) or any(b["kind"] == "chart" for b in s.blocks.values()))
    f.write_text(json.dumps({"log_history": log(10)})[:50])
    time.sleep(1.5)
    assert [b["kind"] for b in s.blocks.values() if b.get("pane")] == ["chart"]


def test_a_half_parquet_file_does_not_take_the_table_away(lane, tmp_path):
    (tmp_path / "polars.py").write_text(
        "def read_parquet(path):\n    n = len(path.read_bytes())\n    if n < 3: raise Exception('failed to fill whole buffer')\n    return [{'n': n}]\n"
    )
    f = tmp_path / "a.parquet"
    f.write_bytes(b"123")
    s = lane()
    s.py(f"import os; os.environ['PYTHONPATH'] = {str(tmp_path)!r}; show('a.parquet', 'p')")
    f.write_bytes(b"1")
    time.sleep(1.5)
    assert [b.get("rows") for b in s.blocks.values() if b.get("pane")] == [[[3]]]
    assert "a.parquet: failed to fill whole buffer" in s.py("show('a.parquet')")


def test_your_show_brings_the_curves_back_that_it_had_of_this_file(lane, tmp_path):
    (tmp_path / "m.json").write_text(json.dumps(log(10)))
    s = lane()
    s.py("show('m.json', 'm.json', y='loss')")
    s.wait_for(
        lambda: (s.dir / "pane").exists() or s.blocks.get("main-pane-m.json", {}).get("kind") == "chart"
    )
    b = s.blocks.pop("main-pane-m.json")
    (s.dir / "pane").mkdir(exist_ok=True)
    (s.dir / "pane" / (hashlib.sha256(b["id"].encode()).hexdigest()[:16] + ".json")).write_text(
        json.dumps({**b, "closed": True})
    )  # as the supervisor keeps it
    s.wire.send("show", path="m.json", name=None)
    s.wait_for(lambda: s.blocks.get("main-pane-m.json", {}).get("closed") is False)
    assert s.blocks["main-pane-m.json"]["kind"] == "chart"
    s.wire.send("show", path="m.json", name="other")
    s.wait_for(lambda: s.blocks.get("main-pane-other", {}).get("kind") == "table")


def test_a_list_that_is_empty_now(lane, tmp_path):
    f = tmp_path / "failures.json"
    f.write_text('[{"test": "a"}]')
    s = lane()
    s.py("show('failures.json', 'f')")
    f.write_text("[]")
    s.wait_for(lambda: "there is no table in it" in s.blocks["main-pane-f"].get("text", ""))


def test_several_jobs_update_one_table(lane):
    s = lane()
    out = s.py(
        """
import threading
errors = []
def job(k):
    for i in range(20):
        try: show([{'job': k, 'n': i}] * 200, 'jobs')
        except Exception as e: errors.append(repr(e))
ts = [threading.Thread(target=job, args=(k,)) for k in range(4)]
[t.start() for t in ts]; [t.join() for t in ts]
print(errors)""",
        60,
    )
    assert out.splitlines()[-1] == "[]", out


def test_a_pipe_holds_no_other_file_up(lane, tmp_path):
    os.mkfifo(tmp_path / "pipe.csv")
    (tmp_path / "a.csv").write_text("a\n1\n")
    s = lane()
    assert "pipe.csv yet" in s.py("show('pipe.csv', 'p')") and "a\n1" in s.py("show('a.csv')")


def test_of_a_progress_bar_only_how_it_stands(lane, tmp_path):
    (tmp_path / "t.log").write_text(
        "epoch 1\nTraceback\n" + "\r".join(f"{i}/5000 it" for i in range(5001)) + "\nepoch 2\r\n"
    )
    s = lane()
    out = s.py("show('t.log', 'log')")
    assert "epoch 1\nTraceback\n5000/5000 it\nepoch 2" in out and "4999" not in out


def test_a_name_replaces_and_none_removes(lane):
    s = lane()
    s.py("show([{'n': 1}], 'jobs'); show('**one**', 'jobs')")
    s.wait_for(lambda: shown(s) and shown(s)[0]["kind"] == "say")
    assert len(shown(s)) == 1 and shown(s)[0]["pane"] == "jobs"
    s.py("show(None, 'jobs')")
    s.wait_for(lambda: shown(s)[0].get("state") == "gone")


def test_display_as_in_a_notebook(lane):
    s = lane()
    assert s.py("display('text')") == "'text'"
    assert not shown(s)
    assert (
        s.py("from IPython.display import Markdown, display\ndisplay(Markdown('**hi**'))")
        == f"{SEEN}\n**hi**"
    )
    s.wait_for(lambda: [b.get("md") for b in shown(s)] == ["**hi**"])
    assert "]\njob\n1" in s.py("h = display([{'job': 1}], display_id='jobs')")
    assert s.py("h.update([{'job': 2}])") == "[shown to the user, in the pane]\njob\n2"
    s.wait_for(lambda: shown(s)[-1].get("rows") == [[2]])
    assert shown(s)[-1]["pane"] == "jobs" and len(shown(s)) == 2


def test_what_you_run_yourself_is_a_table(lane):
    s = lane()
    s.wire.send("python", text="[{'n': 1}]")
    s.wait_for(lambda: any(b["kind"] == "table" for b in s.blocks.values()))
    s.wire.send("python", text="x = [{'n': 1}]")
    s.wire.send("python", text="'end'")
    s.wait_for(lambda: any("'end'" in b.get("output", "") for b in s.blocks.values()))
    assert sum(b["kind"] == "table" for b in s.blocks.values()) == 1


def test_what_the_agent_looks_at_is_none(lane):
    s = lane([{"python": "[{'n': 1}]"}, "ok"])
    s.turn("go")
    assert not [b for b in s.blocks.values() if b["kind"] == "table"]


@pytest.mark.parametrize(
    ("name", "text", "what", "columns", "rows"),
    [
        (
            "a.json",
            '[{"job": "a", "metrics": {"acc": 0.5, "at": {"k": 1}}}, {"job": "b"}]',
            "",
            ["job", "metrics.acc", "metrics.at.k"],
            [["a", 0.5, 1], ["b", None, None]],
        ),
        ("a.json", '{"run 1": {"n": 1}, "run 2": {"n": 2}}', "", ["", "n"], [["run 1", 1], ["run 2", 2]]),
        ("a.json", '{"when": "today", "results": [{"n": 1}]}', "#results", ["n"], [[1]]),
        ("a.json", '{"n": 1, "x": [1, 2]}', "", ["", "value"], [["n", 1], ["x", "[1, 2]"]]),
        ("a.jsonl", '{"n": 1}\n\n{"n": 2}\n', "", ["n"], [[1], [2]]),
        ("a.TSV", "n\tm\n1\t2\n", "", ["n", "m"], [[1, 2]]),
    ],
)
def test_files(tmp_path, name, text, what, columns, rows):
    (tmp_path / name).write_text(text)
    assert tables.read(tmp_path / name) == ({"columns": columns, "rows": rows, "total": len(rows)}, what)


@pytest.mark.parametrize("text", ["3", '"x"', "[1, 2]", "[]", "{}"])
def test_files_without_a_table(tmp_path, text):
    (tmp_path / "a.json").write_text(text)
    assert tables.read(tmp_path / "a.json") == (None, "")


@pytest.mark.parametrize(
    ("name", "text", "why"),
    [
        ("a.json", "", "line 1"),
        ("a.json", '[{"n": 1}, {"n', "line 1"),
        ("a.json", '[{"n": 1},\n {"n": 2},]\n', "line 2"),
        ("a.jsonl", "", "no table in it yet"),
        ("a.csv", "", "no table in it yet"),
    ],
)
def test_half_a_file(tmp_path, name, text, why):
    (tmp_path / name).write_text(text)
    with pytest.raises(tables.Half, match=why):
        tables.read(tmp_path / name)


def looked(s):
    """Wait until the thread that follows files has looked at all of them once more; by itself it does so each second."""
    s.py(
        "import time\nd = __import__('lane.live.display').live.display\nfor _ in range(2):\n    for r in d.readers.values(): r['at'] = 0\n    d._turn.set()\n    while d._turn.is_set(): time.sleep(0.01)"
    )


def test_the_pane_follows_the_file(lane, tmp_path):
    f = tmp_path / "r.json"
    f.write_text('[{"n": 1}]')
    s = lane()
    now = lambda: next(b for b in reversed(shown(s)) if b.get("pane"))
    s.py("show('r.json', 'r')")
    s.wait_for(lambda: shown(s) and now().get("rows") == [[1]])
    f.write_text('[{"n": 1}, {"n"')  # half of it
    looked(s)
    assert now()["kind"] == "table" and now()["rows"] == [[1]] and "trouble" not in now()
    s.py("__import__('lane.live.display').live.display.STUCK = 0")  # nobody goes on writing it
    s.wait_for(lambda: now().get("trouble") == "the file cannot be read" and now()["rows"] == [[1]])
    f.write_text('[{"n": 1}, {"n": 2}]')
    s.wait_for(lambda: now().get("rows") == [[1], [2]] and "trouble" not in now())
    f.rename(tmp_path / "away")
    s.wait_for(lambda: now().get("trouble") == "the file is gone" and now()["rows"] == [[1], [2]])
    (tmp_path / "away").rename(f)  # as it was
    s.wait_for(lambda: "trouble" not in now())
    f.write_text('[{"n": 3}]')
    s.wait_for(lambda: now().get("rows") == [[3]])
    s.py("show([{'n': 4}], 'r')")  # no longer the file
    f.write_text('[{"n": 5}]')
    looked(s)
    assert now()["rows"] == [[4]]


def test_a_long_file_holds_nobody_up(lane, tmp_path):
    with open(tmp_path / "big.json", "w") as f:
        json.dump([{"n": i, "text": "some words " * 5} for i in range(200_000)], f)
    s = lane()
    s.py(
        "import threading, time\nworst, last, go = 0, time.time(), True\ndef beat():\n    global worst, last\n    while go:\n        time.sleep(.005)\n        now = time.time(); worst, last = max(worst, now - last), now\nthreading.Thread(target=beat, daemon=True).start()"
    )
    s.py("t = time.time(); show('big.json', 'big'); t = time.time() - t")
    s.wait_for(lambda: shown(s))
    b = shown(s)[0]
    assert (
        len(b["rows"]) == tables.FEW and b["total"] == 200_000 and len(json.dumps(b)) < 10_000
    )  # what goes through the centre
    assert len(json.loads((s.dir / "tables" / b["all"]).read_text())) == tables.MOST
    assert s.py("go = False; worst < 0.3") == "True", s.py("t, worst")
    s.py("show(None, 'big')")
    assert not list((s.dir / "tables").iterdir())


def test_of_lines_only_the_first_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(tables, "LARGEST", 1000)
    for name, text in (("a.csv", "n,m\n" + "1,2\n" * 25_000), ("a.jsonl", '{"n": 1}\n' * 25_000)):
        (tmp_path / name).write_text(text)
        t, _ = tables.read(tmp_path / name)
        assert len(t["rows"]) == tables.MOST and t["total"] == 25_000, name
    (tmp_path / "a.json").write_text("[" + "1," * 1000 + "1]")
    with pytest.raises(ValueError, match="only as JSON lines or CSV"):
        tables.read(tmp_path / "a.json")


def test_line_breaks_in_cells_are_no_rows(tmp_path):
    (tmp_path / "a.csv").write_text("n,text\n" + '1,"a\nb\nc"\n' * 11_000)
    assert tables.read(tmp_path / "a.csv")[0]["total"] == 11_000


def test_written_and_shown_in_one_cell(lane):
    s = lane()
    began = time.time()
    assert (
        "n\n1"
        in s.py("import json\nwith open('r.json', 'w') as f: json.dump([{'n': 1}], f)\nshow('r.json', 'r')")
        and time.time() - began < 5
    )


def test_a_file_that_is_not_there_yet(lane, tmp_path):
    s = lane()
    assert f"there is no {tmp_path / 'r.jsonl'} yet" in s.py("show('r.jsonl', 'r')")  # where it is looked for
    assert "FileNotFoundError" in s.py("show('r.jsonl')") and "see r.jsonl" in s.py("show('see r.jsonl')")
    with open(tmp_path / "r.jsonl", "w") as f:
        f.write('{"n": 1}\n{"n"')
        f.flush()
        s.wait_for(lambda: any(b.get("rows") == [[1]] for b in shown(s)))
    s.py("show('log.jsonl', 'loss', y='loss')")
    (tmp_path / "log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log(1000)))
    s.wait_for(lambda: any(b["kind"] == "chart" and b["pane"] == "loss" for b in s.blocks.values()))


SLOW = "import time\nclass F:\n    columns, index = ['who'], type('RangeIndex', (), {})()\n    def __len__(s): return 60\n    def head(s, n): return s\n    def itertuples(s, **k): return iter([('file',)] * 60)\ndef read_parquet(p):\n    if open(p).read() != '1':\n        open('reading', 'w').close()\n        while not __import__('os').path.exists('go'): time.sleep(0.02)\n    return F()\n"


def test_what_is_shown_last_counts(lane, tmp_path):
    (tmp_path / "polars.py").write_text(SLOW)
    (tmp_path / "a.parquet").write_text("1")
    s = lane()
    env = f"import os; os.environ['PYTHONPATH'] = {str(tmp_path)!r}; "
    assert "file\nfile" in s.py(env + "show('a.parquet', 'r')")
    (tmp_path / "a.parquet").write_text("22")
    s.wait_for((tmp_path / "reading").exists)
    s.py("show([{'value': i} for i in range(70)], 'r')")
    (tmp_path / "go").touch()
    looked(s)
    b = next(b for b in reversed(shown(s)) if b.get("pane"))
    assert (
        b["columns"] == ["value"]
        and json.loads((s.dir / "tables" / b["all"]).read_text())[1] == [1]
        and len(list((s.dir / "tables").iterdir())) == 1
    )


def test_what_is_wrong_with_a_file_is_told(lane, tmp_path):
    (tmp_path / "a.json").write_text("[1, 2]")
    s = lane(["ok"])
    assert "a.json: there is no table in it" in s.py("show('a.json', 'a')")
    s.wait_for(lambda: any("no table in it" in b.get("text", "") for b in s.blocks.values()))


def test_the_agent_has_it_in_its_log_too(lane, tmp_path):
    (tmp_path / "r.jsonl").write_text("".join(f'{{"n": {i}}}\n' for i in range(70)))
    (tmp_path / "a.py").write_text("def f(): pass\n")
    s = lane()
    assert s.py("show('r.jsonl')").splitlines()[1:] == ["n", *map(str, range(50)), "… 20 more rows"]
    assert "def f(): pass" in s.py("show('a.py')") and "hello" in s.py("show(bash('echo hello'))")


def test_the_agent_gets_it_from_wherever_it_is_shown(lane):
    where = [
        "bg(lambda: show([{'n': 41}]), name='j').wait()",
        "loop.timer(.3, lambda: show([{'n': 42}]))",
        "import threading; threading.Timer(.3, lambda: show([{'n': 43}])).start()",
    ]
    beside = "loop.timer(.3, lambda: show([{'n': 44}], 'x'), repeat=True)"  # it updates the pane: told once
    s = lane(
        [
            {"python": "\n".join([*where, beside])},
            {"python": "import time; time.sleep(2); print('the second')"},
            "ok",
        ]
    )
    s.turn("go")
    got = s.requests[-1]["messages"]
    said, tools = (
        "\n".join(str(m["content"]) for m in got),
        [m["content"] for m in got if m["role"] == "tool"],
    )
    assert (
        "the second" in tools[1] and "shown to the user" not in tools[1]
    )  # not in the output of a cell that has nothing to do with it
    assert "41" in s.py("print(me.jobs['j'].out)")
    assert [said.count(f"]\nn\n{n}") for n in (42, 43, 44)] == [1, 1, 1], said


def test_a_log_shows_its_end(lane, tmp_path):
    (tmp_path / "train.log").write_text("".join(f"step {i}\n" for i in range(5000)))
    s = lane()
    s.py("show('train.log', 'log')")
    s.wait_for(lambda: shown(s) and "step 4999" in shown(s)[0]["md"])
    assert "step 4000\n" not in shown(s)[0]["md"] and shown(s)[0]["end"] and shown(s)[0]["last"] == 200
    with open(tmp_path / "train.log", "a") as f:
        f.write("step 5000\n")
    s.wait_for(lambda: "step 5000" in shown(s)[-1]["md"])
    (tmp_path / "vllm.log").write_text(
        "".join(f"\x1b[32mline {i}\x1b[0m {'prompt ' * 300}\n" for i in range(400))
    )
    s.py("show('vllm.log', 'log')")
    s.wait_for(lambda: "line 399 prompt" in shown(s)[-1]["md"])
    assert shown(s)[-1]["md"].endswith("prompt \n```") and "\x1b" not in shown(s)[-1]["md"]
    (tmp_path / "new.log").write_text("")
    s.py("show('new.log', 'new')")
    s.wait_for(lambda: s.blocks.get("main-pane-new", {}).get("md") == "no output")


# -- on the screen -----------------------------------------------------------------------------------------------------------------


def table(rows, **kw):
    return {
        "kind": "table",
        "columns": ["job", "n"],
        "rows": rows,
        "total": len(rows),
        "md": "| job | n |",
        **kw,
    }


JOBS = [["train", 3], ["copy", 20], ["eval", None], ["train-2", 100]]


def first(app):
    return [r[0] for r in app.focused.table.rows]


async def test_the_pane(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="the conversation", state="done")
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "4 rows" in seen(app) and "the conversation" in seen(app))
    assert app.typing and len(app.items()) == 1  # beside, not in the conversation
    await pilot.press("ctrl+down", "right", "shift+down")
    assert first(app) == ["train-2", "copy", "train", "eval"]  # as numbers, empty ones last
    await pilot.press(*"train", "down")
    assert first(app) == ["train-2", "train"] and "2 of 4 rows" in seen(app)
    fake.block(**table([*JOBS, ["train-3", 50]], id="p1", pane="jobs"))
    await until(lambda: "3 of 5 rows" in seen(app))
    assert first(app) == ["train-2", "train-3", "train"] and app.focused.table.row == [
        "train",
        3,
    ]  # sorted, searched and chosen as before
    await pilot.press("enter")
    await settle(pilot)
    assert "the conversation" not in seen(app) and re.search(
        r"n +3 *$", seen(app), re.MULTILINE
    )  # large, with all of the row
    await pilot.press("up", "up")
    fake.block(**table([["train-4", 200], ["train-3", 50], *JOBS], id="p1", pane="jobs"))
    await until(lambda: "4 of 6 rows" in seen(app))
    assert (
        app.focused.table.row == ["train-2", 100] and first(app)[0] == "train-4"
    )  # you still read the same one
    fake.block(**table([*JOBS, ["train-3", 50]], id="p1", pane="jobs"))
    await until(lambda: "3 of 5 rows" in seen(app))
    await pilot.press("ctrl+x")
    assert app.clipboard == "job,n\ntrain-2,100\ntrain-3,50\ntrain,3\n"
    await pilot.press("escape", "escape", "escape")
    await settle(pilot)
    assert app.typing and "the conversation" in seen(app) and "5 rows" in seen(app)
    await pilot.press(*"hi", "ctrl+down", "ctrl+down")
    assert app.typing and app.query_one("#prompt").text == "hi"


async def test_tiles_come_go_and_change_their_kind(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    fake.block(kind="say", md="**3** of 9", id="p2", pane="progress")
    await until(lambda: "3 of 9" in seen(app) and "4 rows" in seen(app))
    fake.block(kind="say", md="no jobs", id="p1", pane="jobs")
    await until(lambda: "no jobs" in seen(app) and "4 rows" not in seen(app))
    await pilot.press("ctrl+down", "delete")
    await settle(pilot)
    assert [app.focused] == [*app.pane.tiles.values()]
    gone = ({"p1", "p2"} - set(app.pane.tiles)).pop()
    fake.block(kind="say", md="back again", id=gone, pane="x")  # it has changed
    await until(lambda: "back again" in seen(app))
    for id in ("p1", "p2"):
        fake.block(kind="", id=id, pane="x", state="gone")
    await until(lambda: not app.pane.tiles)
    assert not app.query_one("#right").display and not app.told


async def test_a_closed_tile_goes_at_once_and_show_brings_it_back(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs.csv"))
    await until(lambda: "4 rows" in seen(app))
    await pilot.press("ctrl+down", "delete")
    await until(lambda: "4 rows" not in seen(app))
    assert [m["id"] for m in fake.of("unshow")] == ["p1"]
    fake.block(**{**table(JOBS, id="p1", pane="jobs.csv"), "closed": True})  # nothing in it is new
    fake.block(kind="say", md="**3** of 9", id="p2", pane="progress")
    await until(lambda: "3 of 9" in seen(app))
    assert "4 rows" not in seen(app)
    app.run_command("/show jobs.csv")
    await until(lambda: "4 rows" in seen(app))


async def test_a_table_is_sorted_and_searched_as_you_had_it(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "4 rows" in seen(app))
    await pilot.press("ctrl+down", "right", "shift+down", *"train")
    await until(lambda: (fake.of("stand") or [{"stand": {}}])[-1]["stand"].get("search") == "train")
    stand = fake.of("stand")[-1]["stand"]
    fake.block(**table(JOBS, id="p2", pane="again"), stand=stand)  # as the next lane gets it
    await until(lambda: "p2" in app.pane.tiles)
    assert [r[0] for r in app.pane.tiles["p2"].table.rows] == ["train-2", "train"]


async def test_how_you_have_a_tile_is_kept_when_it_comes_again(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "show([{'n': 1}], 'a')"}, {"python": "show([{'n': 2}], 'a')"}, "ok"]}
    )
    s = sup.new()
    sup.steer(s, "go")
    tile = lambda: s.blocks.get("main-pane-a") or {}
    await until(lambda: tile().get("rows") == [[2]] and s.status == "idle", 15)
    sup.keep_stand(s, "main-pane-a", {"search": "x"})
    sup.reach(s, "python", text="show([{'n': 3}], 'a')", quiet=False, later=False, by="")
    await until(lambda: tile().get("rows") == [[3]], 15)
    await until(
        lambda: (
            "[[3]]" in (f := next((s.dir / "pane").iterdir()).read_text()).replace(" ", "") and '"stand"' in f
        ),
        15,
    )


async def test_what_is_closed_stays_closed_until_something_is_new(start):  # noqa: F811
    """Also in the next lane; and what a job has printed does not come back there at all, as the job has ended."""
    steps = [
        {
            "python": "show([{'n': 1}], 'shut'); open('r.jsonl', 'w').write('{\"n\": 1}\\n'); show('r.jsonl', 'file'); show([{'n': 1}], 'open'); j = bg(bash, 'echo hi; sleep 60')"
        },
        "ok",
    ]
    more = [
        {"python": "show([{'n': 2}], 'open')"},
        "ok",
        {"python": "show([{'n': 1}], 'shut'); show('r.jsonl', 'file', y='n')"},
        "ok",
    ]
    sup = await start({"main": steps})
    s = sup.new()
    sup.steer(s, "go")
    await until(lambda: s.status == "idle" and s.jobs, 15)
    sup.reach(s, "show", path=s.jobs[0]["path"], name="job")
    panes = lambda s: {b["pane"] for b in s.blocks.values() if "pane" in b and not b.get("closed")}
    await until(lambda: panes(s) == {"shut", "open", "job", "file"}, 15)
    sup.close_pane(s, "main-pane-shut"), sup.close_pane(s, "main-pane-file")
    (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 2}\n')
    await until(lambda: s.blocks["main-pane-file"]["rows"] == [[1], [2]], 15)
    assert panes(s) == {"open", "job"}  # that its file grows is no reason to open it
    await sup.close()
    sup = await start({"main": more})
    s = sup.sessions[sup.reopen()]
    assert panes(s) == {"open"}
    sup.steer(s, "again")
    await until(lambda: s.blocks["main-pane-open"]["rows"] == [[2]] and s.status == "idle", 15)
    assert panes(s) == {"open"}
    sup.steer(s, "and now")
    await until(lambda: panes(s) == {"open", "shut", "file"}, 15)  # the agent shows it


async def test_what_you_have_closed_follows_its_file_again(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "open('r.jsonl', 'w').write('{\"n\": 1}\\n'); show('r.jsonl', 'loss', y='n')"},
                "ok",
            ]
        }
    )
    s = sup.new()
    sup.steer(s, "go")
    await until(lambda: s.blocks.get("main-pane-loss", {}).get("kind") == "chart" and s.status == "idle", 15)
    sup.close_pane(s, "main-pane-loss")
    await sup.close()
    sup = await start({})
    s = sup.sessions[sup.reopen()]
    # the question whether to fetch tgk was answered before, else it covers the pane
    (sup.root.parent / "home/tgk").mkdir(parents=True)
    (sup.root.parent / f"home/tgk/asked-{_tg.VERSION}").touch()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/show loss")
        await until(lambda: app.pane.tiles)
        (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 7}\n')
        await until(lambda: "n 7" in seen(app), 15)
        assert not [b for b in s.blocks.values() if b.get("level") == "error"]


async def test_the_tiles_keep_their_order(start):  # noqa: F811
    names = ["t1", "t2", "t3", "t4", "c5", "a6"]
    sup = await start({"main": [{"python": f"for x in {names}: show('hi', x)\nshow('again', 't2')"}, "ok"]})
    s = sup.new()
    sup.steer(s, "go")
    order = lambda s: [b["pane"] for b in s.blocks.values() if "pane" in b]
    await until(lambda: len(order(s)) == 6 and s.status == "idle", 15)
    a, _ = await sup.fork("main")
    assert order(s) == order(a) == names
    await sup.close()
    sup = await start({})
    assert order(sup.sessions[sup.reopen()]) == names


def test_a_long_table_says_whether_its_rows_are_new(tmp_path):
    t = {"columns": ["n"], "total": 60, "rows": [[i] for i in range(60)]}
    one, same = tables.save(t, tmp_path / "x.json"), tables.save(t, tmp_path / "x.json")
    other = tables.save({**t, "rows": [*t["rows"][:-1], [0]]}, tmp_path / "x.json")
    assert one == same and one["rows"] == other["rows"] and one != other


async def test_a_table_of_the_conversation(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table([[f"job {i}", i] for i in range(500)], title="jobs.csv"))
    await until(lambda: "488 more rows" in seen(app))
    line = next(x for x in seen(app).splitlines() if "job 11" in x)
    assert re.search(r"job 11 +11\s*$", line) and "job 12 " not in seen(app)
    await pilot.press("tab", "enter", "end")
    await settle(pilot)
    assert "job 499" in seen(app)
    await pilot.press("escape")
    await settle(pilot)
    assert (
        app.here().data["kind"] == "table" and not app.pane.tiles and "488 more rows" in seen(app)
    )  # back where you opened it


async def test_all_rows_come_in_a_file(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    d = fake.root / ".lane/s/main/tables"
    d.mkdir(parents=True)
    rows = [[f"job {i}", i] for i in range(9000)]
    (d / "x.json").write_text(json.dumps(rows))
    b = {**table(rows[:30], id="p1", pane="jobs"), "total": 9000, "all": "../tables/x.json", "stamp": 1}
    fake.block(**b)
    await until(
        lambda: "9,000 rows" in seen(app) and app.pane.tiles and len(app.pane.tiles["p1"].table.all) == 9000
    )
    await pilot.press("ctrl+down", *"job 8999")
    await settle(pilot)
    assert first(app) == ["job 8999"]
    (d / "x.json").write_text(json.dumps(rows[::-1]))
    fake.block(**{**b, "stamp": 2})
    await until(lambda: app.focused.table.all[0] == ["job 8999", 8999])
    assert first(app) == ["job 8999"] and "1 of 9,000 rows" in seen(app)  # never back to the few
    fake.block(**{**b, "all": "gone.json", "stamp": 3})
    await settle(pilot)
    assert first(app) == ["job 8999"] and not app.told


async def test_curves_on_the_screen(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    c = curves([{"step": i, "loss": 100 - i, "acc": i} for i in range(101)], ["loss", "acc"])
    fake.block(id="p1", pane="run 7", follows="log.jsonl", **c)
    await until(lambda: "━ loss 0" in seen(app) and "━ acc 100" in seen(app) and "run 7" in seen(app))
    text = seen(app)
    assert "step" in text and re.search(r"\b50 │", text) and any("\u2801" <= x <= "\u28ff" for x in text)
    await pilot.press("ctrl+down", "enter")
    await settle(pilot)
    assert "━ loss 0" in seen(app) and not app.told
    fake.block(
        kind="curves",
        id="p1",
        pane="run 7",
        lines=[
            {"name": "a", "points": [[0, 2.30001], [1, 2.30002]], "nan": 4},
            {"name": "b", "points": [], "nan": 0},
        ],
        more=8,
        later=["acc"],
        x="n",
        ends=["2026-12-28T10:00:00+01:00"] * 2,
        md="",
    )
    await until(
        lambda: (
            "━ a 2.3, nan from 4  ━ b nan from 0  … 8 more  no column so far: acc" in seen(app)
            and "2.30001 │" in seen(app)
            and "2.30002 │" in seen(app)
        )
    )
    for lines in (
        [{"name": "a", "points": [[3, 5]]}],
        [{"name": f"run \x1b[31m{i}", "points": [[0, i], [1, -i]]} for i in range(12)],
    ):
        fake.block(kind="curves", id="p1", pane="run 7", lines=lines, x="n", ends=None, md="")
        await settle(pilot)
        assert "━" in seen(app) and "\x1b" not in seen(app) and not app.told


@pytest.mark.parametrize(
    "name", ["学習率-実験-{}", "a very long name of a run with lr=0.002 and warmup {} eval_loss"]
)
async def test_the_values_of_curves_with_long_names(ui, name):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(
        kind="curves",
        id="p1",
        pane="sweep",
        lines=[{"name": name.format(i), "points": [[0, 1], [1, i + 0.1234]]} for i in range(12)],
        more=3,
        x="ステップ",
        ends=None,
        md="",
    )
    await until(lambda: "… 3 more" in seen(app))
    ends = [
        re.escape(name.format(i)[-3:]) + rf" {i}\.{'1234'[: 4 - len(str(i)) + (i == 0)]}(?!\d)"
        for i in range(12)
    ]
    assert not [x for x in ends if not re.search(x, seen(app))]


@pytest.mark.parametrize("size", [(79, 23), (90, 45), (160, 45)])
async def test_curves_are_as_high_as_the_room(ui, size):  # noqa: F811
    fake, app, pilot = await ui(size=size)
    fake.block(id="p1", pane="run", **curves(log(50), "loss"))
    await until(lambda: "└0" in seen(app))
    await settle(pilot)
    body = app.pane.tiles["p1"].body
    assert (
        "━ loss" in seen(app)
        and "└0" in seen(app)
        and not body.max_scroll_y
        and not body.parent.parent.max_scroll_y
    )
    await pilot.press("ctrl+down", "enter")
    await settle(pilot)
    assert (
        not body.max_scroll_y
        and body.size.height > size[1] * 0.5
        and "└0" in seen(app).splitlines()[body.region.bottom - 1]
    )


@pytest.mark.parametrize("size", [(80, 24), (60, 16), (40, 12)])
async def test_a_tile_is_not_higher_than_the_pane(ui, size):  # noqa: F811
    """Else the end of a log or of a curve, and with it what is new, would be below the edge."""
    fake, app, pilot = await ui(size=size)
    lines = "\n".join(f"line {i}" for i in range(100))
    fake.block(kind="say", md=f"```\n{lines}\n```", end=True, id="p1", pane="log")
    await until(lambda: "line 99" in seen(app))
    fake.block(id="p2", pane="run", **curves(log(50), "loss"))
    fake.block(**table(JOBS * 9, id="p3", pane="jobs"))
    fake.block(kind="say", md="\n\n".join(f"word {i}" for i in range(30)), id="p4", pane="text")
    await until(lambda: len(app.pane.tiles) == 4)
    await settle(pilot, 5)
    box = app.query_one("#right")
    assert app.log_view.size.height >= box.size.height  # the conversation has at least as much
    assert (
        all(t.outer_size.height <= box.size.height for t in app.pane.tiles.values())
        and box.region.height < size[1] / 2
        and not app.base.max_scroll_y
    )
    if size[1] == 24:
        app.pane.tiles["p2"].focus()
        await until(
            lambda: "└0" in seen(app) and "━ loss" in seen(app)
        )  # all of the curve, its names and the ends of x
    app.pane.tiles["p1"].focus()
    await until(lambda: "line 99" in seen(app))


async def test_orders_to_the_terminal_are_shown_not_sent(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table([["\x1b]0;title\x07\x1b[31mred", 1]], id="p1", pane="jobs"))
    await until(lambda: "red" in seen(app))
    assert not any(c in seen(app) for c in "\x1b\x07")


async def test_wide_tables(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 40))
    wide = {
        "columns": [f"col{i}" for i in range(30)],
        "rows": [[i + 0.1234 + n for i in range(30)] for n in range(20)],
        "total": 20,
        "md": "",
    }
    fake.block(kind="table", id="t1", **wide)
    fake.block(kind="table", id="p1", pane="wide", **wide)
    await until(lambda: "more columns, 8 more rows; enter opens it" in seen(app) and "wide" in seen(app))
    text = seen(app)
    assert "col0" in text and "0.1234" in text and "col25" not in text
    await pilot.press("ctrl+down")
    burst(app, *["right"] * 25)
    await pilot.press("shift+down")
    await settle(pilot)
    assert "col25↓" in seen(app) and "col0 " not in seen(app).split("wide")[-1]
    assert round(app.focused.table.rows[0][25], 4) == 44.1234
    burst(app, *["left"] * 25)
    await settle(pilot)
    assert app.focused.table.first == 0 and not app.told


async def test_cells(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(
        **{
            **table(
                [[f"n{i}", i] for i in range(10_000)] + [["日本語", 7], ["b", 12345.0]], id="p1", pane="jobs"
            )
        }
    )
    fake.block(**table([["x" * 3000, "inf"], ["b", 10.4], ["c", 9.1]], id="t1"))
    await until(lambda: "10,002 rows" in seen(app) and "xxx" in seen(app))
    assert seen(app).count("x" * 20) < 8  # not all of a long text
    await pilot.press("ctrl+down", "end")
    await settle(pilot)
    rows = [x for x in seen(app).splitlines() if "日本語" in x or "12,345" in x or "n9999" in x]
    assert len(rows) == 3 and "9999" in rows[0].split()[-1]
    await pilot.press("escape")
    fake.block(**table([["a", "inf"], ["b", 10.4], ["c", 9.1]], id="p2", pane="two"))
    await until(lambda: "two" in seen(app))
    await pilot.press("ctrl+down", "right", "shift+up")
    assert first(app) == ["c", "b", "a"] and not app.told


async def test_a_large_tile_stays_large(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="the conversation", state="done")
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "4 rows" in seen(app))
    await pilot.press("ctrl+down", "enter")
    for b, text in (
        ({"kind": "notice", "text": "it is broken", "level": "error"}, "it is broken"),
        (table(JOBS), "train-2"),
    ):
        fake.block(**b, id="p1", pane="jobs")
        await until(lambda t=text: t in seen(app))
        assert "the conversation" not in seen(app)
    await pilot.press("escape")
    await settle(pilot)
    assert "the conversation" in seen(app) and "4 rows" in seen(app)


@pytest.mark.parametrize("key", ["enter", "delete"])
async def test_a_large_tile_leaves_you_where_you_were(ui, key):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="\n\n".join(f"line {i}." for i in range(200)), state="done")
    for i in range(4):
        fake.block(**table([[f"job{i}-{k}", k] for k in range(30)], id=f"p{i}", pane=f"tile{i}"))
    await until(lambda: len(app.pane.tiles) == 4 and "line 199." in seen(app))
    await settle(pilot)
    app.log_view.scroll_to(y=100, animate=False)
    await settle(pilot)
    assert "line 60." in seen(app)
    await pilot.press("ctrl+down", "enter")
    await settle(pilot)
    assert "line 60." not in seen(app)
    await pilot.press(key)
    await settle(pilot)
    assert "line 60." in seen(app) and app.log_view.scroll_y == 100
    if key == "enter":
        assert app.focused.b["pane"] == "tile3" and "job3-0" in seen(
            app
        )  # in sight, though others are above it
    else:  # you are in the next one, and after the last one in your message
        assert app.focused.b["pane"] == "tile2" and "job2-0" in seen(app)
        await pilot.press("delete", "delete", "delete")
        assert app.typing and not app.pane.tiles and len(fake.of("unshow")) == 4


async def test_a_large_tile_does_not_cover_what_you_send(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    await pilot.press("ctrl+down", "enter", "tab", *"why?", "enter")
    fake.block(kind="user", text="why?")
    fake.block(kind="text", md="the reason", state="done")
    await until(lambda: "the reason" in seen(app) and "4 rows" in seen(app))


async def test_letters_do_nothing_outside_the_message_box(ui):  # noqa: F811
    """In a tile that is no table, in the conversation, and in the list below the message."""
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(1000))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    await pilot.press("ctrl+down", "question_mark")
    await until(lambda: "In the message box" in seen(app))  # all keys, as the line below says
    await pilot.press("escape")
    assert app.focused is app.pane.tiles["p1"]
    await pilot.press("x", "y")
    assert app.focused is app.pane.tiles["p1"]
    fake.block(kind="user", text="hello", id="u1", state="done")
    await until(lambda: "u1" in app.blocks["main"])
    await pilot.press("escape", "tab", "x", "y")
    assert not app.typing
    await pilot.press("escape", "down", "x", "y")
    assert not app.typing and app.query_one("#prompt").text == ""
    await pilot.press("escape", "x")
    assert app.query_one("#prompt").text == "x"


async def test_a_large_table_gives_way(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="user", text="the question", id="u1", state="done")
    fake.block(**table([[f"job {i}", i] for i in range(50)], title="jobs.csv", id="t1"))
    await until(lambda: "more rows" in seen(app))
    await pilot.press("tab", "enter")
    await settle(pilot)
    assert "the question" not in seen(app)
    await app.visit(app.blocks[app.current]["u1"], top=True)
    await settle(pilot)
    assert "the question" in seen(app) and not app.pane.tiles


async def test_numbers_in_a_typed_table(ui):  # noqa: F811
    fake, app, pilot = await ui()
    fake.block(kind="text", md="| what | cost |\n|---|---|\n| a | $1.50 |\n| b | **12** |\n", state="done")
    await until(lambda: "$1.50" in seen(app))
    rows = [x.rstrip() for x in seen(app).splitlines() if "$1.50" in x or " 12" in x]
    assert len(rows) == 2 and len(rows[0]) == len(rows[1])


async def test_keys_reach_what_a_plugin_puts_into_a_panel(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    (fake.root / ".lane/ui").mkdir(parents=True)
    (fake.root / ".lane/ui/t.py").write_text("""
from textual.widgets import DataTable
from lane.ui.api import app, panel
t = DataTable(cursor_type="row")
t.add_columns("job"), t.add_rows([("a",), ("b",), ("c",)])
@panel("t", "right")
def p(): return t
""")
    await until(lambda: app.screen.query("DataTable"), 9)
    await settle(pilot)
    await pilot.press("ctrl+down", "down", "down")
    assert app.screen.query_one("DataTable").cursor_row == 2 and not app.typing
    await pilot.press("escape")
    assert app.typing and not app.told


async def test_it_is_there_again_after_a_restart(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {
                    "python": "show([{'n': 1}], 'jobs'); show([{'n': 2}], 'jobs'); show('x', 'a'); show(None, 'a')"
                },
                "ok",
            ]
        }
    )
    s = sup.new()
    sup.steer(s, "go")
    pinned = lambda s: [b.get("rows") for b in s.blocks.values() if b.get("pane")]
    await until(lambda: pinned(s) == [[[2]]] and s.status == "idle", 15)
    assert (
        "pane" not in (s.dir / "blocks.jsonl").read_text().replace("'jobs'", "")
        or '"pane"' not in (s.dir / "blocks.jsonl").read_text()
    )
    assert len(list((s.dir / "pane").iterdir())) == 1
    s.blocks.clear()
    s.blocks |= {
        k: v
        for f in (s.dir / "pane").glob("*.json")
        for k, v in sup._read(s.name, f"pane/{f.name}", "id").items()
    }
    assert pinned(s) == [[[2]]]


async def test_a_fork_has_the_tables_and_the_pane_too(start):  # noqa: F811
    show = "show([{'n': i} for i in range(500)]); show([{'n': -i} for i in range(500)], 'p'); open('r.jsonl', 'w').write('{\"n\": 1}\\n'); show('r.jsonl', 'file')"
    sup = await start({"main": [{"python": show}, "ok"]})
    s = sup.new()
    sup.steer(s, "go")
    await until(
        lambda: s.status == "idle" and any(b.get("follows") and b.get("rows") for b in s.blocks.values()), 15
    )
    a, _ = await sup.fork("main")
    got = {b.get("pane"): b for b in a.blocks.values() if b["kind"] == "table"}
    assert {k: b["id"] for k, b in got.items() if k} == {"p": "main-2-pane-p", "file": "main-2-pane-file"}
    assert [json.loads((a.dir / "tables" / got[k]["all"]).read_text())[499] for k in (None, "p")] == [
        [499],
        [-499],
    ]
    (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 2}\n')  # both go on following it
    await until(lambda: all(x.blocks[f"{x.name}-pane-file"]["rows"] == [[1], [2]] for x in (s, a)), 15)


def test_it_follows_again_after_a_restart(lane, tmp_path):
    f = tmp_path / "r.json"
    f.write_text('[{"n": 1}]')
    s = lane()
    d = s.dir / "pane"
    d.mkdir(exist_ok=True)
    (d / "a.json").write_text(json.dumps({"id": "main-pane-r", "pane": "r", "follows": "r.json"}))
    s.py("from lane.live import display; display.resume()")
    s.wait_for(lambda: shown(s) and shown(s)[-1].get("rows") == [[1]] and shown(s)[-1]["follows"] == "r.json")
    (d / "b.json").write_text(
        json.dumps({"id": "main-pane-q", "pane": "q", "follows": "q.json", "kind": "table", "rows": [[2]]})
    )
    (tmp_path / "q.json").write_text('[{"n"')  # broken meanwhile
    s.py("display.STUCK = 0; display.resume()")
    s.wait_for(
        lambda: shown(s)[-1].get("trouble") == "the file cannot be read" and shown(s)[-1]["rows"] == [[2]]
    )


def growing(n, id="p1"):
    lines = "\n".join(f"step {i}" for i in range(max(0, n - 200), n))
    return {
        "kind": "say",
        "id": id,
        "pane": "t.log",
        "end": True,
        "follows": "t.log",
        "last": 200,
        "md": f"```\n{lines}\n```",
    }


async def test_the_window_gets_narrow_and_wide_again(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(1000))
    fake.block(id="p2", pane="run", **curves(log(50), "loss"))
    fake.block(**table(JOBS, id="p3", pane="jobs"))
    await until(lambda: len(app.pane.tiles) == 3)
    await settle(pilot)
    await pilot.press("ctrl+down")
    tile = app.focused
    for n, width in enumerate((90, 130, 90), 1001):
        await pilot.resize_terminal(width, 40)
        fake.block(**growing(n))
        await until(
            lambda n=n: (
                f"step {n - 1}" in str(app.pane.tiles["p1"].inside.data["md"]) and app.size.width == width
            )
        )
        await settle(pilot)
        assert app.focused is tile and "train-2" in seen(app)
        await pilot.press("-" if n == 1001 else "enter")
        await until(
            lambda n=n: (
                tile.table.query_ == "-"
                and tile.has_class("large") == (n == 1002)
                and "1 of 4 rows" in seen(app)
            )
        )  # the keys go on into it
    await pilot.press("escape", "tab", "tab")  # over the message box
    await until(lambda: "step 1002" in seen(app))
    await pilot.press("tab")
    await until(lambda: "━ loss" in seen(app))


async def test_what_grows_gets_room_and_what_goes_gives_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(id="p2", pane="run", **curves(log(50), "loss"))
    high = lambda id: app.pane.tiles[id].body.size.height
    for n in (300, 1, 300):  # the run begins anew
        fake.block(**growing(n))
        fake.block(**table([[f"job {i}", i] for i in range(n)], id="p3", pane="jobs"))
        await until(
            lambda n=n: (
                len(app.pane.tiles) == 3
                and (high("p1") >= 7 and high("p3") >= 7 if n > 1 else high("p1") == 1 and high("p3") == 2)
            )
        )
    before = high("p1")
    app.pane.close(app.pane.tiles["p2"])
    await until(lambda: high("p1") > before + 4 and high("p3") > before + 4)


async def test_a_log_grows_while_you_read_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(1000))
    await until(lambda: "step 999" in seen(app))
    await pilot.press("ctrl+down", "home")
    await settle(pilot)
    fake.block(**growing(1001))
    await settle(pilot, 5)
    assert "step 805" in seen(app) and "step 1000" not in seen(app)
    fake.block(**growing(1500))  # none of these lines is among the last ones any more
    await until(lambda: "new lines below" in seen(app))
    await settle(pilot)
    assert "step 805" in seen(app) and "the last 200 lines" in seen(app)
    await pilot.press("ctrl+x")
    assert app.clipboard.startswith("step 80") and app.clipboard.endswith("\nstep 999")  # what you read
    await pilot.press("end")
    await until(lambda: "step 1499" in seen(app) and "new lines below" not in seen(app))
    fake.block(**growing(1002))
    await until(lambda: "step 1001" in seen(app))
    await pilot.press("ctrl+x")
    assert app.clipboard.startswith("step 802\n") and app.clipboard.endswith("\nstep 1001")
    fake.block(**table(JOBS, id="p2", pane="jobs"))
    await until(lambda: len(app.pane.tiles) == 2)
    await settle(pilot)
    await pilot.press("home", "tab", "enter")  # the other one covers it
    await settle(pilot)
    fake.block(**growing(1003))
    await settle(pilot, 5)
    await pilot.press("enter")
    await settle(pilot, 5)
    assert "step 805" in seen(app) and "step 1002" not in seen(app)


async def test_a_text_in_place_of_a_log(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(1000))
    await until(lambda: "step 999" in seen(app))
    fake.block(kind="say", id="p1", pane="t.log", md="\n\n".join(f"point {i}" for i in range(300)))
    await until(lambda: "point" in seen(app))
    await settle(pilot, 5)
    assert "point 299" not in seen(app)


async def test_all_of_a_long_row(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    answer = "\n".join(f"line {i} of the answer" for i in range(30))
    b = dict(
        kind="table",
        id="p1",
        pane="answers",
        columns=["id", "answer", "score"],
        rows=[[1, answer, 0.75], [2, answer, 0.5]],
        total=2,
        md="",
    )
    fake.block(**b)
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    await pilot.press("ctrl+down", "enter")
    await settle(pilot)
    said = seen(app)
    assert "line 5 of the answer" in said and not re.search(r"score +0.75", said)
    for _ in range(2):
        await pilot.press("pagedown")
        await settle(pilot)
        said += seen(app)
    assert "line 29 of the answer" in said and re.search(r"score +0.75", said) and app.focused.table.at == 0
    fake.block(**{**b, "rows": [[1, answer, 0.25], [2, answer, 0.5]]})  # it changes while you read it
    await until(lambda: re.search(r"score +0.25", seen(app)))
    await pilot.press("pagedown")  # nothing is left of this one
    await settle(pilot)
    assert app.focused.table.at == 1 and re.search(r"id +2", seen(app))
    await pilot.click(app.focused.table, offset=(1, 1))
    await settle(pilot)
    assert app.focused.table.at == 0 and re.search(r"id +1", seen(app))


async def test_every_tile_can_be_seen_in_a_narrow_window(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(60, 24))
    for i in range(3):
        fake.block(**table([[f"job{i}-{k}", k] for k in range(30)], id=f"p{i}", pane=f"tile{i}"))
    await until(lambda: len(app.pane.tiles) == 3)
    await settle(pilot)
    await pilot.press("ctrl+down")
    await settle(pilot, 5)
    assert app.focused.b["pane"] in seen(app)


async def test_numbers_as_they_were_written(ui):  # noqa: F811
    """Those of a CSV file that would lose something as numbers, such as 3.10, are sorted as such; what has no value comes last."""
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(
        **table(
            [["a", "12.50"], ["b", ""], ["c", "9.10"], ["d", "nan"], ["e", "100"], ["f", "2.40"]],
            id="p1",
            pane="costs",
            trouble="the file is gone",
        )
    )
    await until(lambda: "costs  the file is gone  6 rows" in seen(app))
    await pilot.press("ctrl+down", "right", "shift+down")
    assert first(app) == ["e", "a", "c", "f", "b", "d"] and "12.50" in seen(app)
    fake.block(**table([["a", "1"], ["b", "3"]], id="p1", pane="costs", damaged=1))
    await until(lambda: "costs  without 1 damaged line  2 rows" in seen(app))


async def test_a_new_column_keeps_the_order(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "4 rows" in seen(app))
    await pilot.press("ctrl+down", "right", "shift+down")
    fake.block(**{**table([[0.5, *r] for r in JOBS], id="p1", pane="jobs"), "columns": ["acc", "job", "n"]})
    await until(lambda: len(app.focused.table.columns) == 3)
    assert [r[1] for r in app.focused.table.rows] == [
        "train-2",
        "copy",
        "train",
        "eval",
    ] and app.focused.table.column == 2


async def test_the_keys_stay_where_they_are(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="the conversation", state="done")
    for id in ("p1", "p2"):
        fake.block(**table(JOBS, id=id, pane=id))
    await until(lambda: len(app.pane.tiles) == 2)
    await settle(pilot)
    await pilot.press("ctrl+down")
    assert app.focused.b["id"] == "p2"
    fake.block(kind="notice", text="it is broken", level="error", id="p2", pane="p2")
    await until(lambda: "it is broken" in seen(app))
    await settle(pilot)
    assert app.focused.b["id"] == "p2"
    await pilot.press(
        "enter", "ctrl+down", "tab"
    )  # from the message box into the conversation, which was covered
    await settle(pilot)
    assert "the conversation" in seen(app)


@pytest.mark.parametrize("width", [90, 130])
async def test_a_question_while_a_tile_is_large(ui, width):  # noqa: F811
    fake, app, pilot = await ui(size=(width, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    await pilot.press("ctrl+down", "enter")
    fake.ask("q1", "Delete the old table?", ["yes", "no"])
    await until(lambda: "Delete the old table?" in seen(app))
    await settle(pilot)
    tile = app.focused
    assert (
        tile.region.y == 0 and tile.region.height > 30 and seen(app).startswith(" jobs")
    )  # nothing of the conversation is above it
    await pilot.press("enter")
    for n in range(40, 43):
        fake.block(**growing(n, id="p2"), closed=False)
        await until(lambda n=n: f"step {n - 1}" in seen(app))
    await settle(pilot)
    assert (
        "1 yes" in seen(app).split("jobs")[1].split("message")[0]
    )  # it stands below the pane, whatever moves in that


async def test_you_find_the_pane_as_you_left_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 24))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.send("session", session=fake.sessions["kid"])
    fake.block(kind="text", md="the conversation", state="done")
    for i in range(4):
        fake.block(**table([*JOBS, [f"mine {i}", 7]], id=f"p{i}", pane=f"tile {i}"))
    await until(lambda: len(app.pane.tiles) == 4 and "kid" in app.sessions)
    await settle(pilot)
    app.pane.tiles["p0"].focus()
    await pilot.press("right", "shift+down", *"ain", "enter", "ctrl+down")
    app.run_command("/agents kid")
    await until(lambda: app.current == "kid" and "tile" not in seen(app))
    fake.block("kid", **table([["other", 1]], id="k1", pane="of kid"))
    await until(lambda: "of kid  1 row " in seen(app) and "ctrl+↓" in seen(app))
    fake.block(**table([*JOBS, ["main", 50]], id="p0", pane="tile 0"))
    await pilot.press("left")
    await until(lambda: app.current == "main" and "3 of 5 rows  ain" in seen(app))
    await settle(pilot)
    assert app.typing and "the conversation" not in seen(app) and "of kid" not in seen(app)
    await pilot.press("ctrl+down")
    assert first(app) == ["train-2", "main", "train"] and "esc all rows" in seen(app)
    await pilot.press("escape")
    assert "esc small" in seen(app)
    await pilot.press("escape")
    await settle(pilot)
    assert "the conversation" in seen(app) and "tile 0  5 rows" in seen(app) and "esc back" in seen(app)


async def test_a_pane_in_which_nothing_happens_lays_out_nothing(ui, monkeypatch):  # noqa: F811
    from textual.screen import Screen

    fake, app, pilot = await ui(size=(100, 31))
    fake.block(id="p4", pane="loss", **curves(log(50), "loss"))
    fake.block(**growing(1000))
    fake.block(**table(JOBS, id="p2", pane="models"))
    await until(lambda: len(app.pane.tiles) == 3)
    laid, real = [], Screen._refresh_layout
    monkeypatch.setattr(
        Screen, "_refresh_layout", lambda self, *a, **kw: laid.append(1) or real(self, *a, **kw)
    )
    for height in (31, 38, 42):
        await pilot.resize_terminal(100, height)
        await settle(pilot, 5)
        laid.clear()
        app.pane.share()  # as after each change
        await settle(pilot, 2)
        assert not laid[2:], height  # at most what the panels need, which are asked once a second


async def test_a_log_is_at_its_end_when_you_come_back_and_in_any_window(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 34))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.send("session", session=fake.sessions["kid"])
    fake.block(id="p4", pane="loss", **curves(log(50), "loss"))
    fake.block(**growing(1000))
    fake.block(**table(JOBS, id="p2", pane="models"))
    await until(lambda: len(app.pane.tiles) == 3 and "kid" in app.sessions)
    for width in (100, 120, 90, 100):
        await pilot.resize_terminal(width, 34)
        await until(lambda w=width: app.size.width == w)
        for name in ("main", "kid", "main"):
            await app.show_session(name)
            await settle(pilot, 3)
        await until(lambda: "step 999" in seen(app))
        drawn = [t.size for t in app.pane.tiles.values()]
        for _ in range(10):  # and nothing in it goes to and fro
            await pilot.pause(0.02)
            assert [t.size for t in app.pane.tiles.values()] == drawn, width


async def test_a_tile_says_that_nobody_follows_its_file(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(20))
    fake.block(kind="say", id="p2", pane="notes", md="no file", state="done")
    await until(lambda: "step 19" in seen(app) and "no file" in seen(app))
    for alive in (False, True):
        fake.sessions["main"]["alive"] = alive
        fake.status("main", "idle")
        await until(lambda a=alive: seen(app).count("no longer followed: main does not run") == (not a))


async def test_what_was_shown_last_stays_in_sight(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 30))
    fake.block(id="p4", pane="run", **curves(log(50), "loss"))
    for id, name in (("p1", "results"), ("p2", "more"), ("p3", "summary")):
        fake.block(**table(JOBS[:1], id=id, pane=name), closed=False)
    row = lambda name: next((x for x in seen(app).splitlines() if name in x), "")
    await until(lambda: "ctrl+↓" in row("summary") and "ctrl+↓" not in row("results"))
    for n in range(2, 40, 6):
        for id, name in (("p1", "results"), ("p2", "more")):
            fake.block(**table([[f"job {i}", i] for i in range(n)], id=id, pane=name))
        await until(lambda n=n: app.pane.tiles["p2"].table.total == n)
        await settle(pilot)
        assert row("summary")
    app.query_one("#right").scroll_home(animate=False), app.pane.sight.clear()  # as with the wheel
    await settle(pilot)
    assert not row("summary")
    await pilot.press("ctrl+down", "?")
    await until(lambda: app.screen is not app.base and app.pane.tiles["p3"].table.query_ == "")


async def test_files_of_the_same_name(start):  # noqa: F811
    sup = await start({})
    sup.new()
    async with Run(sup) as (app, pilot):
        for d in ("run1", "run2"):
            (sup.root / d).mkdir()
            (sup.root / d / "metrics.json").write_text(json.dumps([{"acc": d}]))
            await say(app, pilot, f"/show {d}/metrics.json")
        await until(lambda: [t.b.get("rows") for t in app.pane.tiles.values()] == [[["run1"]], [["run2"]]])


async def test_the_start_of_a_long_path_gives_way(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    name = f"runs/{'x' * 70}/metrics.json"
    fake.block(**table(JOBS, id="p1", pane=name, follows=name))
    for width in (130, 80):
        await pilot.resize_terminal(width, 40)
        await until(lambda: re.search(r"…x+/metrics.json  4 rows", seen(app)))


async def test_a_copy_has_the_pane_too(start):  # noqa: F811
    sup = await start({"main": [{"python": "show([{'n': 1}], 'jobs')"}, "ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: app.pane.tiles and app.session["status"] == "idle")
        a, _ = await sup.fork("main")
        await until(lambda: a.name in app.sessions and app.blocks.get(a.name))
        await app.show_session(a.name)
        await until(lambda: [t.b["id"] for t in app.pane.tiles.values()] == [f"{a.name}-pane-jobs"])


@pytest.mark.parametrize("rows", [[[1]], {"ab": 1}, [7]])
async def test_a_damaged_table_does_not_end_the_interface(ui, rows):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="table", columns=["a", "b"], rows=rows, total=1, id="p1", pane="jobs")
    fake.block(kind="say", md="**3** of 9", id="p2", pane="progress")
    await until(lambda: "3 of 9" in seen(app) and app.told)
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "4 rows" in seen(app))


async def test_a_widget_of_a_plugin_is_shown_as_text(ui):  # noqa: F811
    from textual.widgets import Static

    from lane.ui import api

    fake, app, pilot = await ui(size=(130, 40))
    api.renderers.append({"kind": "say", "do": lambda b: Static("mine"), "fold": None})
    try:
        fake.block(kind="say", md="three of 9", id="p2", pane="progress")
        await until(lambda: "three of 9" in seen(app))
    finally:
        api.renderers.pop()


async def test_your_place_in_a_tile_is_yours(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    text = [f"line {i}." for i in range(100)]
    fake.block(kind="say", id="p2", pane="notes", md="\n\n".join(text), state="done")
    await until(lambda: len(app.pane.tiles) == 2)
    await settle(pilot)
    app.pane.tiles["p1"].focus()
    await pilot.press("down")
    fake.block(
        **table([["new", 1], ["copy", 21], ["train", 4], ["eval", None]], id="p1", pane="jobs")
    )  # it stands elsewhere, and its number is another one
    await until(lambda: "4 rows" in seen(app) and "21" in seen(app))
    assert app.focused.table.row == ["copy", 21]
    app.pane.tiles["p2"].focus()
    await pilot.press("pagedown", "pagedown")
    await settle(pilot)
    top = re.search(r"line \d+\.", seen(app))[0]
    fake.block(
        kind="say",
        id="p2",
        pane="notes",
        md="\n\n".join([*(f"before {i}." for i in range(30)), *text]),
        state="done",
    )
    await settle(pilot, 5)
    assert top != "line 0." and re.search(r"(line|before) \d+\.", seen(app))[0] == top


async def test_only_what_is_shown_moves_the_pane(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 24))
    show = lambda i, n=0, **kw: fake.block(
        kind="say", id=f"p{i}", pane=f"tile {i}", md=f"text {i} {n}\n\n" + "more\n\n" * 7, state="done", **kw
    )
    for i in range(5):
        show(i, closed=False)
    await until(
        lambda: len(app.pane.tiles) == 5 and "text 4 0" in seen(app)
    )  # the one that came last is in sight
    show(0, 1)  # something in it has changed
    await settle(pilot, 5)
    assert "text 4 0" in seen(app) and "text 0" not in seen(app)
    show(0, 2, closed=False)
    await until(lambda: "text 0 2" in seen(app))
    await pilot.press("ctrl+down")
    assert app.focused.b["id"] == "p0"
    await pilot.press("ctrl+down")
    show(3, 1), await settle(pilot, 5)
    await pilot.press("ctrl+down")
    assert app.focused.b["id"] == "p0"  # where you were
    show(4, 1, closed=False), await settle(pilot, 5)
    assert app.focused.b["id"] == "p0" and "text 0 2" in seen(app)  # you are in it, so nothing moves
    fake.block(id="p0", pane="tile 0", state="gone")
    await until(lambda: "p0" not in app.pane.tiles)
    await settle(pilot)
    assert app.focused.b["id"] == "p1"
    await pilot.press("ctrl+down")
    show(3, 2, closed=False), await settle(pilot, 5)
    await pilot.press("ctrl+down")
    assert app.focused.b["id"] == "p3"


async def test_a_job_that_updates_a_tile_does_not_open_it_again(start):  # noqa: F811
    loop = "@bg\ndef watch():\n    import time\n    for i in range(400):\n        show([{'n': i}], 'n')\n        time.sleep(0.05)"
    sup = await start(
        {
            "main": [
                {"python": loop},
                "ok",
                {"python": "print(1)"},
                "ok",
                {"python": "show([{'n': 'new'}], 'n')"},
                "ok",
            ]
        }
    )
    s, now = sup.new(), lambda: s.blocks["main-pane-n"]
    for text in ("go", "another cell"):  # which changes nothing about it
        sup.steer(s, text)
        await until(
            lambda: (
                "main-pane-n" in s.blocks
                and s.status == "idle"
                and list(texts(s)).count("ok") == 1 + (text != "go")
            ),
            15,
        )
        sup.close_pane(s, "main-pane-n")
        was = now()["rows"][0][0]
        await until(lambda n=was: now()["rows"][0][0] > n + 5, 15)
        assert now()["closed"]
    sup.steer(s, "show it")
    await until(lambda: not now()["closed"], 15)


def test_a_file_without_a_line_that_can_be_read_is_not_called_empty(lane, tmp_path):
    (tmp_path / "a.jsonl").write_text('{"step": 1, "loss": 2} and more\n' * 3)
    assert "can be read" in lane().py("show('a.jsonl', 'a', y='loss', x='step')")
