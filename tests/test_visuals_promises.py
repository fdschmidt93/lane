"""What agents, conversations on the disk and other programs count on. A change that fails here breaks something that is written down in docs/internals.md, "Charts and pages": then a block needs another
kind or field, and the old one goes on working. tests/visuals.jsonl is a conversation as lane wrote it with tgk 0.2.0; rows are only ever added to it."""

import copy
import json
import random
import threading
from pathlib import Path

import pytest
from test_review_ui import seen, ui  # noqa: F401
from test_supervisor import until
from test_visuals import _dress, drawn, state  # noqa: F401

from lane.live import charts, tables

BLOCKS = [json.loads(x) for x in Path(__file__).with_name("visuals.jsonl").read_text().splitlines()]


def within(small, large, at=""):
    """The places of `small` that `large` has not in the same way; a list of one and that one are the same to ECharts."""
    if isinstance(small, dict):
        large = large[0] if isinstance(large, list) and len(large) == 1 else large
        return [
            w
            for k, v in small.items()
            for w in (
                within(v, large[k], f"{at}.{k}") if isinstance(large, dict) and k in large else [f"{at}.{k}"]
            )
        ]
    if isinstance(small, list) and isinstance(large, list) and len(small) == len(large):
        return [
            w for i, (a, b) in enumerate(zip(small, large, strict=True)) for w in within(a, b, f"{at}[{i}]")
        ]
    return [] if small == large else [at]


OPTIONS = [
    {
        "series": [
            {
                "type": "sankey",
                "data": [{"name": "a"}, {"name": "b"}],
                "links": [{"source": "a", "target": "b", "value": 1}],
                "nodeGap": 3,
            }
        ]
    },
    {
        "series": {"type": "pie", "radius": ["40%", "70%"], "data": [{"name": "a", "value": 1}]},
        "legend": {"show": False},
    },
    {
        "series": [{"type": "something new", "with": {"what": ["nobody", "knows"]}}],
        "another": {"thing": 1},
        "tooltip": {"show": False},
    },
    {
        "xAxis": {"type": "time", "min": 3},
        "yAxis": [{"type": "log"}, {"position": "right"}],
        "grid": {"left": 99},
        "color": ["red"],
        "dataZoom": [],
        "series": [
            {"type": "line", "data": [[1, 2], [3, 4]], "sampling": "lttb", "showSymbol": True},
            {"type": "bar", "yAxisIndex": 1, "data": [[1, 5]], "markLine": {"data": [{"yAxis": 3}]}},
        ],
    },
    {
        "dataset": {"source": [["day", "n"], ["mo", 1], ["tu", 2]]},
        "xAxis": {"type": "category"},
        "yAxis": {},
        "series": [{"type": "bar"}],
    },
]


def test_what_an_option_says_reaches_echarts_as_it_is():
    """lane adds what is not there, and reads `source`, `by` and `bins`. All else is between the agent and ECharts."""
    for option in OPTIONS:
        given = json.loads(json.dumps(option))
        assert charts.is_option(option)
        out = _dress.dressed(charts.filled(option))
        assert not within(given, out) and option == given


def test_what_lane_adds_to_an_option(tmp_path):
    """A file or rows as the source, or some of them with their names; `by` in encode and a histogram; the names of files are those that show() was given."""
    rows = [{"run": r, "step": i, "loss": i * 2} for r in "ab" for i in range(3)]
    (tmp_path / "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    for source in "a.jsonl", rows:
        read = lambda s, source=source: charts.filled(
            {"dataset": {"source": source}, "xAxis": {}, "yAxis": {}, "series": [s]}, tmp_path
        )["series"]
        assert [
            (s["type"], s["name"], s["data"])
            for s in read({"type": "line", "encode": {"x": "step", "y": "loss", "by": "run"}})
        ] == [("line", r, [[0, 0], [1, 2], [2, 4]]) for r in "ab"]
        assert [s["type"] for s in read({"type": "histogram", "encode": {"x": "loss"}, "bins": 2})] == ["bar"]
    both = charts.xy("line", {"one": "a.jsonl", "two": rows[:3]}, "loss")
    assert charts.files(both) == ["a.jsonl"]
    assert [(s["name"], s["data"][-1]) for s in charts.filled(both, tmp_path)["series"]] == [
        ("one", [2, 4]),
        ("two", [2, 4]),
    ]


@pytest.mark.parametrize("tgk", [True, False])
async def test_a_block_of_then_is_drawn_and_answers_now(drawn, ui, tgk):  # noqa: F811
    """With tgk and without. What look(), state() and save() get has the fields that skills/visuals names, and only these."""
    fake, app, pilot = await (drawn() if tgk else ui(size=(120, 40)))
    if not tgk:
        (app.home / "s/main").mkdir(parents=True)
    app.confirms = False  # nor does this terminal say when it has a picture
    for i, b in enumerate(BLOCKS):
        fake.block(**{**b, "id": f"p{i}", "pane": f"v{i}"})
        await until(lambda i=i: f"p{i}" in app.pinned.get("main", {}))
        await until(lambda i=i: f"v{i} " in seen(app))
        app.run_command(f"/visual look {i} v{i}")
        await until(lambda i=i: state(fake).get("rid") == str(i), 15)
        got = state(fake)
        assert "error" not in got and set(got) <= {"rid", "state", "used", "width", "picture"}, b
        s = got["state"]
        if b["kind"] == "page":
            assert s["url"] == (b.get("url") or b.get("file") or b["path"]) and set(s) <= {
                "url",
                "title",
                "console",
            }
        else:
            assert set(s) <= {"x", "zoomed", "pointer", "hidden", "text"} and s["text"].split("\n")[
                0
            ].endswith("chart")
            assert ("x" in s) == ("zoomed" in s) and s.get("zoomed") in (False, None)
        assert ("picture" in got) == tgk
        fake.block(id=f"p{i}", pane=f"v{i}", kind="", state="gone")
        await until(lambda i=i: f"p{i}" not in app.pinned.get("main", {}))


def test_of_several_windows_the_one_that_you_were_in_last_answers(lane):
    """And without one the agent is told."""
    s = lane()
    assert "told: no window shows this conversation" in s.py(
        """
import queue, visuals
from types import SimpleNamespace
from visuals import look, state
class Soon(queue.Queue):
    def get(self, timeout): return super().get(timeout=timeout / 10)  # it waits 6 seconds
visuals.queue = SimpleNamespace(SimpleQueue=Soon, Empty=queue.Empty)
try: look("x")
except LookupError as e: print("told:", e)
visuals.queue = queue
"""
    )
    asked = lambda: [m["command"] for m in s.sent if m["op"] == "ui.do"]
    before = len(asked())

    def windows():
        s.wait_for(lambda: len(asked()) > before)
        rid = asked()[-1].split()[2]
        for fields in (
            {"state": {"x": [0, 9]}, "used": 5},
            {"state": {"x": [3, 4]}, "used": 7},
            {"error": "nothing on the screen is called 'loss'"},
        ):
            s.wire.send("event", event="ui.visual", fields={"rid": rid, **fields})

    threading.Thread(target=windows, daemon=True).start()
    assert "[3, 4]" in s.py("print(state('loss'))")


@pytest.mark.parametrize("kind", ["jsonl", "csv"])
@pytest.mark.parametrize("seed", range(2))
def test_a_log_that_grows_is_read_on_as_if_it_was_read_whole(tmp_path: Path, kind: str, seed: int) -> None:
    """In pieces that end anywhere, with damaged lines, steps that go back and a file that is written anew."""
    rnd, log, so_far = random.Random(seed), tmp_path / f"log.{kind}", {}
    option = charts.xy("line", str(log), x="step", y=["loss", "acc"], by="run", smooth=0.9)
    step, text = 0, "" if kind == "jsonl" else "step,loss,acc,run\n"

    def row() -> str:
        nonlocal step
        step = max(0, step - rnd.randrange(40)) if rnd.random() < 0.01 else step + 1
        r = {"step": step, "loss": rnd.choice([rnd.random(), "nan"]), "acc": rnd.random(), "run": "é\nb"}
        r["run"] = rnd.choice(["a", r["run"]])
        if kind == "csv":
            return f'{step},{r["loss"]},{r["acc"]},"{r["run"]}"\n'
        return "{broken\n" if rnd.random() < 0.02 else json.dumps(r, ensure_ascii=False) + "\n"

    text += "".join(row() for _ in range(300))
    for n in range(12):
        if n == 8:  # another run writes the same file
            step, text = 0, text[: len(text) // 3]
        text += "".join(row() for _ in range(rnd.choice([0, 1, 200])))
        whole = text[: len(text) - rnd.choice([0, 0, 9])].encode()
        log.write_bytes(whole[: len(whole) - rnd.choice([0, 1])])
        read = lambda so_far: charts.filled(copy.deepcopy(option), most=100, so_far=so_far)
        assert read(so_far) == read(None)


def test_of_a_log_that_grows_only_what_is_new_is_read(tmp_path: Path, monkeypatch) -> None:
    log, so_far, lines = tmp_path / "log.jsonl", {}, []
    log.write_text("".join(f'{{"step": {i}, "loss": {i}}}\n' for i in range(5000)))
    option = charts.xy("line", str(log), x="step", y="loss")
    charts.filled(option, so_far=so_far)
    with log.open("a") as f:
        f.write('{"step": 5000, "loss": 7}\n')
    was = tables.json.loads
    monkeypatch.setattr(tables.json, "loads", lambda x: lines.append(x) or was(x))
    assert charts.filled(option, so_far=so_far)["series"][0]["data"][-1] == [5000, 7]
    assert len(lines) < 5
