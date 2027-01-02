"""show(): values as tables, in the conversation or in the pane; and what one is used to from notebooks."""

import ast
import dataclasses
import io
import itertools
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from rich.console import Console
from test_review_ui import burst, seen, settle, ui  # noqa: F401
from test_supervisor import start, texts, until  # noqa: F401
from test_ui import Run, say
from test_visuals import _tg
from textual.screen import Screen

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


TABLES = [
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
]


def test_what_is_a_table():
    for value, columns, rows in TABLES:
        assert tables.table(value) == {"columns": columns, "rows": rows, "total": len(rows)}
    for value in (
        [],
        "ab",
        [1, 2],
        [(1, 2), (1,)],
        [[]],
        Frame,
        [ElementTree.Element("a", b="c")],
    ):
        assert tables.table(value) is None, value
    odd = [{"n": 1, "a": Array([1, 2])}, {"n": NAType(), "a": 2}, {"n": float("nan")}]  # they do not compare
    assert tables.table(odd)["rows"] == [[1, "[1, 2]"], [None, 2], ["nan", None]]
    json.dumps(tables.table([{"x": float("inf"), "y": 10**400}]), allow_nan=False)


def test_what_is_long_is_cut_and_says_so(tmp_path):
    t = tables.table([{"n": i} for i in range(50_000)])
    assert (
        len(t["rows"]) == tables.MOST and t["total"] == 50_000 and "… 49,950 more rows" in tables.markdown(t)
    )
    assert tables.table([{"a": "x" * 3000}])["rows"][0][0].endswith("x … 1,000 more characters")
    run = {
        f"q{q}": {f"d{q * 100 + i}": q for i in range(100)} for q in range(50)
    }  # {query: {document: score}}
    t = tables.table(run)
    assert len(t["columns"]) == tables.WIDE + 1 and t["columns"][-1] == "… 4,801 more columns"
    assert t["rows"][1][:2] == ["q1", None] and {len(r) for r in t["rows"]} == {tables.WIDE + 1}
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


def test_numbers_of_a_csv_file(tmp_path):
    for text, rows in (
        # versions and hashes stay as they are
        (
            "python,commit,v\n3.9,1234e5,1.0\n3.10,7,0.25\n",
            [["3.9", "1234e5", 1.0], ["3.10", "7", 0.25]],
        ),
        ("\ufeffa,b\n0.50,1e-05\n0.25,2.5E3\n", [[0.5, 1e-05], [0.25, 2500.0]]),
        # a run that has diverged is not one without a value
        ("a,b\n1,x\n,2\nnan,3\n", [[1, "x"], [None, "2"], ["nan", "3"]]),
        ("a, b\n1, 2.5\n2, 10.5\n", [[1, 2.5], [2, 10.5]]),
        ("a,b\n1, x\n", [[1, " x"]]),
        ("p\n0.25\n1.5e-10\n0.031\n", [[0.25], [1.5e-10], [0.031]]),
        ("name,n,zip\na,1.5,007\n\n'b|c',-2\n", [["a", 1.5, "007"], ["'b|c'", -2, ""]]),
    ):
        (tmp_path / "a.csv").write_text(text)
        t, _ = tables.read(tmp_path / "a.csv")
        assert t["rows"] == rows and not t["columns"][0].startswith("\ufeff")
    assert "'b\\|c'" in tables.markdown(t)


def test_a_file_that_is_still_being_written(tmp_path, monkeypatch):
    f = tmp_path / "a.jsonl"
    f.write_text('{"n": 1}\n{"n": 2}\n{"n"')
    assert tables.read(f)[0]["rows"] == [[1], [2]]
    f.write_text('{"n": 1}\n{"n"\n{"n": 3}\n')  # a run was killed while it wrote, and resumed
    assert tables.read(f) == ({"columns": ["n"], "rows": [[1], [3]], "total": 2, "damaged": 1}, "")
    f.write_text("no JSON\n" * 100)
    with pytest.raises(ValueError, match="these are no JSON lines, such as line 20: no JSON"):
        tables.read(f)

    def half(path):
        raise Exception("failed to fill whole buffer")

    monkeypatch.setitem(sys.modules, "polars", SimpleNamespace(read_parquet=half))
    for name, text, why in (
        ("a.json", '[{"n": 1}, {"n', "line 1"),
        ("a.json", '[{"n": 1},\n {"n": 2},]\n', "line 2"),
        ("a.csv", "", "no table in it yet"),
        ("a.parquet", "", "whole buffer"),
    ):
        (tmp_path / name).write_text(text)
        with pytest.raises(tables.Half, match=why):
            tables.read(tmp_path / name)


def log(n):
    """As a trainer writes it: a loss in each line, now and then one with eval_loss instead."""
    return [
        {"step": i, "eval_loss": 2 / (i + 1)}
        if i % 500 == 499
        else {"step": i, "loss": 50.0 if i == 777 else 1 / (i + 1)}
        for i in range(n)
    ]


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
    assert frames(c)[0]["x"] == "step" and [loss["name"], other["name"]] == ["loss", "eval_loss"]
    assert len(loss["points"]) <= 200 == len(other["points"])
    assert (777, 50.0) in loss["points"] and loss["points"][-1][0] == 99_998  # no peak is lost, nor the end
    assert "highest 50 at 777" in c["md"] and "at 99998 (last)" in c["md"]
    c = curves([{"run": r, "n": n, "v": n * r} for n in range(3) for r in (2, 1)], "v", x="n", by="run")
    assert [(o["name"], o["points"]) for o in lines_of(c)] == [
        ("2", [(0, 0), (1, 2), (2, 4)]),
        ("1", [(0, 0), (1, 1), (2, 2)]),
    ]
    c = curves([{"day": "b", "v": 1}, {"day": "a", "v": 2}], "v", x="day")
    assert frames(c)[0]["ends"] == ["a", "b"] and lines_of(c)[0]["points"] == [(0, 2), (1, 1)]
    line, md = one([{"at": f"checkpoint-{n}", "loss": n} for n in (500, 1000, 1500, 2000)], x="at")
    assert [v for _, v in line["points"]] == [500, 1000, 1500, 2000]
    assert "highest 2000 at checkpoint-2000" in md
    assert lines_of(curves([{"v": 3}, {"v": 4}], "v"))[0]["points"] == [(1, 3), (2, 4)]
    line, md = one(log(50), ["loss", "eval_loss"])
    assert line["name"] == "loss" and md.endswith("no column so far: eval_loss")
    for rows, y, text in (([{"a": 1}], "b", "no column 'b', but a"), ([{"a": "x"}], "a", "no numbers in a")):
        with pytest.raises(ValueError, match=text):
            curves(rows, y)


def test_curves_of_files(tmp_path):
    (tmp_path / "a.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log(2000)) + '{"st')
    (tmp_path / "a.csv").write_text("step,loss\n1,2.5\n2,nan\n3,1.5\n")
    (tmp_path / "a.json").write_text(json.dumps({"best": 1, "log_history": log(10)}))
    assert lines_of(curves("a.jsonl", "loss", tmp_path))[0]["points"][-1] == (1998, 1 / 1999)
    assert lines_of(curves("a.csv", "loss", tmp_path))[0]["points"] == [(1, 2.5), (3, 1.5)]
    assert curves("a.json", "loss", tmp_path)["what"] == "#log_history"
    (tmp_path / "a.jsonl").write_text("")
    with pytest.raises(tables.Half, match="it is empty"):
        curves("a.jsonl", "loss", tmp_path)


def one(rows, y="loss", **kw):
    c = curves(rows, y, **kw)
    return lines_of(c)[0], c["md"]


def test_a_curve_with_gaps_and_one_that_ends_in_nan(tmp_path):
    """Said in the same way of rows and of a file."""
    nan = float("nan")
    for bad, said in ((range(50, 100), "nan/inf from 50 on"), (range(20, 80), "gaps at 60 nan/inf")):
        rows = [{"step": i, "loss": nan if i in bad else 1 / (i + 1)} for i in range(100)]
        (tmp_path / "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        from_rows, from_file = curves(rows, "loss", tmp_path), curves("a.jsonl", "loss", tmp_path)
        assert said in from_rows["md"]
        assert from_rows["md"].splitlines()[1] == from_file["md"].splitlines()[1]
    # the line has a gap there, also in characters
    whole = curves([r for r in rows if r["loss"] == r["loss"]], "loss", tmp_path)
    assert dots(drawn_as_text(from_rows)) < 0.8 * dots(drawn_as_text(whole))
    rows = [
        {"run": r, "step": i, "loss": nan if r == "lr10" else i} for i in range(3) for r in ("lr10", "base")
    ]
    c = curves(rows, "loss", by="run")
    assert [(o["name"], len(o["points"]), o.get("nan")) for o in lines_of(c)] == [
        ("base", 3, None),
        ("lr10", 0, 0),
    ] and "- lr10: no number" in c["md"]
    with pytest.raises(ValueError, match="there are no numbers in loss"):
        curves([{"loss": nan}], "loss")
    (tmp_path / "a.csv").write_text("epoch,loss\n1,3\n2,2\n,9\n10,1\ninf,7\n11,inf\n")
    line = lines_of(curves("a.csv", "loss", tmp_path, x="epoch"))[0]
    assert line["points"] == [(1, 3), (2, 2), (10, 1)] and line["nan"] == 11


def drawn_as_text(b, width=60):
    console = Console(width=width, record=True, file=io.StringIO())
    for f in frames(b) or []:
        console.print(draw(f, width))
    return console.export_text()


def dots(text):
    return sum(bin(ord(c) - 0x2800).count("1") for c in text if "\u2800" < c <= "\u28ff")


def test_curves_of_runs_that_went_back_or_have_another_order(tmp_path):
    rows = [*({"step": i, "loss": 1} for i in range(0, 1001, 100))]
    rows += [{"step": i, "loss": 4} for i in (600, 700, 800)]  # it was resumed from step 600
    line, md = one(rows)
    assert line["points"][-4:] == [(500, 1), (600, 4), (700, 4), (800, 4)]
    assert "without 5 earlier points, as the steps went back to 600" in md
    line, _ = one([{"step": n, "loss": i} for i, n in enumerate([100, 200, 300, 200, 300, 400, 300, 400])])
    assert line["points"] == [(100, 0), (200, 3), (300, 6), (400, 7)]  # twice, with few points
    line, _ = one([{"step": i, "loss": i * 37 % 100} for i in reversed(range(100))])  # the newest first
    assert line["points"] == [(i, i * 37 % 100) for i in range(100)]
    # a step that repeats is one more point
    sets = [{"step": n, "set": e, "acc": n + len(e)} for n in (100, 200, 300) for e in ("gsm", "mmlu")]
    line, md = one(sets, "acc")
    assert len(line["points"]) == 6 and "earlier" not in md


@pytest.mark.parametrize(("log", "order"), [(False, lambda x: x), (True, lambda x: x * 7919 % 40_009)])
def test_a_long_curve_is_true_in_each_part_of_its_axis(log, order):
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


def test_what_is_not_drawn_is_said(tmp_path):
    rows = [{"step": i, "loss": 1 - i / 50, "kl": i % 10} for i in range(100)]
    o = charts.xy("line", rows, ["loss", "kl"])
    o["yAxis"]["type"] = "log"
    md = charts.said(charts.filled(o))
    assert "0 or below (log axis) from 50 on" in md and "gaps at 10 values at 0 or below" in md
    own = {"yAxis": {"type": "log"}, "series": [{"type": "bar", "data": [3, 0, -1]}]}
    assert "2 values at 0 or below (log axis) left out" in charts.said(charts.filled(own))
    with pytest.raises(ValueError, match="no numbers above 0"):
        charts.filled(charts.xy("line", [{"loss": -1}], "loss") | {"yAxis": {"type": "log"}})
    rows = [{"v": float("nan") if i < 9 else i} for i in range(100)]
    assert "9 nan/inf left out" in charts.said(charts.filled(charts.xy("histogram", rows, x="v")))
    (tmp_path / "a.jsonl").write_text('{"step":1,"loss":1}\n{"step":2,"lo\n{"step":3,"loss":3}\n')
    assert "without 1 damaged line" in curves("a.jsonl", "loss", tmp_path)["md"]
    for kind in ("scatter", "bar"):  # several with the same x: what is copied has them all
        o = charts.filled(charts.xy(kind, [{"m": "m", "acc": a} for a in (0.9, 0.5, 0.1)], "acc", x="m"))
        assert [r[1] for r in charts.table(o)["rows"]] == [0.9, 0.5, 0.1]
    assert "bars lie over others" in charts.said(o)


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
    (tmp_path / "b.jsonl").write_text('{"step": 1, "loss": 2} and more\n' * 3)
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
    assert "can be read" in s.py("show('b.jsonl', 'b', y='loss', x='step')", 30)  # not: it is empty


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


def test_two_windows_that_open_the_same_at_once(lane, tmp_path):
    """It is still the user who looks at it, so the agent is not told, and lane does not take it for something that the agent shows."""
    s = lane()
    (tmp_path / "a.txt").write_text("started\n")
    s.py("""from lane.live import display
real, both = display._fetched, []
def while_the_other_comes(value):
    both.append(1)
    if len(both) == 1: display.beside('a.txt', 'a')
    return real(value)
display._fetched = while_the_other_comes; display.beside('a.txt', 'a'); display._fetched = real""")
    s.wait_for(lambda: any(b.get("pane") == "a" for b in s.blocks.values()))
    assert not any("closed" in b for b in s.blocks.values() if b.get("pane") == "a")
    s.py("1")
    assert "shown to the user" not in str(s.messages)


def test_show(lane, tmp_path):
    """The agent reads what you see: once for each cell, and of a long one the beginning."""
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
    csv = next(b for b in shown(s) if b.get("title") == "r.csv")
    assert sorted(b["kind"] for b in shown(s)) == ["say", "table", "table"] and csv["rows"] == [[1, 2]]
    (tmp_path / "l.jsonl").write_text("broken\n" + "".join(f'{{"n": {i}}}\n' for i in range(70)))
    assert s.py("show('l.jsonl', 'l')").splitlines()[1:] == [
        "n",
        *map(str, range(50)),
        "… 20 more rows",
        "[without 1 damaged line]",
    ]
    assert s.py("for i in 1, 2, 3: show([{'n': 1}], 'x')") == "[shown to the user, in the pane]\nn\n1"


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
    """Not what the agent looks at, nor what is only kept."""
    s = lane([{"python": "[{'n': 1}]"}, "ok"])
    there = lambda: sum(b["kind"] == "table" for b in s.blocks.values())
    s.turn("go")
    assert there() == 0
    s.wire.send("python", text="[{'n': 1}]")
    s.wait_for(there)
    s.wire.send("python", text="x = [{'n': 1}]")
    s.wire.send("python", text="'end'")
    s.wait_for(lambda: any("'end'" in b.get("output", "") for b in s.blocks.values()))
    assert there() == 1


def test_what_a_file_has_in_it(tmp_path):
    for name, text, what, columns, rows in (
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
    ):
        (tmp_path / name).write_text(text)
        assert tables.read(tmp_path / name) == (
            {"columns": columns, "rows": rows, "total": len(rows)},
            what,
        )
    for text in "[1, 2]", "[]":
        (tmp_path / "a.json").write_text(text)
        assert tables.read(tmp_path / "a.json") == (None, "")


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
    looked(s)
    s.wait_for(lambda: now().get("trouble") == "the file cannot be read" and now()["rows"] == [[1]])
    f.write_text('[{"n": 1}, {"n": 2}]')
    looked(s)
    s.wait_for(lambda: now().get("rows") == [[1], [2]] and "trouble" not in now())
    f.rename(tmp_path / "away")
    looked(s)
    s.wait_for(lambda: now().get("trouble") == "the file is gone" and now()["rows"] == [[1], [2]])
    (tmp_path / "away").rename(f)  # as it was
    looked(s)
    s.wait_for(lambda: "trouble" not in now())
    f.write_text('[{"n": 3}]')
    looked(s)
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
    s.py("from lane.live import display; display.SLOW = 0")
    s.py("t = time.time(); show('big.json', 'big'); t = time.time() - t", 60)
    s.wait_for(lambda: shown(s))
    b = shown(s)[0]
    assert (
        len(b["rows"]) == tables.FEW and b["total"] == 200_000 and len(json.dumps(b)) < 10_000
    )  # what goes through the centre
    assert re.fullmatch(r"data of \d\d:\d\d", tables.damaged(b))  # as it is read only now and then
    assert len(json.loads((s.dir / "tables" / b["all"]).read_text())) == tables.MOST
    assert s.py("go = False; worst < max(0.3, t / 2)") == "True", s.py("t, worst")
    s.py("show(None, 'big')")
    assert not list((s.dir / "tables").iterdir())


def test_of_lines_only_the_first_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(tables, "LARGEST", 1000)
    for name, text in (
        ("a.csv", "n,text\n" + '1,"a\nb\nc"\n' * 11_000),  # a line break in a cell is no row
        ("a.jsonl", '{"n": 1}\n' * 11_000),
    ):
        (tmp_path / name).write_text(text)
        t, _ = tables.read(tmp_path / name)
        assert len(t["rows"]) == tables.MOST and t["total"] == 11_000, name
    (tmp_path / "a.json").write_text("[" + "1," * 1000 + "1]")
    with pytest.raises(ValueError, match="only as JSON lines or CSV"):
        tables.read(tmp_path / "a.json")


def test_a_file_is_shown_as_soon_as_there_is_something_in_it(lane, tmp_path):
    os.mkfifo(tmp_path / "pipe.csv")
    s = lane()
    now = lambda name: s.blocks.get(f"main-pane-{name}", {})
    assert "pipe.csv yet" in s.py("show('pipe.csv', 'p')")  # it holds no other file up
    assert f"there is no {tmp_path / 'r.jsonl'} yet" in s.py("show('r.jsonl', 'r')")  # where it is looked for
    assert "FileNotFoundError" in s.py("show('r.jsonl')") and "see r.jsonl" in s.py("show('see r.jsonl')")
    with open(tmp_path / "r.jsonl", "w") as f:
        f.write('{"n": 1}\n{"n"')
        f.flush()
        s.wait_for(lambda: now("r").get("rows") == [[1]])
    s.py("show('log.jsonl', 'loss', y='loss')")
    (tmp_path / "log.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log(1000)))
    s.wait_for(lambda: now("loss").get("kind") == "chart")
    f = tmp_path / "failures.json"
    f.write_text("[]")
    assert "failures.json: there is no table in it" in s.py("show('failures.json', 'f')")
    f.write_text('[{"test": "a"}]')
    s.wait_for(lambda: now("f").get("rows") == [["a"]])
    f.write_text("[]")  # none fails any more
    s.wait_for(lambda: "there is no table in it" in now("f").get("text", ""))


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


def test_the_agent_gets_it_from_wherever_it_is_shown(lane):
    where = """
import threading, time
done = []
def one(n, *name):
    show([{'n': n}], *name)
    done.append(n)
bg(lambda: one(41), name='j').wait()
loop.timer(.3, lambda: one(42))
threading.Timer(.3, lambda: one(43)).start()
loop.timer(.3, lambda: one(44, 'x'), repeat=True)"""  # the last one updates the pane: told once
    wait = "while not {42, 43} <= {*done} or done.count(44) < 3: time.sleep(0.02)\nprint('the second')"
    s = lane([{"python": where}, {"python": wait}, "ok"])
    s.turn("go")
    got = s.requests[-1]["messages"]
    said = "\n".join(str(m["content"]) for m in got)
    tools = [m["content"] for m in got if m["role"] == "tool"]
    # not in the output of a cell that has nothing to do with it
    assert "the second" in tools[1] and "shown to the user" not in tools[1]
    assert "41" in s.py("print(me.jobs['j'].out)")
    assert [said.count(f"]\nn\n{n}") for n in (42, 43, 44)] == [1, 1, 1], said


def test_a_log_shows_its_end(lane, tmp_path):
    (tmp_path / "train.log").write_text("".join(f"step {i}\n" for i in range(5000)))
    s = lane()
    now = lambda name: s.blocks.get(f"main-pane-{name}", {})
    s.py("show('train.log', 'log')")
    s.wait_for(lambda: "step 4999" in now("log").get("md", ""))
    assert "step 4000\n" not in now("log")["md"] and now("log")["end"] and now("log")["last"] == 200
    with open(tmp_path / "train.log", "a") as f:
        f.write("step 5000\n")
    s.wait_for(lambda: "step 5000" in now("log")["md"])
    (tmp_path / "vllm.log").write_text(
        "".join(f"\x1b[32mline {i}\x1b[0m {'prompt ' * 300}\n" for i in range(400))
    )
    s.py("show('vllm.log', 'log')")
    s.wait_for(lambda: "line 399 prompt" in now("log")["md"])
    assert now("log")["md"].endswith("prompt \n```") and "\x1b" not in now("log")["md"]
    bar = "\r".join(f"{i}/5000 it" for i in range(5001))
    (tmp_path / "bar.log").write_text(f"epoch 1\nTraceback\n{bar}\nepoch 2\r\n")
    out = s.py("show('bar.log', 'log')")  # of a progress bar only how it stands
    assert "epoch 1\nTraceback\n5000/5000 it\nepoch 2" in out and "4999" not in out
    (tmp_path / "new.log").write_text("")
    s.py("show('new.log', 'new')")
    s.wait_for(lambda: now("new").get("md") == "no output")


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


async def into(app, pilot, id):
    """Open this tile, as from the list below the message box."""
    await until(lambda: id in app.pane.tiles)
    app.pane.open_tile(app.pane.tiles[id])
    await until(lambda: app.focused is app.pane.tiles[id])
    await settle(pilot)


async def test_the_pane(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="the conversation", state="done")
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "pane  jobs" in seen(app) and "the conversation" in seen(app))
    assert app.typing and len(app.items()) == 1  # not in the conversation, and it has not opened by itself
    await into(app, pilot, "p1")
    assert "the conversation" not in seen(app)
    await pilot.press("right", "shift+down")
    assert first(app) == ["train-2", "copy", "train", "eval"]  # as numbers, empty ones last
    await pilot.press(*"/train", "down")
    assert first(app) == ["train-2", "train"] and "2 of 4 rows" in seen(app)
    fake.block(**table([*JOBS, ["train-3", 50]], id="p1", pane="jobs"))
    await until(lambda: "3 of 5 rows" in seen(app))
    assert first(app) == ["train-2", "train-3", "train"] and app.focused.table.row == [
        "train",
        3,
    ]  # sorted, searched and chosen as before
    await settle(pilot)
    assert re.search(r"n +3 *$", seen(app), re.MULTILINE)  # all of the row
    await pilot.press("up", "up")
    fake.block(**table([["train-4", 200], ["train-3", 50], *JOBS], id="p1", pane="jobs"))
    await until(lambda: "4 of 6 rows" in seen(app))
    assert (
        app.focused.table.row == ["train-2", 100] and first(app)[0] == "train-4"
    )  # you still read the same one
    fake.block(**table([*JOBS, ["train-3", 50]], id="p1", pane="jobs"))
    await until(lambda: "3 of 5 rows" in seen(app))
    await pilot.press("y")
    assert app.clipboard == "job,n\ntrain-2,100\ntrain-3,50\ntrain,3\n"
    await pilot.press("escape", "escape")  # all rows; the conversation
    await settle(pilot)
    assert app.typing and "the conversation" in seen(app) and "5 rows" not in seen(app)
    await pilot.press(*"hi", "ctrl+down")
    await until(lambda: "5 rows" in seen(app) and not app.typing)
    await pilot.press("ctrl+down")
    assert app.typing and app.query_one("#prompt").text == "hi"


async def test_the_list_of_what_is_shown(ui):  # noqa: F811
    """It says what is new until you have seen it; from there you open and close. On a Mac the key called delete is backspace."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    for i in range(3):
        fake.block(**table(JOBS, id=f"p{i}", pane=f"tile{i}"))
    await until(lambda: "tile0  ·  tile1  ·  tile2" in seen(app))
    await pilot.press("down")
    while "tile1" not in str(app.query_one("#dock").row["text"]):
        await pilot.press("down")
    await until(lambda: seen(app).count("● tile") == 3)
    await pilot.press("enter")
    await until(lambda: "4 rows" in seen(app) and "the conversation" not in seen(app))
    assert app.focused is app.pane.tiles["p1"]
    await pilot.press("escape", "down")
    while "tile1" not in str(app.query_one("#dock").row["text"]):
        await pilot.press("down")
    await until(lambda: seen(app).count("● tile") == 2)
    await pilot.press("backspace")
    await until(lambda: "p1" not in app.pane.tiles)
    await pilot.press("delete")  # the one that stands there now
    await until(lambda: len(app.pane.tiles) == 1)
    assert "p1" in [m["id"] for m in fake.of("unshow")] and "the conversation" in seen(app)
    await pilot.press("escape")
    app.run_command("/show tile1")  # you ask for it, so it opens
    await until(lambda: app.focused is app.pane.tiles.get("p1") and "4 rows" in seen(app))


async def test_what_you_ask_for_opens_as_soon_as_it_is_there(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    app.run_command("/show r.csv")
    await until(lambda: fake.of("show"))
    fake.block(**table(JOBS, id="p2", pane="other"))  # of the agent: it opens nothing
    await until(lambda: "p2" in app.pane.tiles)
    await settle(pilot)
    assert app.typing and "the conversation" in seen(app)
    fake.block(**table(JOBS, id="p1", pane="r.csv"))
    await until(lambda: app.focused is app.pane.tiles.get("p1") and "4 rows" in seen(app))


async def test_you_write_while_a_tile_is_open(ui):  # noqa: F811
    """Tab goes between them. Esc brings the conversation back before it stops anything, and so does what you send."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    fake.status("main", "working")
    await into(app, pilot, "p1")
    await pilot.press("tab", *"why", "shift+tab")
    assert app.focused is app.pane.tiles["p1"]
    await pilot.press("tab", "escape")
    await until(lambda: "the conversation" in seen(app) and "4 rows" not in seen(app))
    assert app.typing and app.query_one("#prompt").text == "why" and not fake.of("stop")
    await into(app, pilot, "p1")
    await pilot.press("tab", "enter")
    await until(lambda: [m["text"] for m in fake.of("user")] == ["why"] and "the conversation" in seen(app))
    await pilot.press("escape")
    await until(lambda: fake.of("stop"))


async def test_what_plugins_show_in_the_pane(ui):  # noqa: F811
    """It is a tile like any other, also a widget, which stays the same one when you close it and want it back."""
    ui.fake.root.joinpath(".lane/ui").mkdir(exist_ok=True)
    ui.fake.root.joinpath(".lane/ui/two.py").write_text(
        "from textual.widgets import Input\nfrom lane.ui.api import app, panel\nbox = Input('in the widget')\n"
        "@panel('load', 'right')\ndef load(): return app.state.get('load')\n"  # right: as it was called before
        "@panel('form')\ndef form(): return box\n"
    )
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    await until(lambda: "pane  form" in seen(app))
    fake.send("ui.set", session="main", name="load", value="GPU 81 %")
    await until(lambda: "load" in seen(app))
    await into(app, pilot, "panel-load")
    assert "GPU 81 %" in seen(app)
    fake.send("ui.set", session="main", name="load", value="GPU 79 %")
    await until(lambda: "GPU 79 %" in seen(app))
    for _ in range(2):
        app.run_command("/show form")
        await until(lambda: "in the widget" in seen(app))
        app.pane.close(app.pane.tiles["panel-form"])
        await until(lambda: "the conversation" in seen(app) and "form" not in seen(app))
    fake.send("ui.set", session="main", name="load", value=None)
    await until(lambda: not app.pane.tiles and "load" not in seen(app))
    assert not app.told


async def test_tiles_come_go_and_change_their_kind(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs.csv"))
    fake.block(kind="say", md="**3** of 9", id="p2", pane="progress")
    await into(app, pilot, "p2")
    assert "3 of 9" in seen(app)
    fake.block(kind="say", md="**4** of 9", id="p2", pane="progress")
    await until(lambda: "4 of 9" in seen(app))
    await into(app, pilot, "p1")
    assert "4 rows" in seen(app)
    fake.block(kind="say", md="no jobs", id="p1", pane="jobs.csv")
    await until(lambda: "no jobs" in seen(app) and "4 rows" not in seen(app))
    await until(lambda: app.focused is app.pane.tiles["p1"])
    await pilot.press("delete")
    await until(lambda: "no jobs" not in seen(app) and app.typing)
    assert [m["id"] for m in fake.of("unshow")] == ["p1"]
    fake.block(
        **{**table(JOBS, id="p1", pane="jobs.csv"), "closed": True}
    )  # it has changed, and stays closed
    fake.block(kind="say", md="**5** of 9", id="p2", pane="progress")
    await settle(pilot)
    assert [*app.pane.tiles] == ["p2"]
    app.run_command("/show jobs.csv")
    await until(lambda: "4 rows" in seen(app))
    for id in ("p1", "p2"):
        fake.block(kind="", id=id, pane="x", state="gone")
    await until(lambda: [*app.pane.tiles] == ["p1"])  # the open one, until you leave it
    await pilot.press("escape")
    await until(lambda: not app.pane.tiles and app.typing)
    assert not app.query_one("#pane").display and not app.told


async def test_a_click_on_its_cross_closes_a_tile_and_you_write_on(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="p1.csv"))
    await into(app, pilot, "p1")
    await pilot.press("tab", "h", "i")
    writing = app.focused
    await pilot.click(app.pane.tiles["p1"].head)  # beside it you go into the tile
    assert app.focused is app.pane.tiles["p1"]
    await pilot.press("tab")
    await pilot.click(app.pane.tiles["p1"].shut)
    await until(lambda: "p1.csv" not in seen(app))
    assert [m["id"] for m in fake.of("unshow")] == ["p1"]
    await pilot.press("!")
    assert app.focused is writing and writing.text == "hi!"


async def test_a_table_is_sorted_and_searched_as_you_had_it(ui):  # noqa: F811
    """Also when it gets another column, and in the next lane."""
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await into(app, pilot, "p1")
    await pilot.press("right", "shift+down", *"/train")
    await until(lambda: (fake.of("stand") or [{"stand": {}}])[-1]["stand"].get("search") == "train")
    stand = fake.of("stand")[-1]["stand"]
    fake.block(**{**table([[0.5, *r] for r in JOBS], id="p1", pane="jobs"), "columns": ["acc", "job", "n"]})
    await until(lambda: len(app.focused.table.columns) == 3)
    assert [r[1] for r in app.focused.table.rows] == ["train-2", "train"] and app.focused.table.column == 2
    fake.block(**table(JOBS, id="p2", pane="again"), stand=stand)  # as the next lane gets it
    await until(lambda: "p2" in app.pane.tiles)
    assert [r[0] for r in app.pane.tiles["p2"].table.rows] == ["train-2", "train"]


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
    sup.close_pane(s, f"{s.ids}-pane-shut"), sup.close_pane(s, f"{s.ids}-pane-file")
    sup.keep_stand(s, f"{s.ids}-pane-open", {"search": "x"})
    (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 2}\n')
    await until(lambda: s.blocks[f"{s.ids}-pane-file"]["rows"] == [[1], [2]], 15)
    assert panes(s) == {"open", "job"}  # that its file grows is no reason to open it
    await sup.close()
    sup = await start({"main": more})
    s = sup.sessions[sup.reopen()]
    assert panes(s) == {"open"}
    sup.steer(s, "again")
    await until(lambda: s.blocks[f"{s.ids}-pane-open"]["rows"] == [[2]] and s.status == "idle", 15)
    assert panes(s) == {"open"} and s.blocks[f"{s.ids}-pane-open"]["stand"] == {
        "search": "x"
    }  # as you had it
    sup.steer(s, "and now")
    await until(lambda: panes(s) == {"open", "shut", "file"}, 15)  # the agent shows it


async def test_what_you_have_closed_follows_its_file_again(start):  # noqa: F811
    """With /show and its name, or that of its file: then it is the chart that it was."""
    show = "open('r.jsonl', 'w').write('{\"n\": 1}\\n')\nfor name in 'loss', 'r.jsonl': show('r.jsonl', name, y='n')"
    sup = await start({"main": [{"python": show}, "ok"]})
    s = sup.new()
    ids = [f"{s.ids}-pane-loss", f"{s.ids}-pane-r.jsonl"]
    sup.steer(s, "go")
    kinds = lambda s: [
        s.blocks.get(id, {}).get("kind") for id in ids if not s.blocks.get(id, {}).get("closed")
    ]
    await until(lambda: kinds(s) == ["chart"] * 2 and s.status == "idle", 15)
    for id in ids:
        sup.close_pane(s, id)
    await sup.close()
    sup = await start({})
    s = sup.sessions[sup.reopen()]
    assert kinds(s) == []
    # the question whether to fetch tgk was answered before, else it covers the pane
    (sup.root.parent / "home/tgk").mkdir(parents=True)
    (sup.root.parent / f"home/tgk/asked-{_tg.VERSION}").touch()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/show loss")
        await until(lambda: app.pane.large)
        (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 7}\n')
        await until(lambda: "n 7" in seen(app), 15)
        await pilot.press("escape")
        await say(app, pilot, "/show r.jsonl")
        await until(lambda: kinds(s) == ["chart"] * 2, 15)
        assert not [b for b in s.blocks.values() if b.get("level") == "error"]


def test_a_long_table_says_whether_its_rows_are_new(tmp_path):
    t = {"columns": ["n"], "total": 60, "rows": [[i] for i in range(60)]}
    one, same = tables.save(t, tmp_path / "x.json"), tables.save(t, tmp_path / "x.json")
    other = tables.save({**t, "rows": [*t["rows"][:-1], [0]]}, tmp_path / "x.json")
    assert one == same and one["rows"] == other["rows"] and one != other


async def test_a_table_of_the_conversation(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="user", text="the question", id="u1", state="done")
    fake.block(**table([[f"job {i}", i] for i in range(500)], title="jobs.csv", id="t1"))
    await until(lambda: "488 more rows" in seen(app))
    line = next(x for x in seen(app).splitlines() if "job 11" in x)
    assert re.search(r"job 11 +11\s*$", line) and "job 12 " not in seen(app)
    await pilot.press("tab", "enter", "end")
    await until(lambda: "job 499" in seen(app) and "the question" not in seen(app))
    await pilot.press("escape")
    await until(lambda: "488 more rows" in seen(app) and not app.pane.tiles)
    await settle(pilot)
    assert app.here().data["id"] == "t1"  # back where you opened it
    await pilot.press("enter")
    await until(lambda: "the question" not in seen(app))
    await app.visit(app.blocks[app.current]["u1"], top=True)  # as from the history
    await until(lambda: "the question" in seen(app) and not app.pane.tiles)


async def test_all_rows_come_in_a_file(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    d = fake.root / ".lane/s/main/tables"
    d.mkdir(parents=True)
    rows = [[f"job {i}", i] for i in range(9000)]
    (d / "x.json").write_text(json.dumps(rows))
    b = {**table(rows[:30], id="p1", pane="jobs"), "total": 9000, "all": "../tables/x.json", "stamp": 1}
    fake.block(**b)
    await into(app, pilot, "p1")
    await until(lambda: "9,000 rows" in seen(app) and len(app.pane.tiles["p1"].table.all) == 9000)
    await pilot.press(*"/job 8999")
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
    await into(app, pilot, "p1")
    await until(lambda: "━ loss 0" in seen(app) and "━ acc 100" in seen(app) and "run 7" in seen(app))
    assert dots(seen(app)) > 50 and not app.told
    # as an older lane wrote them; the value of each can be read, however long its name is
    old = {"kind": "curves", "id": "p1", "pane": "run 7", "x": "ステップ", "ends": None, "md": ""}
    for name in "\x1b[31m学習率-実験-{}", "a very long name of a run with lr=0.002 and warmup {} eval_loss":
        lines = [{"name": name.format(i), "points": [[0, 1], [1, i + 0.1234]]} for i in range(12)]
        fake.block(**old, lines=[*lines, {"name": "b", "points": [], "nan": 0}], more=3)
        ends = [rf"{re.escape(name.format(i)[-3:])} {i}\.1" for i in range(1, 12)]
        await until(lambda ends=ends: all(re.search(x, seen(app)) for x in ends))
        assert "nan from 0" in seen(app) and "… 3 more" in seen(app) and "\x1b" not in seen(app)
    assert not app.told


@pytest.mark.parametrize("size", [(80, 24), (40, 12)])
async def test_a_tile_in_a_small_window(ui, size):  # noqa: F811
    """The end of a log and all of a curve: it takes all of the room and no more."""
    fake, app, pilot = await ui(size=size)
    lines = "\n".join(f"line {i}" for i in range(100))
    fake.block(kind="say", md=f"```\n{lines}\n```", end=True, id="p1", pane="log")
    fake.block(id="p2", pane="run", **curves(log(50), "loss"))
    await into(app, pilot, "p1")
    await until(lambda: "line 99" in seen(app))
    await into(app, pilot, "p2")
    await until(lambda: "└0" in seen(app))
    body = app.pane.tiles["p2"].body
    assert not body.max_scroll_y and body.size.height > size[1] * 0.4 and not app.base.max_scroll_y
    assert "└0" in seen(app).splitlines()[body.region.bottom - 1]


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
    app.log_view.scroll_home(animate=False)
    await until(lambda: re.search(r"0\.1234 +1\.123 +2\.123", seen(app)))  # no number is broken
    assert "col0" in seen(app) and "col25" not in seen(app)
    await into(app, pilot, "p1")
    app.pane.tiles["p1"].full.styles.max_height = 0  # all of the row has each column
    await pilot.press("left", "shift+down")  # from the first to the last
    await until(lambda: "col29↓" in seen(app) and "col0 " not in seen(app).split("wide")[1])
    assert round(app.focused.table.rows[0][29], 4) == 48.1234
    await pilot.press("right")
    await until(lambda: "col0 " in seen(app).split("wide")[1])
    assert not app.told


async def test_cells(ui):  # noqa: F811
    """Long ones, wide ones, orders to the terminal, and numbers as they were written: those of a CSV file that would lose something, such as 3.10, are
    sorted as such; what has no value comes last."""
    fake, app, pilot = await ui(size=(130, 40))
    costs = [["a", "12.50"], ["b", ""], ["c\nc", "9.10"], ["d", "nan"], ["e", "100"], ["日本語", "2.40"]]
    costs += [["\x1b]0;title\x07\x1b[31mred", "0.5"], ["n" * 3000, 12345.0]]
    fake.block(**table(costs, id="p1", pane="costs", trouble="the file is gone"))
    fake.block(**table([["x" * 3000, 1]], id="t1"))
    await until(lambda: "xxx" in seen(app))
    assert seen(app).count("x" * 20) < 20  # not all of a long text
    await into(app, pilot, "p1")
    assert "costs  the file is gone  8 rows" in seen(app) and seen(app).count("n" * 20) < 20
    assert "red" in seen(app) and not any(c in seen(app) for c in "\x1b\x07")
    row = lambda name: next(x.split("│")[-1] for x in seen(app).splitlines() if name in x)
    assert "12,345" in row("nnn") and "12.50" in seen(app)
    assert row("日本語").rstrip().endswith(" 2.40")
    assert "9.10" in row("c c")
    await pilot.press("right", "shift+down")
    assert [x[:3] for x in first(app)] == ["nnn", "e", "a", "c\nc", "日本語", costs[6][0][:3], "b", "d"]
    assert not app.told
    fake.block(**table(JOBS, id="p1", pane="costs", damaged=1))
    await until(lambda: "costs  without 1 damaged line  4 rows" in seen(app))


async def test_a_tile_stays_open_whatever_becomes_of_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="the conversation", state="done")
    for id in ("p1", "p2"):
        fake.block(**table(JOBS, id=id, pane=id))
    await into(app, pilot, "p2")
    broken = {"kind": "notice", "text": "it is broken", "level": "error"}
    for b, text in (broken, "it is broken"), (table(JOBS), "train-2"):
        fake.block(**b, id="p2", pane="p2")
        await until(lambda t=text: t in seen(app))
        await settle(pilot)
        assert "the conversation" not in seen(app) and app.focused.b["id"] == "p2"


async def test_a_tile_leaves_you_where_you_were(ui):  # noqa: F811
    """In the conversation, whether you go back or close it."""
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="text", md="\n\n".join(f"line {i}." for i in range(200)), state="done")
    fake.block(**table([[f"job{k}", k] for k in range(30)], id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles and "line 199." in seen(app))
    await settle(pilot)
    app.log_view.scroll_to(y=100, animate=False)
    await until(lambda: "line 60." in seen(app))
    for key in "escape", "delete":
        await into(app, pilot, "p1")
        assert "line 60." not in seen(app)
        await pilot.press(key)
        await until(lambda: "line 60." in seen(app) and "job0" not in seen(app))
        assert app.log_view.scroll_y == 100 and app.typing
    assert not app.pane.tiles and len(fake.of("unshow")) == 1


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


async def test_a_fork_and_the_next_lane_have_the_same_pane(start):  # noqa: F811
    names = ["t1", "t2", "t3", "t4", "p", "file"]
    show = (
        "show([{'n': i} for i in range(500)])\n"
        "for x in ('t1', 't2', 't3', 't4', 'gone'): show('hi', x)\n"
        "show([{'n': -i} for i in range(500)], 'p'); open('r.jsonl', 'w').write('{\"n\": 1}\\n')\n"
        "show('r.jsonl', 'file'); show('again', 't2'); show(None, 'gone')"
    )
    sup = await start({"main": [{"python": show}, "ok"]})
    s = sup.new()
    sup.steer(s, "go")
    tiles = lambda s: {b["pane"]: b for b in s.blocks.values() if "pane" in b}
    rows = lambda s, name: tiles(s).get(name, {}).get("rows")
    last = lambda s, b: json.loads((s.dir / "tables" / b["all"]).read_text())[499]
    await until(lambda: s.status == "idle" and [*tiles(s)] == names and rows(s, "file") == [[1]], 15)
    a, _ = await sup.fork("main")
    assert [*tiles(a)] == names and tiles(a)["p"]["id"] == f"{a.ids}-pane-p"
    [beside] = [b for b in a.blocks.values() if b["kind"] == "table" and "pane" not in b]
    assert (last(a, beside), last(a, tiles(a)["p"])) == ([499], [-499])
    (sup.root / "r.jsonl").write_text('{"n": 1}\n{"n": 2}\n')  # both go on following it
    await until(lambda: rows(s, "file") == rows(a, "file") == [[1], [2]], 15)
    await sup.close()
    sup = await start({})
    s = sup.sessions[sup.reopen()]
    assert [*tiles(s)] == names and last(s, tiles(s)["p"]) == [-499] and rows(s, "file") == [[1], [2]]
    (sup.root / "r.jsonl").write_text('{"n": 3}\n')
    await until(lambda: rows(s, "file") == [[3]], 15)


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
    """The keys stay in the tile in which you are."""
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p3", pane="jobs"))
    await into(app, pilot, "p3")
    tile = app.focused
    for width, key in (90, "/-"), (130, "2"):
        await pilot.resize_terminal(width, 40)
        await until(lambda w=width: app.size.width == w and "train-2" in seen(app))
        await settle(pilot)
        await pilot.press(*key)
        await until(lambda: "1 of 4 rows" in seen(app))
        assert app.focused is tile
    assert tile.find.words == "-2"


async def test_a_log_grows_while_you_read_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**growing(1000))
    await into(app, pilot, "p1")
    await until(lambda: "step 999" in seen(app))
    await pilot.press(*"/99")
    await until(lambda: "11 of them" in seen(app) and "step 899" in seen(app) and "step 998" in seen(app))
    assert "step 898" not in seen(app)
    await pilot.press("escape")
    await until(lambda: "step 998" in seen(app) and "step 989" in seen(app) and "/99" not in seen(app))
    await pilot.press("home")
    await settle(pilot)
    fake.block(**growing(1001))
    await settle(pilot, 5)
    assert "step 805" in seen(app) and "step 1000" not in seen(app)
    fake.block(**growing(1500))  # none of these lines is among the last ones any more
    await until(lambda: "new lines below" in seen(app))
    await settle(pilot)
    assert "step 805" in seen(app) and "the last 200 lines" in seen(app)
    await pilot.press("y")
    assert app.clipboard.startswith("step 80") and app.clipboard.endswith("\nstep 999")  # what you read
    await pilot.press("end")
    await until(lambda: "step 1499" in seen(app) and "new lines below" not in seen(app))
    fake.block(**growing(1502))
    await until(lambda: "step 1501" in seen(app))
    await pilot.press("y")
    assert app.clipboard.startswith("step 1302\n") and app.clipboard.endswith("\nstep 1501")
    fake.sessions["main"]["alive"] = False
    fake.status("main", "idle")
    await until(lambda: "no longer followed: main does not run" in seen(app))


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
    await pilot.press("ctrl+down")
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


async def test_a_question_while_a_tile_is_large(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    await pilot.press("ctrl+down")
    fake.ask("q1", "Delete the old table?", ["yes", "no"])
    tile = app.focused
    for width in 130, 90:
        await pilot.resize_terminal(width, 40)
        await until(lambda w=width: app.size.width == w and "Delete the old table?" in seen(app))
        await settle(pilot)
        # nothing of the conversation is above it
        assert tile.region.height > 30 and seen(app).startswith(" jobs")
    await pilot.press("tab", "1", "enter")  # you answer without leaving it
    await until(lambda: fake.of("answer"))


async def test_you_find_the_pane_as_you_left_it(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 24))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.send("session", session=fake.sessions["kid"])
    fake.block(kind="text", md="the conversation", state="done")
    for i in range(4):
        fake.block(**table([*JOBS, [f"mine {i}", 7]], id=f"p{i}", pane=f"tile {i}"))
    await until(lambda: len(app.pane.tiles) == 4 and "kid" in app.sessions)
    await into(app, pilot, "p0")
    await pilot.press("right", "shift+down", *"/ain", "tab")
    app.run_command("/agents kid")
    await until(lambda: app.current == "kid" and "tile" not in seen(app))
    fake.block("kid", **table([["other", 1]], id="k1", pane="of kid"))
    await until(lambda: "of kid" in seen(app))
    fake.block(**table([*JOBS, ["main", 50]], id="p0", pane="tile 0"))
    await pilot.press("left")
    await until(lambda: app.current == "main" and "3 of 5 rows  /ain" in seen(app))
    await settle(pilot)
    assert app.typing and "the conversation" not in seen(app) and "of kid" not in seen(app)
    await pilot.press("ctrl+down")
    assert first(app) == ["train-2", "main", "train"] and "esc all rows" in seen(app)
    await pilot.press("escape", "escape")
    await settle(pilot)
    assert "the conversation" in seen(app) and app.typing


async def test_a_log_is_at_its_end_when_you_come_back_and_in_any_window(ui, monkeypatch):  # noqa: F811
    """And then nothing in the pane goes to and fro, nor is it laid out again and again."""
    fake, app, pilot = await ui(size=(100, 34))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.send("session", session=fake.sessions["kid"])
    fake.block(id="p4", pane="loss", **curves(log(50), "loss"))
    fake.block(**growing(1000))
    fake.block(**table(JOBS, id="p2", pane="models"))
    await until(lambda: len(app.pane.tiles) == 3 and "kid" in app.sessions)
    await into(app, pilot, "p1")
    laid, real = [], Screen._refresh_layout
    monkeypatch.setattr(
        Screen, "_refresh_layout", lambda self, *a, **kw: laid.append(1) or real(self, *a, **kw)
    )
    for size in (120, 34), (90, 34), (100, 42):
        await pilot.resize_terminal(*size)
        await until(lambda s=size: app.size == s)
        for name in "kid", "main":
            await app.show_session(name)
            await settle(pilot, 3)
        await until(lambda: "step 999" in seen(app))
        drawn = [t.size for t in app.pane.tiles.values()]
        laid.clear()
        app.pane.share()  # as after each change
        await settle(pilot, 2)
        assert [t.size for t in app.pane.tiles.values()] == drawn, size
        assert not laid[2:], size  # at most what the panels need, which are asked once a second


async def test_a_damaged_table_does_not_end_the_interface(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(kind="table", columns=["a", "b"], rows=[[1]], total=1, id="p1", pane="jobs")
    fake.block(kind="say", md="**3** of 9", id="p2", pane="progress")
    await until(lambda: "progress" in seen(app) and app.told)
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await into(app, pilot, "p1")
    assert "4 rows" in seen(app)


async def test_your_place_in_a_tile_is_yours(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(130, 40))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    text = [f"line {i}." for i in range(100)]
    fake.block(kind="say", id="p2", pane="notes", md="\n\n".join(text), state="done")
    await into(app, pilot, "p1")
    await pilot.press("down")
    fake.block(
        **table([["new", 1], ["copy", 21], ["train", 4], ["eval", None]], id="p1", pane="jobs")
    )  # it stands elsewhere, and its number is another one
    await until(lambda: "4 rows" in seen(app) and "21" in seen(app))
    assert app.focused.table.row == ["copy", 21]
    await into(app, pilot, "p2")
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


async def test_nothing_moves_by_itself(ui):  # noqa: F811
    """What is shown or changes only says so in its line; ctrl+down opens what was shown, or where you were, last."""
    fake, app, pilot = await ui(size=(130, 24))
    show = lambda i, n=0, **kw: fake.block(
        kind="say", id=f"p{i}", pane=f"tile {i}", md=f"text {i} {n}", state="done", **kw
    )
    for i in range(4):
        show(i, closed=False)
    await until(lambda: len(app.pane.tiles) == 4)
    assert app.typing
    await pilot.press("ctrl+down")
    await until(lambda: "text 3 0" in seen(app))
    show(0, 1)  # something in it has changed
    show(1, 1, closed=False)
    await settle(pilot, 5)
    assert app.focused.b["id"] == "p3" and "text 3 0" in seen(app) and app.pane.new == {"p0", "p1", "p2"}
    await pilot.press("escape", "ctrl+down")
    await until(lambda: "text 3 0" in seen(app))  # where you were
    await pilot.press("escape")
    show(1, 2, closed=False)
    await until(lambda: app.pane.tiles["p1"].b["md"] == "text 1 2")
    await pilot.press("ctrl+down")
    await until(lambda: "text 1 2" in seen(app))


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
    s, now = sup.new(), lambda: s.blocks[f"{s.ids}-pane-n"]
    for text in ("go", "another cell"):  # which changes nothing about it
        sup.steer(s, text)
        await until(
            lambda: (
                f"{s.ids}-pane-n" in s.blocks
                and s.status == "idle"
                and list(texts(s)).count("ok") == 1 + (text != "go")
            ),
            15,
        )
        sup.close_pane(s, f"{s.ids}-pane-n")
        was = now()["rows"][0][0]
        await until(lambda n=was: now()["rows"][0][0] > n + 5, 15)
        assert now()["closed"]
    sup.steer(s, "show it")
    await until(lambda: not now().get("closed"), 15)


def test_stacks_lie_on_each_other_and_a_band_is_no_curve():
    """As ECharts draws them: a band is a line that nobody sees and the height above it."""
    unseen = {"type": "line", "stack": "ci", "lineStyle": {"opacity": 0}}
    option = {
        "xAxis": {"type": "category", "data": ["a", "b"]},
        "yAxis": {},
        "series": [
            {**unseen, "name": "low", "areaStyle": {"opacity": 0}, "data": [70, 60]},
            {**unseen, "name": "95% CI", "areaStyle": {"opacity": 0.2}, "data": [16, 20]},
            {"type": "line", "name": "ours", "data": [78, 70]},
            {"type": "line", "name": "cpu", "stack": "use", "areaStyle": {}, "data": [1, 2]},
            {"type": "line", "name": "io", "stack": "use", "areaStyle": {}, "data": [10, 20]},
        ],
    }
    [f] = frames({"option": option})
    assert {x["name"]: x["points"] for x in f["lines"]} == {
        "ours": [(0, 78), (1, 70)],
        "cpu": [(0, 1), (1, 2)],
        "io": [(0, 11), (1, 22)],
    }
    assert f["bands"] == ["95% CI"]
