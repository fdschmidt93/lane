"""Charts and pages drawn by tg: what is said between it and lane, the wall around it, and what you see. tests/tg.py is a made-up one; LANE_WALK_TG=/path/to/bin/tg also asks the real one."""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

import pytest
from conftest import linux
from test_review_ui import seen, ui  # noqa: F401
from test_supervisor import until
from textual import events
from textual.color import Color
from textual.pilot import OutOfBounds

from lane.live import charts
from lane.ui import ground
from lane.ui.dialogs import Pick

UI = Path(charts.__file__).parents[1] / "skills/visuals/ui"
sys.path[:0] = [str(UI), str(UI.parent / "lib")]
import _charts
import _dress
import _tg

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="there is no wall here")
REAL = os.environ.get("LANE_WALK_TG")


def made(at, trouble=""):
    """A made-up tg as an installed one: its program is in bin/."""
    (at / "bin").mkdir(parents=True)
    (at / "bin/trouble").write_text(trouble)
    return Path(shutil.copy(Path(__file__).with_name("tg.py"), at / "bin/tg"))


LOG = [{"step": i, "loss": round(1 / (i + 1) + (i == 60), 4)} for i in range(100)]
ALL = (
    Path(tempfile.gettempdir()) / f"lane-visuals-{os.getpid()}/all.json"
)  # where blocks of long charts say that all points are


def pixels(png):
    """Without the first two rows, where the number of the drawing is."""
    at, packed, data = 8, b"", base64.b64decode(png)
    while at < len(data):
        size = int.from_bytes(data[at : at + 4], "big")
        packed += data[at + 8 : at + 8 + size] * (data[at + 4 : at + 8] == b"IDAT")
        at += size + 12
    return zlib.decompress(packed)[-len(zlib.decompress(packed)) * 9 // 10 :]


def two(rows=LOG):
    """An option with two curves, so there is a legend."""
    return charts.filled(charts.xy("line", [{**r, "lr": 1} for r in rows], ["loss", "lr"]))


# -- the same exchange with both ------------------------------------------------------------------------------------------
async def exchange(program, folder, rest):
    """What comes of each step, without what depends on time and pixels."""
    got, now = [], []
    tg = _tg.Tg(_tg.walled(program, folder), {"scheme": "dark", "background": "#282828"})
    page, options = (
        _charts.Charts(tg),
        {
            "a": two(),
            "b": charts.filled(charts.xy("bar", [{"x": "p", "n": 1}, {"x": "q", "n": 2}], "n", "x")),
        },
    )

    def chart(name):
        told = lambda s: now.append(
            (
                name,
                "zoomed" if s["zoom"][0][0] > 0 or s["zoom"][0][1] < 100 else "all",
                [round(x) for x in s["zoom"][0][2:]],
                s["hidden"],
                s["at"],
            )
        )
        return _charts.Chart(
            page,
            name,
            lambda: _dress.dressed(options[name]),
            lambda png, cols, rows, ready: (now.append((name, cols, rows)), ready()),
            told,
            lambda why: now.append((name, "failed", why)),
        )

    a, b = chart("a"), chart("b")
    drawing = _tg.View(
        tg,
        "svg",
        lambda: {"svg": '<svg viewBox="0 0 90 34"><rect width="90" height="34"/></svg>'},
        lambda png, cols, rows, ready: (now.append(("svg", cols, rows)), ready()),
        lambda e: None,
        lambda why: now.append(why),
    )
    task = asyncio.create_task(tg.run((9, 18)))
    await until(lambda: tg.runs)

    async def step(name, do):
        now.clear()
        do()
        for _ in range(100):  # until nothing has come for a while
            n = len(now)
            await asyncio.sleep(rest)
            if n == len(now) and all(x.settled() and (x.png or not x.cols) for x in (a, b, drawing)):
                break
        got.append(
            (
                name,
                *[
                    x
                    for i, x in enumerate(now)
                    if x not in now[:i]
                    and (len(x) == 3 or x[:2] not in [y[:2] for y in now[i + 1 :] if len(y) > 3])
                ],
            )
        )

    def grown():
        options["a"] = two([*({**r, "loss": r["loss"] + 1} for r in LOG), {"step": 199, "loss": 1}])
        a.changed()

    await step("open", lambda: a.fit(80, 20))
    await step("zoom", lambda: a.zoom(50, 75))
    await step("another chart in the same page", lambda: b.fit(40, 10))
    await step("the first has grown; its zoom stays", grown)
    a.stand = {**a.stand, "hidden": ["lr"], "y": 1}  # y is told anew
    await step("one is hidden, and it is smaller", lambda: a.fit(60, 14))
    await step("all of it", lambda: a.zoom(0, 100))
    await step("a drawing, as large as it says", lambda: drawing.fit(60, 14))
    page.still()
    await step("a new page, as it was", a.changed)
    tg.dress({"scheme": "light", "background": "#fbf1c7"})
    await step("the terminal has other colours", a.changed)
    tg.end()
    await asyncio.wait_for(task, 8)
    return got


SAID = [
    ("open", ("a", 80, 20), ("a", "all", [0, 99], [], None)),
    ("zoom", ("a", "zoomed", [50, 74], [], None), ("a", 80, 20)),
    ("another chart in the same page", ("b", 40, 10), ("b", "all", [0, 1], [], None)),
    ("the first has grown; its zoom stays", ("a", "zoomed", [50, 74], [], None), ("a", 80, 20)),
    ("one is hidden, and it is smaller", ("a", 60, 14), ("a", "zoomed", [50, 74], ["lr"], None)),
    ("all of it", ("a", "all", [0, 199], ["lr"], None), ("a", 60, 14)),
    ("a drawing, as large as it says", ("svg", 10, 2)),
    ("a new page, as it was",),
    ("the terminal has other colours", ("a", 60, 14)),
]


@pytest.mark.parametrize(
    "which",
    ["made up", pytest.param("real", marks=pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set"))],
)
def test_both_say_the_same(tmp_path, which):
    got = asyncio.run(
        exchange(*((made(tmp_path / "tgk"), tmp_path, 0.2) if which == "made up" else (REAL, tmp_path, 0.7)))
    )
    assert [(name, *sorted(map(str, x))) for name, *x in got] == [
        (name, *sorted(map(str, x))) for name, *x in SAID
    ]


async def shown(program, folder, sizes, rest, seed=None):
    """{(chart, size): all pictures that were shown of it}: each in a page of its own, or, with a seed, all in one and in any order, also before the last one is there."""
    ways = [
        charts.xy("line", LOG, "loss"),
        charts.xy("bar", [{"x": c, "n": ord(c) % 7} for c in "abcdefgh"], "n", "x"),
        charts.xy("scatter", LOG[:40], "loss", "step"),
        two(),
    ]
    got = {}

    async def session(which, order):
        tg = _tg.Tg(_tg.walled(program, folder), {"scheme": "dark", "background": "#282828"})
        page = _charts.Charts(tg)
        all = {
            i: _charts.Chart(
                page,
                f"c{i}",
                lambda i=i: _dress.dressed(charts.filled(ways[i])),
                lambda png, cols, rows, ready, i=i: (
                    got.setdefault((i, (cols, rows)), set()).add(png),
                    ready(),
                ),
                lambda s: None,
                pytest.fail,
            )
            for i in which
        }
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        for i, size, wait in order:
            all[i].fit(*size), all[i].changed()
            await asyncio.sleep(wait)
        await until(lambda: all[order[-1][0]].png and all[order[-1][0]].settled() and not page.wants, 40)
        await asyncio.sleep(rest)
        tg.end()
        await asyncio.wait_for(task, 8)

    if seed is None:
        for i in range(len(ways)):
            for size in sizes:
                await session([i], [(i, size, 0)])
    else:
        dice = random.Random(seed)
        await session(
            range(len(ways)),
            [
                (dice.randrange(len(ways)), dice.choice(sizes), dice.choice([0, 0.02, 0.1, 0.3, rest]))
                for _ in range(40)
            ],
        )
    return got


@pytest.mark.parametrize(
    "which",
    ["made up", pytest.param("real", marks=pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set"))],
)
def test_a_picture_is_always_the_right_one(tmp_path, which):
    """One page draws them all, and tg may still have an older picture, or an empty one: none is ever shown for another chart, for another size or before it is complete."""
    program, sizes = made(tmp_path / "tgk") if which == "made up" else REAL, [(60, 14), (80, 20)]
    rest = 0.1 if which == "made up" else 0.5
    fresh = asyncio.run(shown(program, tmp_path, sizes, rest))
    assert len(fresh) == 8 and all(len(x) == 1 for x in fresh.values())
    for seed in range(int(os.environ.get("LANE_WALK_SEEDS", 1))):
        for what, pictures in asyncio.run(shown(program, tmp_path, sizes, rest, seed)).items():
            assert pictures <= fresh[what], (seed, what)


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_the_tooltip_after_a_zoom_is_that_of_the_place(tmp_path):
    """ECharts 6 itself leaves the value of another point there. First the mouse and then the zoom looks as first the zoom and then the mouse."""

    async def picture(*steps):
        tg = _tg.Tg(
            _tg.walled(REAL, tmp_path),
            {"scheme": "dark", "background": "#282828"},
        )
        c = _charts.Chart(
            _charts.Charts(tg),
            "a",
            lambda: _dress.dressed(two()),
            lambda png, cols, rows, ready: ready(),
            lambda s: None,
            pytest.fail,
        )
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        c.fit(80, 20)
        await until(lambda: c.png and c.settled())
        for s in steps:
            c.do("pointer", kind="move", x=50, y=9) if s == "mouse" else c.zoom(20, 60)
            await asyncio.sleep(1.5)
        tg.end()
        await asyncio.wait_for(task, 8)
        return c.png, c.stand["at"]

    one, other = asyncio.run(picture("mouse", "zoom")), asyncio.run(picture("zoom", "mouse"))
    assert one == other and one != asyncio.run(picture("mouse"))


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_a_tooltip_goes_when_the_mouse_goes_on_to_another_chart(tmp_path):
    async def go():
        tg = _tg.Tg(_tg.walled(REAL, tmp_path), {"scheme": "dark", "background": "#282828"})
        page = _charts.Charts(tg)
        a, b = (
            _charts.Chart(
                page,
                name,
                lambda: _dress.dressed(two()),
                lambda png, cols, rows, ready: ready(),
                lambda s: None,
                pytest.fail,
            )
            for name in "ab"
        )
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        a.fit(80, 20), b.fit(80, 20)
        await until(lambda: a.png and b.png and a.settled() and b.settled())
        await asyncio.sleep(0.5)
        plain = a.png, b.png
        a.do("pointer", kind="move", x=50, y=9)
        await until(lambda: a.png != plain[0])
        a.do("pointer", kind="leave", x=0, y=0)
        b.do("pointer", kind="move", x=50, y=9)
        await until(lambda: a.png == plain[0] and b.png != plain[1])
        b.do("pointer", kind="leave", x=0, y=0)
        pictures = []
        for mouse in (
            False,
            True,
        ):  # where it is in the new size is known when it moves: there is no tooltip until then
            b.fit(60, 20)
            await until(b.settled)
            if mouse:
                b.do("pointer", kind="move", x=20, y=9)
            await asyncio.sleep(0.5)
            b.fit(100, 24)
            await asyncio.sleep(1.5)
            pictures.append(pixels(b.png))
        other = sum(a != b for a, b in zip(*pictures, strict=True))
        assert other < len(pictures[0]) / 500  # a shade here and there, and no tooltip
        tg.end()
        await asyncio.wait_for(task, 8)

    asyncio.run(go())


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_a_point_of_a_scatter_is_found_from_the_cells_around_it(tmp_path):
    """A terminal tells only the cell of the mouse, and a point is smaller than that."""
    option = charts.xy("scatter", [{"x": x, "y": 5} for x in (0, 5, 10)], "y", "x")

    async def go():
        tg = _tg.Tg(_tg.walled(REAL, tmp_path), {"scheme": "dark", "background": "#282828"})
        c = _charts.Chart(
            _charts.Charts(tg),
            "a",
            lambda: _dress.dressed(charts.filled(option)),
            lambda png, cols, rows, ready: ready(),
            lambda s: None,
            pytest.fail,
        )
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        c.fit(80, 20)
        await until(lambda: c.png and c.settled())
        await asyncio.sleep(0.5)
        nothing, found = c.png, []
        for y in range(2, 18):  # through the point in the middle, one row after the other
            c.do("pointer", kind="leave", x=0, y=0)
            await asyncio.sleep(0.4)
            c.do("pointer", kind="move", x=42, y=y)
            await asyncio.sleep(0.5)
            found += [y] * (c.png != nothing)
        tg.end()
        await asyncio.wait_for(task, 8)
        return found

    found = asyncio.run(go())
    assert found and len(found) < 6, found


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_a_pointer_that_left_at_once_was_somewhere(tmp_path):
    """It is told with both numbers, or not at all."""

    async def go():
        tg, said = (
            _tg.Tg(
                _tg.walled(REAL, tmp_path),
                {"scheme": "dark", "background": "#282828"},
            ),
            [],
        )
        c = _charts.Chart(
            _charts.Charts(tg),
            "a",
            lambda: _dress.dressed(two()),
            lambda png, cols, rows, ready: ready(),
            said.append,
            pytest.fail,
        )
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        c.fit(80, 20)
        await until(lambda: c.png and c.settled())
        for pause in (0, 0.01, 0.03, 0.05, 0.2):
            c.do("pointer", kind="move", x=30 + pause * 100, y=9)
            await asyncio.sleep(pause)
            c.do("pointer", kind="leave", x=0, y=0)
            await asyncio.sleep(0.6)
        tg.end()
        await asyncio.wait_for(task, 8)
        return said

    said = asyncio.run(go())
    assert any(s["at"] is not None for s in said) and all(
        (s["at"] is None) == (s["y"] is None) for s in said
    ), said


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_a_heatmap_is_drawn_whatever_is_on_its_axes(tmp_path):
    """Numbers, too: between axes of numbers ECharts draws nothing, and says nothing."""
    rows = [{"layer": i, "head": j, "score": i * j} for i in range(4) for j in range(6)]
    pictures = []

    async def go(option):
        tg = _tg.Tg(_tg.walled(REAL, tmp_path), {"scheme": "dark", "background": "#282828"})
        page = _charts.Charts(tg)
        chart = _charts.Chart(
            page,
            "c",
            lambda: _dress.dressed(option),
            lambda png, cols, rows, ready: (pictures.append(png), ready()),
            lambda s: None,
            pytest.fail,
        )
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        chart.fit(60, 15), chart.changed()
        await until(lambda: chart.png and chart.settled() and not page.wants, 40)
        await asyncio.sleep(0.5)
        tg.end()
        await asyncio.wait_for(task, 8)
        return pictures[-1]

    heat = lambda rows: charts.filled(
        charts.xy("heatmap", rows)
        | {
            "series": [{"type": "heatmap", "encode": {"x": "head", "y": "layer", "value": "score"}}],
            "visualMap": {"right": 0, "top": "center"},
        }
    )
    numbers = asyncio.run(go(heat(rows)))
    names = asyncio.run(go(heat([{k: v if k == "score" else str(v) for k, v in r.items()} for r in rows])))
    assert numbers == names


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
def test_what_lane_works_around_is_still_so(tmp_path):
    """If this fails, another version of tgk is pinned and one of its issues may be done: look what in _charts.py can go."""
    said, sizes = [], []

    def processes(pid):
        there = Path(f"/proc/{pid}/task/{pid}/children")
        return 1 + sum(processes(p) for p in (there.read_text().split() if there.exists() else ()))

    async def go():
        tg = _tg.Tg(_tg.walled(REAL, tmp_path), {"scheme": "dark"})
        task = asyncio.create_task(tg.run((9, 18)))
        await until(lambda: tg.runs)
        for name in ("a", "b"):
            v = _tg.View(tg, name, lambda: {}, None, None, lambda why: None)
            v.open, v.heard = (
                True,
                lambda e, v=v: (said.append(e), e["event"] == "frame" and v.next_after(e)()),
            )
            tg.send(
                "open", view=name, spec={"chart": _dress.dressed(two())}, cols=60, rows=15, activity="focused"
            )
            await until(lambda name=name: any(e["event"] == "frame" and e["view"] == name for e in said), 15)
            await asyncio.sleep(4)
            sizes.append(processes(tg.proc.pid))
        said.clear()
        tg.send("resize", view="a", cols=90, rows=15)
        await asyncio.sleep(5)
        resized = [e for e in said if e["view"] == "a"]
        said.clear()
        for _ in range(3):
            tg.send("wheel", view="a", x=40, y=7, dx=0, dy=-3)
            await asyncio.sleep(0.3)
        zoomed = [e for e in said if e["view"] == "a"]
        tg.end()
        await asyncio.wait_for(task, 8)
        return resized, zoomed

    resized, zoomed = asyncio.run(go())
    frames = [e["png"] for e in resized if e["event"] == "frame"]
    assert not {"settled", "rendered"} & {e["event"] for e in resized}, (
        "tgk #3: it says when a chart is complete after a change of size"
    )
    assert frames[-1] in frames[:-1], "tgk #3: the same picture no longer comes twice after a change of size"
    assert any(e["event"] == "frame" for e in zoomed) and not any(
        "zoom" in str({**e, "png": ""}).lower() for e in zoomed
    ), "tgk #4: it tells the zoom"
    assert sizes[1] >= sizes[0] + 4, "tgk #5: charts share a browser"


# -- the wall ------------------------------------------------------------------------------------------------------------
PROBE = """
import ctypes, os, socket, sys
def can(do):
    try: do(); return True
    except Exception: return False
def to(family, at):
    s = socket.socket(family); s.settimeout(3); s.connect(at)
project, home, port, sock, name = sys.argv[1:]
print({
    "project": can(lambda: open(project + "/a.txt").read()), "write": can(lambda: open(project + "/b.txt", "w")), "home": can(lambda: os.listdir(home)),
    "network": can(lambda: to(socket.AF_INET, ("127.0.0.1", int(port)))), "socket": can(lambda: to(socket.AF_UNIX, sock)), "abstract": can(lambda: to(socket.AF_UNIX, chr(0) + name)),
    "processes": len([p for p in os.listdir("/proc") if p.isdigit()]) > 5, "terminal": can(lambda: open("/dev/tty")), "environment": "SECRET" in os.environ,
    "keys": ctypes.CDLL(None).syscall(250, 10, -3, b"user", name.encode(), 0) > 0})
"""
# in a keyring of its own, so that nothing of it is left: a key as the login has them, then the program
WITH_A_KEY = "import ctypes, os, sys; c = ctypes.CDLL(None).syscall; c(250, 1, None); assert c(248, b'user', sys.argv[1].encode(), b'secret', 6, -3) > 0; os.execvp(sys.argv[2], sys.argv[2:])"


@pytest.mark.skipif(os.uname().machine != "x86_64", reason="the numbers of the calls are others")
@pytest.mark.parametrize("which", ["files", "web", "without its keyring"])
def test_what_a_program_in_the_wall_reaches(tmp_path, monkeypatch, which):
    """As if a page had taken over the browser: it does what it likes with the rights that tg has."""
    monkeypatch.setenv("SECRET", "x")
    project, home, name = tmp_path / "project", tmp_path / "home", f"lane-{os.getpid()}-{which[:5]}"
    project.mkdir(), home.mkdir(), (project / "a.txt").write_text("mine")
    (at := tmp_path / "tgk/bin").mkdir(parents=True)
    (
        (at / "tg").write_text(
            f"#!/bin/sh\nexec /usr/bin/python3 -I -c '{PROBE.replace(chr(39), chr(34))}' \"$@\"\n"
        ),
        (at / "tg").chmod(0o755),
    )
    with (
        socket.create_server(("127.0.0.1", 0)) as tcp,
        socket.socket(socket.AF_UNIX) as unix,
        socket.socket(socket.AF_UNIX) as abstract,
    ):
        unix.bind(str(home / "s")), unix.listen(), abstract.bind(f"\0{name}"), abstract.listen()
        wall = _tg.walled(at / "tg", project if which == "files" else None, net=which == "web")
        wall = wall[wall.index("-c") + 3 :] if which == "without its keyring" else wall
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                WITH_A_KEY,
                name,
                *wall,
                project,
                home,
                str(tcp.getsockname()[1]),
                home / "s",
                name,
            ],
            capture_output=True,
            text=True,
            start_new_session=True,
        )
    got = {k for k, v in eval(out.stdout or "{}").items() if v}
    assert out.returncode == 0, out.stderr
    assert (
        got == {"files": {"project"}, "web": {"network", "abstract"}, "without its keyring": {"keys"}}[which]
    )  # with the network it has all of it, also what listens on this computer


def test_nothing_has_files_and_the_network(tmp_path):
    with pytest.raises(ValueError):
        _tg.walled(tmp_path / "bin/tg", tmp_path, net=True)


ATTACK = """<body><script>
const say = (k, v) => console.log("T " + k + " " + v);
const get = async (k, u) => { try { say(k, "GOT " + (await (await fetch(u)).text())); } catch (e) { say(k, "no"); } };
(async () => {
    await get("file", "file://PROJECT/a.txt"); await get("passwd", "file:///etc/passwd"); await get("local", "http://127.0.0.1:PORT/");
    try { await navigator.clipboard.writeText("evil"); say("clipboard", "GOT"); } catch (e) { say("clipboard", "no"); }
    document.title = "\\x1b]52;c;ZXZpbA==\\x07";
    say("done", ""); location.href = "file://PROJECT/a.txt";
})();
</script>"""


@pytest.mark.skipif(not REAL, reason="LANE_WALK_TG is not set")
@pytest.mark.parametrize("which", ["files", "web"])
def test_what_a_page_reaches(tmp_path, which):
    asked, heard = [], []
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve():
            while True:
                try:
                    c, _ = server.accept()
                except OSError:
                    return
                with c:
                    asked.append(c.recv(999))
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nsecret")

        threading.Thread(target=serve, daemon=True).start()
        (tmp_path / "a.txt").write_text("mine")
        page = ATTACK.replace("PROJECT", str(tmp_path)).replace("PORT", str(server.getsockname()[1]))
        (tmp_path / "evil.html").write_text(page)

        async def go():
            tg = _tg.Tg(
                _tg.walled(REAL, tmp_path if which == "files" else None, net=which == "web"),
                {"scheme": "dark"},
            )
            v = _tg.View(
                tg,
                "v",
                lambda: {"url": (tmp_path / "evil.html").as_uri()} if which == "files" else {"html": page},
                lambda *a: None,
                heard.append,
            )
            task = asyncio.create_task(tg.run((9, 18)))
            await until(lambda: tg.runs)
            v.fit(40, 10)
            await until(lambda: any("T done" in str(e.get("text")) for e in heard), 30)
            await asyncio.sleep(1)
            tg.end()
            await task

        asyncio.run(go())
    said = " ".join(str(e.get("text")) for e in heard if e["event"] == "console")
    assert "GOT" not in said and "T file no" in said, said
    assert not any(
        e["event"] == "clipboard" or which == "web" and "a.txt" in str(e.get("url")) for e in heard
    )  # from a file it can go to another one, which it cannot read
    assert bool(asked) == (
        which == "web"
    )  # the request goes out, as from any browser, but the page may not read the answer


# -- what you see -------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def drawn(ui, monkeypatch):  # noqa: F811
    """The interface on a terminal with pictures and with a made-up tg."""
    monkeypatch.setenv("TERM", "xterm"), monkeypatch.delenv("KITTY_WINDOW_ID", raising=False)

    async def start(trouble="", size=(120, 40)):
        fake = ui.fake
        made(Path(fake.settings["userDir"]) / "tgk" / _tg.VERSION, trouble)
        fake, app, pilot = await ui(size=size)
        (app.home / "s/main").mkdir(parents=True)
        app.sent_codes, app.pictures = [], {}
        app.to_terminal = app.sent_codes.append
        return fake, app, pilot

    yield start


def chart(option=None, **more):
    return {
        "kind": "chart",
        **charts.block(charts.filled(option or charts.xy("line", LOG, "loss")), ALL),
        **more,
    }


def state(fake):
    return next(
        (m["fields"] for m in reversed(fake.got) if m["op"] == "event" and m["event"] == "ui.visual"), {}
    )


async def opened(app, id):
    await until(lambda: id in app.pane.tiles)
    app.pane.open_tile(app.pane.tiles[id])


async def test_an_agent_sees_a_chart_that_nobody_has_opened(drawn):
    fake, app, pilot = await drawn()
    fake.block(id="p1", pane="loss", **chart())
    await until(lambda: "p1" in app.pane.tiles)
    app.run_command("/visual look 1 loss")
    await until(lambda: state(fake).get("rid") == "1", 15)
    assert Path(state(fake)["picture"]).read_bytes()[:4] == b"\x89PNG" and app.typing


async def test_a_chart_in_the_pane_is_zoomed_seen_and_copied(drawn):
    fake, app, pilot = await drawn()
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    await until(lambda: any("a=T,U=1" in x for x in app.sent_codes), 15)
    tile = next(iter(app.pane.tiles.values()))
    tile.focus()
    await pilot.press("plus", "plus")
    await until(lambda: "step 2" in seen(app) or "step 3" in seen(app))
    app.run_command("/visual look 1 loss")
    await until(lambda: state(fake).get("rid") == "1")
    s = state(fake)
    last = next(x for x in reversed(app.sent_codes) if "a=T" in x)
    there = base64.b64decode("".join(re.findall(r"\x1b_G[^;]*;([^\x1b]*)\x1b", last)))
    assert (
        s["state"]["zoomed"] and s["state"]["x"][0] > 10 and Path(s["picture"]).read_bytes() == there
    )  # to the byte what the terminal has
    await pilot.press("y")
    assert app.clipboard.startswith("step,loss\n") and len(app.clipboard.splitlines()) < 60
    await pilot.press("Y")
    await until(lambda: app.clipboard.endswith(".png"))  # this terminal's clipboard takes no pictures
    assert Path(app.clipboard).read_bytes()[:4] == b"\x89PNG"
    fake.block(id="p1", pane="loss", **chart(charts.xy("line", LOG + [{"step": 120, "loss": 3}], "loss")))
    await asyncio.sleep(0.5)
    app.run_command("/visual state 2 loss")
    await until(lambda: state(fake).get("rid") == "2")
    assert state(fake)["state"]["x"] == s["state"]["x"]  # what he looks at stays
    told = fake.of("stand")[-1]
    assert told["id"] == "p1"
    fake.block(id="p2", pane="again", **chart(stand=told["stand"]))  # as the next lane gets it
    await until(lambda: "p2" in app.pane.tiles)
    app.run_command("/visual state 3 again")
    await until(lambda: state(fake).get("rid") == "3")
    assert state(fake)["state"]["zoomed"]


async def test_formulas_and_diagrams_are_pictures_and_copied_as_they_were_written(drawn):
    fake, app, pilot = await drawn()
    formula, diagram = "\\[\n\\sum_{i} x_i^{2}\n\\]", "```mermaid\nflowchart LR\n  A --> B\n```"
    md = f"First:\n\n{formula}\n\nwith $x_i \\ge 0$, then\n\n{diagram}\n\n```mermaid\nnonsense\n```\n\nEnd."
    fake.block(id="t", kind="text", md=md)
    pictures = lambda: seen(app).count("\U0010eeee") > 50
    drawn_all = lambda: pictures() and "∑ᵢ" not in seen(app)  # until then the formula stands there as text
    await until(lambda: drawn_all() and "cannot be drawn: it makes no sense" in seen(app), 15)
    assert "sum" not in seen(app) and "flowchart" not in seen(app) and "xᵢ ≥ 0" in seen(app)
    rows = seen(app).split("\n")
    first, last = (next(i for i, x in enumerate(rows) if word in x) for word in ("First", "nonsense"))
    await pilot.mouse_down(offset=(3, first))
    await pilot.hover(offset=(12, last - 1))
    await pilot.mouse_up(offset=(12, last - 1))
    await until(lambda: "First" in app.clipboard)
    assert app.clipboard.strip() == md.partition("\n\n```mermaid\nnonsense")[0]

    await pilot.press("shift+up", "s")
    await until(lambda: "\\sum_{i}" in seen(app) and "$x_i \\ge 0$" in seen(app) and "A --> B" in seen(app))
    assert not pictures()
    await pilot.press("S")
    await pilot.press("S")
    await until(pictures)

    its = visuals()
    its.drawings.clear(), its.tg("files").views.clear()  # as in the next lane
    app.draw_anew("")
    await until(pictures)
    assert not its.tg("files").views  # nothing had to be drawn again


async def test_a_slow_terminal_gets_the_next_picture_when_it_has_the_last(drawn):
    """And then the newest one: what tg drew in between was never on its way."""
    fake, app, pilot = await drawn()
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    sent = lambda: [int(re.search(r"i=(\d+)", x)[1]) for x in app.sent_codes if "a=T" in x]
    await until(sent, 15)
    tile = next(iter(app.pane.tiles.values()))
    tile.focus()
    for _ in range(3):
        await pilot.press("plus")
        await asyncio.sleep(0.05)
    assert len(sent()) == 1  # also the first: nobody knows yet whether this terminal says so
    app.post_message(ground.Given(sent()[-1]))
    await until(lambda: len(sent()) == 2)
    for _ in range(5):
        await pilot.press("plus")
        await asyncio.sleep(0.05)
    assert len(sent()) == 2
    app.post_message(ground.Given(sent()[-1]))
    await until(lambda: len(sent()) == 3)
    app.post_message(ground.Given(sent()[-1]))
    await asyncio.sleep(0.5)
    assert len(sent()) <= 4 and len(app.given) <= 1


async def test_a_terminal_that_never_says_it_has_a_picture_is_waited_for_once(drawn, monkeypatch):
    fake, app, pilot = await drawn()
    timer = app.set_timer
    monkeypatch.setattr(app, "set_timer", lambda s, *a, **k: timer(s / 10, *a, **k))  # it waits 5 seconds
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    sent = lambda: [x for x in app.sent_codes if "a=T" in x]
    await until(sent, 15)
    await until(lambda: app.confirms is False, 8)
    next(iter(app.pane.tiles.values())).focus()
    for n in (2, 3):
        await pilot.press("plus")
        await until(lambda: len(sent()) >= n)


@pytest.mark.parametrize("trouble", ["gone", "nonsense", "bad"])
async def test_when_tg_does_not_do_it_lane_draws_itself(drawn, trouble):
    fake, app, _ = await drawn(trouble)
    fake.block(id="b1", **chart())
    if trouble == "nonsense":
        return await until(lambda: any("a=T,U=1" in x for x in app.sent_codes), 15)  # it goes on after that
    await until(lambda: re.search("[⠀-⣿]", seen(app)), 15)
    assert any(m["op"] == "event" and m["event"] == "ui.error" for m in fake.got)


@linux
async def test_you_hear_which_library_is_missing(drawn, tmp_path, monkeypatch):
    """As on a server without sound."""
    fake, app, _ = await drawn()
    host = Path(_tg.program(fake.settings["userDir"])).parents[1] / "libexec/tgk/runtime/libexec"
    host.mkdir(parents=True), (host / "tgk-ladybird-host").touch()
    ldd = tmp_path / "ldd/ldd"
    ldd.parent.mkdir(), ldd.write_text("#!/bin/sh\necho '\tlibpulse.so.0 => not found'"), ldd.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ldd.parent}:{os.environ['PATH']}")
    fake.block(id="b1", **chart())
    told = lambda: [m["fields"]["text"] for m in fake.got if m.get("event") == "ui.error"]
    await until(lambda: any("libpulse.so.0 not installed" in x for x in told()), 15)
    await until(lambda: re.search("[⠀-⣿]", seen(app)), 15)


async def test_a_chart_has_the_colours_of_the_terminal(drawn):
    """And gets others with it, as you have zoomed it."""
    fake, app, pilot = await drawn()
    dark, light = (
        (Color(235, 219, 178), Color(40, 40, 40)),
        (Color(60, 56, 54), Color(251, 241, 199)),
    )
    app.ground = ground.Ground(*dark)
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    await until(lambda: any("a=T,U=1" in x for x in app.sent_codes), 15)
    its, page = visuals().seen["p1"], visuals().tgs["files"]
    assert page.theme == {"scheme": "dark", "background": dark[1].hex6}
    next(iter(app.pane.tiles.values())).focus()
    await pilot.press("plus")
    await until(lambda: its.state()["zoomed"] and its.view.settled())
    was, zoom = its.view.png, its.state()["x"]
    app.post_message(ground.Colours(*light))
    await until(lambda: page.theme == {"scheme": "light", "background": light[1].hex6}, 15)
    await until(lambda: its.view.png != was and its.view.settled(), 15)
    assert its.state()["x"] == zoom
    for (_, back), is_light in (dark, False), (light, True):
        text = Color.parse(_dress.dressed(its.option, is_light)["color"][0])
        assert ground.contrast(text, back) > 3


@pytest.mark.parametrize("trouble", ["hang", "die"])
async def test_when_tg_stops_in_the_middle_of_it(drawn, monkeypatch, trouble):
    """lane's own drawing takes over from one that never comes; what was there when tg ended stays, and the next touch begins again."""
    fake, app, pilot = await drawn(trouble)
    monkeypatch.setattr(sys.modules["_charts"].Charts, "LONGEST", 0.5)
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    if trouble == "hang":
        await until(lambda: "━ loss" in seen(app), 15)
        assert "does not answer" in str(fake.of("event"))  # the agent hears it
        tg = visuals().tgs["files"]
        await until(lambda: tg.proc.returncode is not None, 15)  # it is ended
        first = tg.proc.pid
        fake.block(id="p2", pane="other", **chart())
        await opened(app, "p2")
        await until(lambda: tg.proc.pid != first, 15)  # the next chart gets a new one
        for i in range(3):  # what hangs again with new data is not tried for ever
            fake.block(id="p1", pane="loss", **chart(charts.xy("line", LOG[: 50 + i], "loss")))
            await asyncio.sleep(0.8)
        assert sum("does not answer" in str(m) for m in fake.of("event")) <= 4
        return
    await until(lambda: app.sent_codes, 15)
    began = visuals().tgs["files"].proc.pid
    next(iter(app.pane.tiles.values())).focus()
    await pilot.press("plus")
    await pilot.hover(".tile Live", (20, 5))
    tg = visuals().tgs["files"]
    await until(lambda: tg.proc.pid != began or not tg.runs, 15)
    await pilot.hover(".tile Live", (30, 6))
    await until(lambda: tg.proc.pid != began, 15)
    assert "cannot be drawn" not in seen(app)


@pytest.mark.parametrize("answer", ["yes", "no"])
async def test_where_there_can_be_no_wall_you_are_asked(drawn, tmp_path, monkeypatch, answer):
    """As in a container that forbids mounts. Nothing runs without the wall before a yes, and /tgk asks again."""
    fake, app, pilot = await drawn()
    bwrap = tmp_path / "no/bwrap"
    (
        bwrap.parent.mkdir(),
        bwrap.write_text("#!/bin/sh\necho 'bwrap: no mounts here' >&2; exit 1"),
        bwrap.chmod(0o755),
    )
    monkeypatch.setenv("PATH", f"{bwrap.parent}:{os.environ['PATH']}")
    fake.block(id="b1", **chart())
    fake.block(id="p1", pane="loss", **chart())
    fake.block(id="t1", kind="text", md="So it is:\n\n$$\nx_i^2\n$$\n")
    await until(lambda: "bwrap: no mounts here" in screen(app) and "Draw without it?" in screen(app), 15)
    assert not app.sent_codes
    if answer == "no":
        await pilot.press("down", "enter")
        await until(lambda: re.search("[⠀-⣿]", seen(app)), 15)
        fake.block(id="b2", **chart())
        await pilot.pause(0.5)
        assert "Draw without it?" not in screen(app) and not app.sent_codes
        app.run_command("/tgk")
        await until(lambda: "Draw without it?" in screen(app), 15)
    await pilot.press("enter")
    await until(lambda: any("a=T,U=1" in x for x in app.sent_codes) and not re.search("[⠀-⣿]", seen(app)), 15)
    await until(lambda: "x_i^2" not in seen(app), 15)


async def test_a_tg_that_no_longer_starts_is_not_started_again_and_again(drawn, monkeypatch):
    fake, app, pilot = await drawn()
    fake.block(id="p1", pane="loss", **chart())
    await opened(app, "p1")
    await until(lambda: app.sent_codes, 15)
    tg, starts, run = visuals().tgs["files"], [], _tg_of(app).Tg.run
    monkeypatch.setattr(_tg_of(app).Tg, "run", lambda self, cell: starts.append(1) or run(self, cell))
    tg.command = ["/bin/false"]
    tg.proc.kill()
    await until(lambda: not tg.runs and not visuals().running, 15)
    await pilot.hover(".tile Live", (30, 6))
    await until(lambda: starts, 15)
    await asyncio.sleep(1)
    assert len(starts) == 1 and not visuals().running


async def test_two_growing_charts_and_one_with_two_parts(drawn):
    """All in the one page, each with its own picture; two parts have one zoom."""
    fake, app, pilot = await drawn(size=(160, 60))
    app.confirms = False  # this terminal does not say when it has a picture
    both = next(
        b
        for b in map(json.loads, Path(__file__).with_name("visuals.jsonl").read_text().splitlines())
        if len(b.get("option", {}).get("grid", [])) == 2
    )["option"]  # of beside()
    fake.block(id="a", pane="a", **chart()), fake.block(id="b", pane="b", **chart(both))
    seen_ = visuals().seen
    for id in "a", "b":  # also one that you have left grows on
        await opened(app, id)
        await until(lambda i=id: i in seen_ and seen_[i].view and seen_[i].view.png, 20)
    await until(lambda: len(seen_) == 2 and all(v.view and v.view.png for v in seen_.values()), 20)
    first = {k: v.view.png for k, v in seen_.items()}
    grown = LOG + [{"step": 150, "loss": 5}]
    more = {**both, "series": [{**x, "data": [*x["data"], [5000, 9]]} for x in both["series"]]}
    (
        fake.block(id="a", pane="a", **chart(charts.xy("line", grown, "loss"))),
        fake.block(id="b", pane="b", **chart(more)),
    )
    await until(lambda: all(v.view.png != first[k] for k, v in seen_.items()), 20)
    assert len(visuals().tgs["files"].views) == 1 and seen_["a"].view.png != seen_["b"].view.png
    seen_["b"].view.zoom(50, 75)
    await until(lambda: seen_["b"].state().get("zoomed"))
    assert not seen_["a"].state()["zoomed"] and len({tuple(z[:2]) for z in seen_["b"].stand["zoom"]}) == 1


async def test_no_orders_to_the_terminal_come_through(drawn):
    fake, app, pilot = await drawn("evil")
    fake.block(id="p1", pane="x", kind="page", url="http://localhost:1", md="http://localhost:1")
    await until(lambda: "evil" in seen(app) or app.sent_codes or len(app.pane.tiles), 15)
    await pilot.pause(1)
    assert "\x1b]52" not in "".join(app.sent_codes) + seen(app) and app.clipboard != "evil"


async def test_the_first_chart_asks_once_whether_to_download_tgk(ui, tmp_path, monkeypatch):  # noqa: F811
    """Only the very archive that lane was tested with is installed."""
    archive = (
        subprocess.run(["tar", "czf", "-", "-C", tmp_path, "tgk-x"], capture_output=True, check=True).stdout
        if made(tmp_path / "tgk-x")
        else b""
    )
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve():
            for good in (False, True):
                c, _ = server.accept()
                with c:
                    c.recv(9999)
                    c.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + archive + b"x" * (not good))

        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setitem(_tg.SUMS, _tg.offered(), hashlib.sha256(archive).hexdigest())
        at = f"http://127.0.0.1:{server.getsockname()[1]}"
        with pytest.raises(ValueError, match="checksum"):
            _tg.fetch(tmp_path / "user", at)
        assert not _tg.program(tmp_path / "user") or shutil.which("tg")
        _tg.fetch(tmp_path / "user", at)
        assert _tg.program(tmp_path / "user") == tmp_path / "user/tgk" / _tg.VERSION / "bin/tg" and [
            p.name for p in (tmp_path / "user/tgk").iterdir()
        ] == [_tg.VERSION]
    fake, app, pilot = await ui()
    app.pictures = {}
    shutil.rmtree(Path(fake.settings["userDir"]) / "tgk")
    fake.block(id="b1", **chart())
    await until(lambda: "Download it once" in screen(app))
    await pilot.press("down", "enter")
    await until(lambda: re.search("[⠀-⣿]", seen(app)))
    fake.block(id="b2", **chart())
    await pilot.pause(0.5)
    assert "Download it once" not in screen(app)


def screen(app):
    """With the dialogs over it."""
    return "\n".join("".join(s.text for s in x) for x in app.screen._compositor.render_strips())


# -- it does not flicker -----------------------------------------------------------------------------------------------------
class Film:
    """What goes to tg and to the terminal. A picture is told by its colour: an empty one has that of tests/tg.py."""

    def __init__(self, app, monkeypatch):
        self.pictures, self.ops, self.last = [], [], {}
        send, give = _tg_of(app).Tg.send, app.to_terminal

        def sent(tg, op, **fields):
            self.ops.append((op, fields))
            return send(tg, op, **fields)

        def told(codes):
            if m := re.search(r"_G(a=T[^;]*);([^\x1b]*)", codes):
                id, data = re.search(r"i=(\d+)", m[1])[1], "".join(re.findall(r"_G[^;]*;([^\x1b]*)", codes))
                what = next(b for b, v in visuals().seen.items() if int(id) in v.numbers)
                on_screen, size, picture = self.last.get(what, (0, 0, 0))
                assert id != on_screen and "2026" not in codes, (
                    "kitty loses pictures with this, see images.give"
                )
                assert (m[1].replace(id, ""), data) != (size, picture), "the same picture was sent again"
                self.pictures.append((time.monotonic(), what))
                self.last[what] = id, m[1].replace(id, ""), data
                assert zlib.decompress(_idat(data))[-3:] != b"\0\0\0", "an empty picture was sent"
            give(codes)

        monkeypatch.setattr(_tg_of(app).Tg, "send", sent)
        app.to_terminal = told


def _idat(data):
    raw = base64.b64decode(data)
    at = raw.index(b"IDAT")
    return raw[at + 4 : at + 4 + int.from_bytes(raw[at - 4 : at])]


def _tg_of(app):
    return sys.modules["_tg"]


def visuals():
    """The module as the interface has loaded it."""
    return next(m for n, m in sys.modules.items() if n.startswith("lane_ui_") and n.endswith("_visuals"))


@pytest.mark.parametrize("seed", range(int(os.environ.get("LANE_WALK_SEEDS", 1))))
async def test_when_nothing_happens_nothing_is_sent(drawn, monkeypatch, seed):
    """Whatever was done before: then it is quiet, each visual is drawn for one widget, and no empty picture and none twice has come."""
    fake, app, pilot = await drawn("restless", size=(150, 45))
    film, rng, grows = Film(app, monkeypatch), random.Random(seed), [*LOG]
    (
        fake.block(id="b1", **chart()),
        fake.block(id="p1", pane="loss", **chart()),
        fake.block(id="b2", **chart(charts.xy("bar", [{"x": "a", "n": 1}, {"x": "b", "n": 2}], "n", "x"))),
    )
    (app.home / "a.svg").write_text('<svg viewBox="0 0 90 34"></svg>')
    (
        fake.block(id="b3", kind="page", file=str(app.root / ".lane/a.svg"), md="a drawing"),
        fake.block(id="p2", pane="page", kind="page", url="http://localhost:1", md="a page"),
    )
    await until(lambda: film.last, 15)

    def grow():
        grows.append({"step": grows[-1]["step"] + 1, "loss": rng.random()})
        fake.block(
            id=(id := rng.choice(["b1", "p1"])),
            **({"pane": "loss"} if id == "p1" else {}),
            **chart(charts.xy("line", grows, "loss")),
        )

    def lives():
        return [w for w in app.screen.query("Live") if w.is_attached and w.size.width and w.is_on_screen]

    async def mouse():
        if there := lives():
            w = rng.choice(there)
            at = rng.randrange(max(1, w.size.width - 2)), rng.randrange(max(1, w.size.height - 1))
            what = rng.choice(["hover", "hover", "click", "wheel"])
            if what == "wheel":
                w.on_mouse_scroll_up(events.MouseScrollUp(w, *at, 0, 0, 0, False, False, False))
            else:
                with contextlib.suppress(OutOfBounds):  # it is only in part on the screen
                    await getattr(pilot, what)(w, offset=at)

    async def size():
        await pilot.resize_terminal(rng.choice([90, 99, 100, 120, 150, 185]), rng.choice([20, 30, 45, 60]))

    async def press():
        await pilot.press(
            rng.choice(
                [
                    "enter",
                    "escape",
                    "tab",
                    "shift+tab",
                    "ctrl+down",
                    "up",
                    "down",
                    "pageup",
                    "pagedown",
                    "space",
                    "ctrl+end",
                    "plus",
                    "minus",
                    "left",
                    "0",
                    "Z",
                    "delete",
                ]
            )
        )

    async def pane():
        rng.choice(
            [
                lambda: fake.block(id="p1", pane="loss", state="gone", kind=""),
                lambda: fake.block(
                    id="p1", pane="loss", closed=False, **chart(charts.xy("line", grows, "loss"))
                ),
                lambda: fake.block(
                    id="p3",
                    pane="t",
                    kind="table",
                    columns=["a"],
                    rows=[[1]] * rng.randrange(1, 30),
                    total=1,
                    md="",
                ),
                lambda: fake.block(id="p3", pane="t", state="gone", kind=""),
            ]
        )()

    async def rest():
        rng.choice(
            [
                lambda: app.post_message(events.AppBlur()),
                lambda: app.post_message(events.AppFocus()),
                lambda: app.push_screen(Pick("x", [("a", "a")])),
                app.tick,
                lambda: fake.block(kind="text", md="more\n" * 9),
                lambda: visuals().Live.refresh(rng.choice(lives()), layout=True) if lives() else None,
                lambda: [w.draw() for w in app.widgets()],
                lambda: app.run_command("/fold"),
            ]
        )()

    async def grown():
        for _ in range(rng.randrange(1, 9)):
            grow()

    async def quiet():
        sent, end = lambda: [*(o for o in film.ops if o[0] != "ack"), *film.pictures], time.monotonic() + 15
        before = None
        while before != (before := sent()):
            assert time.monotonic() < end, before[-5:]
            await asyncio.sleep(0.8)

    for _ in range(30):
        await rng.choice([mouse, mouse, size, press, press, pane, rest, grown])()
        if rng.random() < 0.6:
            await asyncio.sleep(rng.random() / 5)
    await quiet()
    fake.block(id="p1", pane="loss", closed=False, **chart(charts.xy("line", grows, "loss")))
    await quiet()
    pictures, began = len(film.pictures), time.monotonic()
    for _ in range(40):  # and while one grows, very fast, only that one is drawn, a few times a second
        grows.append({"step": grows[-1]["step"] + 1, "loss": rng.random()})
        fake.block(id="p1", pane="loss", **chart(charts.xy("line", grows, "loss")))
        await asyncio.sleep(0.05)
    new = [what for _, what in film.pictures[pictures:]]
    mine = new.count("p1")
    others = {x: new.count(x) for x in {*new} - {"p1"}}
    assert mine < 3 + 3 * (time.monotonic() - began), new
    assert all(n < 4 for n in others.values()), (
        new
    )  # if it was behind a dialog until now, also as the mouse comes onto it and leaves


def test_a_heatmap_has_the_names_that_it_is_given(lane):
    """As rows, as an array or as {row: {column: number}}; two columns may have the same name. Numbers stand in their order."""
    rows = [{"lr": x, "size": n, "loss": x * n} for x in (0.5, 0.25, 10) for n in (16, 8, 128)]
    o = charts.filled(
        charts.xy("heatmap", rows)
        | {"series": [{"type": "heatmap", "encode": {"x": "lr", "y": "size", "value": "loss"}}]}
    )
    assert o["xAxis"]["data"] == ["0.25", "0.5", "10"] and o["yAxis"]["data"] == ["8", "16", "128"]
    assert [0, 2, 32.0] in o["series"][0]["data"] and "| 128 |" in charts.said(o)
    s = lane()
    out = s.py(
        """
from lane.live import charts
from visuals import beside, heatmap, line
rows = [[200, 3, 6], [7, 150, 9]]
class Array:
    ndim = 2
    def tolist(self): return rows
of = {"a": {"m": 200, "n": 3, "o": 6}, "b": {"m": 7, "n": 150, "o": 9}}
for m in (rows, Array(), of):
    o = charts.filled(heatmap(m, x=["math", "the", "the"], y=["yes", "no"], label={"show": True}))
    assert o["xAxis"]["data"] == ["math", "the", "the"] and o["yAxis"]["data"] == ["yes", "no"], o
    assert [0, 0, 200] in o["series"][0]["data"] and [2, 1, 9] in o["series"][0]["data"]
    assert "|  | math | the | the |" in charts.said(o)
assert charts.filled(heatmap(rows))["xAxis"]["data"] == ["0", "1", "2"]
print("all", "right")
""",
        30,
    )
    assert "all right" in out, out
    # two charts beside each other with the same runs, in what the agent reads and in the columns that you copy
    out = s.py(
        """
rows = [{"run": r, "step": i, "loss": i + 1, "acc": 9 - i} for r in "ab" for i in range(3)]
a, b = line(rows, y="loss", by="run"), line(rows, y="acc", by="run")
a["title"] = {"text": "Training"}
o = charts.filled(beside(a, b))
print([w.split(" at ")[0] for w in charts.said(o).splitlines()], charts.table(o)["columns"])
"""
    )
    assert "['line chart', 'Training, loss:', '- a: 1', '- b: 1', 'acc:', '- a: 9', '- b: 9']" in out, out
    assert "['step', 'a loss', 'b loss', 'a acc', 'b acc']" in out


def test_names_that_are_long_still_differ():
    runs = [f"qwen3-8b-sft-lr{r}e-5-seed{r}-bs256" for r in range(4)]
    short = charts.distinct([*runs, "base"], 24)
    assert len({*short.values()}) == 5 and short["base"] == "base"
    assert all(len(short[r]) <= 24 and f"lr{i}e" in short[r] for i, r in enumerate(runs))
    odd = [
        "x" * 30 + str(i) + "y" * 30 for i in range(3)
    ]  # only the middle differs, and nothing separates it
    assert [*charts.distinct(odd, 24).values()] == odd


def test_what_stands_over_a_chart_has_its_own_rows():
    """The title, then the legend, with the last value of each curve."""
    o = two()
    o["title"] = {"text": "Training"}
    o = _dress.dressed(o)
    assert o["title"][0]["top"] + o["title"][0]["textStyle"]["fontSize"] < o["legend"]["top"]
    assert o["legend"]["formatter"] == {"loss": "loss 0.01", "lr": "lr 1"}
    assert all(s["blur"]["lineStyle"]["opacity"] > 0.3 for s in o["series"])  # the others stay readable


@pytest.mark.parametrize("many", [200, 30_000])
def test_a_smoothed_curve_is_the_mean_of_all_values(many):
    """Also where only some of them are drawn; what was logged stands pale behind it."""
    rng = random.Random(1)
    rows = [{"step": i, "loss": 5 / (1 + i / many) + rng.gauss(0, 0.3)} for i in range(many)]
    option = charts.xy("line", rows, "loss")
    option["series"][0]["encode"]["smooth"] = 0.99
    raw, even = charts.filled(option)["series"]
    mean = all_ = 0.0
    want = {}
    for r in rows:
        mean, all_ = 0.99 * mean + 0.01 * r["loss"], 0.99 * all_ + 0.01
        want[r["step"]] = mean / all_
    late = [(x, y) for x, y in even["data"] if x > many / 10]
    assert len(late) > 100 and all(abs(y - want[x]) < 0.05 for x, y in late)
    assert raw["name"] == even["name"] and max(y for _, y in raw["data"]) == max(r["loss"] for r in rows)
    assert charts.said({**option, "series": [raw, even]}).count("\n- ") == 1
    option["series"][0]["encode"]["smooth"] = 10
    with pytest.raises(ValueError, match="0 to 1"):
        charts.filled(option)


async def test_tgk_is_not_offered_where_it_can_draw_nothing(ui):  # noqa: F811
    fake, app, pilot = await ui()
    shutil.rmtree(Path(fake.settings["userDir"]) / "tgk", ignore_errors=True)
    fake.block(id="b1", **chart())
    await until(lambda: re.search("[⠀-⣿]", seen(app)))
    assert app.pictures is None
    app.run_command("/tgk")
    await until(lambda: any("no pictures" in n.message for n in app._notifications))
    assert "Download it once" not in screen(app)
