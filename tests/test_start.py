"""The tour, `lane tour`, and the guide, `/skill guide`: what they say about keys and commands is so."""

import fcntl
import os
import re
import struct
import termios
import time
from pathlib import Path

from test_cli import Term
from test_review_ui import seen, settle, ui, until  # noqa: F401

import lane
from lane.ui import api

GUIDE = (Path(lane.__file__).parent / "skills/guide/SKILL.md").read_text()
ticks = re.compile(r"`([^`]+)`").findall


def shown(t: Term, text: str) -> None:
    """On the screen. lane draws only what changes; in a window of another size it draws all of it."""
    for n in range(30):
        fcntl.ioctl(t.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40 + n % 2, 120, 0, 0))
        try:
            return t.until(text, 0.5)
        except AssertionError as e:
            wrong = e
    raise wrong


def test_the_tour(tmp_path, monkeypatch):
    """In a terminal, as somebody would go through it: each card ticks what you have pressed. Nothing stays, and nothing of yours is touched."""
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for folder in ("home", "tmp", "project"):
        (tmp_path / folder).mkdir()
    up, down, left = "\x1b[A", "\x1b[B", "\x1b[D"
    t = Term(["tour"], tmp_path / "project", os.environ, trust=False)
    t.until("has ended.", 60)
    cards: list[list[tuple[list[str], str]]] = [
        [],
        [(["\t"], "✓ Tab"), ([up], "✓ ↑"), (["\r"], "✓ Enter")],
        [(["\t", "Z"], "✓ Z  only"), (["Z"], "✓ Z  everything")],
        [([down, "\x1b[F", up, "\r"], "✓ ↓, then Enter"), (["\x1b[27u"], "✓ Esc")],
        [([down], "✓ ↓"), (["\t", "1"], "✓ Tab 1")],
        [([down, down, "\r"], "✓ ↓, then Enter"), ([left], "✓ ←")],
        [(["\r"], "✓ Enter"), (["\x1b[27u"], "✓ Esc")],
        [(["\r"], "✓ Enter")],
        [(["\x1bt"], "✓ Alt+T"), (["/"], "✓ /")],
        [],
    ]
    for n, card in enumerate(cards, 1):
        shown(t, f"{n}/{len(cards)}")
        for keys, tick in card:
            for k in keys:
                t.type(k), time.sleep(0.3)
            shown(t, tick)
        t.type("\x0e")
    t.end()
    assert not [
        *(tmp_path / "home").iterdir(),
        *(tmp_path / "tmp").iterdir(),
        *(tmp_path / "project").iterdir(),
    ]


def test_what_the_guide_names_is_there():
    from lane.ui import agents, defaults, history, mcp, settings  # noqa: F401

    names = {c["name"] for c in api.commands} | {"skill"}
    said = {x.split()[0][1:] for x in ticks(GUIDE) if re.match(r"/\w", x)}
    assert said and said <= names, said - names
    skills = {x.split()[1] for x in ticks(GUIDE) if x.startswith("/skill ")}
    assert skills and all((Path(lane.__file__).parent / "skills" / s / "SKILL.md").exists() for s in skills)
    known = {k["key"] for k in api.keys} | {*settings.BOX}
    pressed = {x.lower() for x in ticks(GUIDE) if re.fullmatch(r"(Ctrl|Alt|Shift)\+\S+", x)}
    assert pressed <= known, pressed - known


async def test_the_empty_message_box_says_what_is_worth_knowing(ui):  # noqa: F811
    """With little room, how to choose the model and how much it thinks stay longer than the commands. No hint at levels that the model does not have."""
    ui.fake.sessions["main"].update(thinking="high", levels=["low", "high", "max"])
    fake, app, pilot = await ui((100, 30))
    await until(
        lambda: all(
            x in seen(app) for x in ("ctrl+l model", "alt+t thinking", "/ commands", "↓ agents", "? keys")
        )
    )
    await pilot.resize_terminal(66, 20)
    await until(
        lambda: (
            "/ commands" not in seen(app)
            and all(x in seen(app) for x in ("ctrl+l model", "alt+t thinking", "? keys"))
        )
    )
    fake.sessions["main"].update(thinking=None, levels=[])
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "alt+t" not in seen(app) and "ctrl+l model" in seen(app))


async def test_moving_from_message_to_message(ui):  # noqa: F811
    """Yours and the last answer to each, whatever lies between; from the message box, too, and from what you are reading."""
    ui.fake.add(
        "main",
        [
            x
            for i in range(8)
            for x in (
                {"id": f"q{i}", "kind": "user", "text": f"question {i}"},
                {"kind": "text", "md": "I look", "state": "done"},
                {"kind": "tool", "tool": "bash", "args": {"script": "ls"}, "state": "done", "output": "x"},
                {"id": f"a{i}", "kind": "text", "md": f"answer {i}\n\n" + "word\n\n" * 12, "state": "done"},
            )
        ],
    )
    fake, app, pilot = await ui((100, 24))
    await until(lambda: "word" in seen(app))
    fake.sessions["main"]["status"] = "working"
    fake.send("session", session=fake.sessions["main"])
    await until(lambda: "esc stops" in seen(app))
    for key, at in (
        ("shift+up", "a7"),
        ("shift+up", "q7"),
        ("shift+up", "a6"),
        ("K", "q6"),
        ("J", "a6"),
        ("shift+down", "q7"),
        ("shift+down", "a7"),
    ):
        await pilot.press(key)
        await settle(pilot, 1)
        assert app.here().data["id"] == at, key
    assert not fake.of("stop") and "esc stops" not in seen(app)
    await pilot.press("shift+down")
    assert app.typing
    await pilot.press("pageup", "pageup", "pageup", "pageup")  # reading, without having gone there
    await settle(pilot)
    top = app.top()[0]
    await pilot.press("shift+up")
    await settle(pilot, 1)
    assert (
        int(app.here().data["id"][1:]) <= 7
        and app.here().data["id"] in (top, "a6", "q6", "a5", "q5")
        and app.here().data["id"] != "a7"
    ), top


async def test_how_much_came_from_the_cache(ui):  # noqa: F811
    fake, app, pilot = await ui((130, 40))
    usage = {"input": 2000, "cached": 210_000, "written": 0, "output": 8000, "cost": 0.01}
    fake.sessions["main"].update(
        usage=usage,
        earlier={**usage, "input": 10_000, "cached": 0, "output": 0, "cost": 0.5},
        hit=0.97,
        context=16_000,
    )
    fake.add("kid", parent="main", status="working", usage={**usage, "cached": 0})
    for s in fake.sessions.values():
        fake.send("session", session=s, spent=0.53)  # also in a conversation that you have closed
    await until(lambda: "cache 97%" in seen(app) and "$0.53" in seen(app))
    await pilot.press("down")
    await until(
        lambda: "input 12k   cached 210k   output 8k   $0.51" in seen(app)
    )  # of main, also from before lane was started again
    assert "agents   input 14k   cached 210k   output 16k   $0.52" in seen(app) and "written" not in seen(app)
    assert seen(app).index("agents   input") < seen(app).index("▌")


async def test_keys_as_older_terminals_send_them(ui):  # noqa: F811
    from textual._xterm_parser import XTermParser

    fake, app, pilot = await ui()
    keys = {
        sent: [e.key for e in XTermParser().feed(sent)]
        for sent in ("\x1b\r", "\x1f", "\x1b[45;5u", "\x1bt\x1bt\x1bT\x1b[A")
    }
    assert [*keys.values()] == [
        ["alt+enter"],
        ["ctrl+minus"],
        ["ctrl+minus"],
        ["alt+t", "alt+t", "alt+shift+t", "up"],
    ]
    await pilot.press(*"some words", "ctrl+w", "ctrl+minus")
    assert app.query_one("#prompt").text == "some words"
    await pilot.press("ctrl+u", "question_mark")
    await until(lambda: type(app.screen).__name__ == "Help")
    await pilot.press(*"sort")
    await until(
        lambda: (
            "In the pane"
            in "\n".join("".join(s.text for s in x) for x in app.screen._compositor.render_strips())
        )
    )


async def test_tab_goes_round(ui):  # noqa: F811
    """From the empty message box into the conversation, or the tile that stands in its place, and back; esc and letters leave you where you read."""
    ui.fake.add(
        "main",
        [
            {"id": f"b{i}", "kind": "text", "md": f"block {i}\n\n" + "word\n\n" * 5, "state": "done"}
            for i in range(30)
        ],
    )
    fake, app, pilot = await ui((130, 30))
    fake.block(kind="say", md="in one", id="one", pane="one")
    await until(lambda: app.pane.tiles)
    await pilot.press("escape")
    assert app.typing  # and does nothing else
    for key in "tab", "shift+tab":
        for there in "b29", "one":
            places = []
            for _ in range(3):
                await pilot.press(key)
                await settle(pilot, 1)
                places.append(
                    "box" if app.typing else app.here().data["id"] if app.here() else app.focused.b["id"]
                )
            assert places == [there, "box", there]
            if there == "b29":
                app.pane.open_tile(app.pane.tiles["one"])
                await settle(pilot)
                await pilot.press("tab")
            else:
                app.pane.put_away()
                await settle(pilot)
    await pilot.press("tab")

    await pilot.press("pageup", "pageup", "pageup")
    await settle(pilot)
    y = app.log_view.scroll_y
    await pilot.press("escape")
    await settle(pilot)
    await until(lambda: "ctrl+end latest" in seen(app))
    assert app.typing and app.log_view.scroll_y == y
    await pilot.press("tab")
    assert app.here() is app.widget(app.top()[0]) and app.here().data["id"] != "b29"
    await pilot.press("escape", "x")
    await pilot.press("ctrl+end")
    await settle(pilot)
    assert app.log_view.scroll_y == app.log_view.max_scroll_y and app.query_one("#prompt").text == "x"


async def test_what_was_deleted_comes_back(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one("#prompt")
    await pilot.press(*"one two three", "ctrl+w", "ctrl+w")
    assert box.text == "one "
    await pilot.press("ctrl+y")  # both, as in a shell
    assert box.text == "one two three"
    await pilot.press("ctrl+u", *"x ", "backspace", "ctrl+y")  # a single letter does not count
    assert box.text == "xone two three"
    await pilot.press("home", "ctrl+k", "ctrl+x", "ctrl+y")
    assert box.text == "xone two three" and not app.clipboard
    await pilot.press(
        "ctrl+u", "right", "ctrl+u", "ctrl+w", "right", "ctrl+k", "ctrl+y"
    )  # there is nothing more to delete
    assert box.text == "xone two three"


async def test_copying_what_you_are_in(ui, tmp_path):  # noqa: F811
    out = tmp_path / "out.txt"
    out.write_text("step 1\nstep 2\n")
    job = {"name": "train", "title": "train.py", "kind": "bash", "since": time.time(), "path": str(out)}
    ui.fake.add(
        "main",
        [{"kind": "text", "md": "FIRST", "state": "done"}, {"kind": "text", "md": "LAST", "state": "done"}],
        jobs=[job],
    )
    ui.fake.add("kid", [{"kind": "text", "md": "OF THE KID", "state": "done"}], parent="main")
    fake, app, pilot = await ui()
    fake.block(id="p1", kind="table", columns=["a", "b"], rows=[[1, 2], [3, 4]], total=2, pane="results")
    await until(lambda: "p1" in app.pane.tiles)
    for keys, text in (
        (["tab", "up"], "FIRST"),
        (["escape", "down"], "LAST"),
        (["down"], "OF THE KID"),
        (["down"], "step 1\nstep 2"),
        (["down"], "a,b\n1,2\n3,4"),
        (["enter"], "a,b\n1,2\n3,4"),
    ):
        app._clipboard = ""
        await pilot.press(*keys, "y")
        await until(lambda text=text: app.clipboard.strip() == text)
    box = app.query_one("#prompt")
    for keys, text in (
        (["down", "q"], "> results\n> a,b\n> 3,4"),  # the row you have chosen
        (["escape", "down", "q"], "> LAST"),
        (["down", "down", "down", "q"], f"> job train, {out}\n> step 1\n> step 2"),
    ):
        await pilot.press(*keys)
        await until(lambda text=text: app.typing and box.text.strip() == text)
        box.text = ""
