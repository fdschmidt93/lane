"""The guide, `/skill guide`: its keys do what stands beside them, and the commands it names are there."""

import re
import time
from pathlib import Path

from test_review_ui import seen, settle, ui, until  # noqa: F401

import lane
from lane.ui import api
from lane.ui.app import Block

GUIDE = (Path(lane.__file__).parent / "skills/guide/SKILL.md").read_text()
KEYS = {
    "Tab": "tab",
    "Shift+↑": "shift+up",
    "↑": "up",
    "↓": "down",
    "Enter": "enter",
    "Esc": "escape",
    "Ctrl+O": "ctrl+o",
    "Ctrl+T": "ctrl+t",
    "Ctrl+↓": "ctrl+down",
    "Ctrl+R": "ctrl+r",
    "Alt+Enter": "alt+enter",
    "Alt+↑": "alt+up",
}
ticks = re.compile(r"`([^`]+)`").findall


async def test_the_keys_of_the_guide(ui):  # noqa: F811
    """Row after row, as somebody would press them. What stands in the second column as `code` is on the screen then."""
    job = {
        "name": "train",
        "title": "python train.py",
        "kind": "bash",
        "since": time.time(),
        "path": "/dev/null",
    }
    ui.fake.add(
        "main",
        [
            {"kind": "user", "text": "MY QUESTION"},
            {
                "kind": "tool",
                "tool": "bash",
                "args": {"script": "wc -l *"},
                "state": "done",
                "output": "THE OUTPUT",
            },
            {"kind": "text", "state": "done", "reasoning": "THE THOUGHT", "md": "THE ANSWER"},
        ],
        jobs=[job],
    )
    fake, app, pilot = await ui((130, 40))
    await until(lambda: "THE ANSWER" in seen(app))
    rows = [
        (n, ticks(row.split("|")[1]), ticks(row.split("|")[2]))
        for n, row in enumerate(GUIDE.splitlines(), 1)
        if row.startswith("| `")
    ]
    assert len(rows) >= 8
    for n, keys, texts in rows:
        for k in keys:
            await pilot.press(KEYS.get(k, k))
            await settle(pilot, 1)
        missing = [x for x in texts if x not in KEYS and x not in seen(app)]
        assert not missing, (
            f"line {n}: after {' '.join(keys)} there is no {missing} on the screen:\n{seen(app)}"
        )
        if keys == ["Tab"]:
            assert isinstance(app.focused, Block)
        if "Z" in keys and "everything" in texts:
            assert "MY QUESTION" in seen(app) and "wc -l" not in seen(app)
    assert "THE OUTPUT" in seen(app)  # ctrl+o was the last


def test_what_the_guide_names_is_there():
    from lane.ui import agents, defaults, history, mcp, settings  # noqa: F401

    names = {c["name"] for c in api.commands} | {"skill"}
    said = {x.split()[0][1:] for x in ticks(GUIDE) if re.match(r"/\w", x)}
    assert said and said <= names, said - names
    skills = {x.split()[1] for x in ticks(GUIDE) if x.startswith("/skill ")}
    assert skills and all((Path(lane.__file__).parent / "skills" / s / "SKILL.md").exists() for s in skills)
    known = {k["key"] for k in api.keys} | {*settings.BOX}
    pressed = {KEYS.get(x, x.lower()) for x in ticks(GUIDE) if re.fullmatch(r"(Ctrl|Alt|Shift)\+\S+", x)}
    assert pressed <= known, pressed - known


async def test_the_empty_message_box_says_what_is_worth_knowing(ui):  # noqa: F811
    """The same before and after the first message. With little room, how to choose the model and how much it thinks stay longer than the commands."""
    ui.fake.sessions["main"].update(thinking="high", levels=["low", "high", "max"])
    fake, app, pilot = await ui((100, 30))
    for _ in range(2):
        await until(
            lambda: all(
                x in seen(app) for x in ("ctrl+l model", "alt+t thinking", "/ commands", "↓ agents", "? keys")
            )
        )
        fake.block(kind="user", text="hello")
        await until(lambda: "hello" in seen(app))
    await pilot.resize_terminal(66, 20)
    await until(
        lambda: (
            "/ commands" not in seen(app)
            and all(x in seen(app) for x in ("ctrl+l model", "alt+t thinking", "? keys"))
        )
    )


async def test_no_hint_at_levels_that_the_model_does_not_have(ui):  # noqa: F811
    ui.fake.sessions["main"].update(thinking=None, levels=[])
    fake, app, pilot = await ui((100, 30))
    await until(lambda: "ctrl+l model" in seen(app))
    assert "alt+t" not in seen(app)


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


async def test_moving_goes_on_from_what_you_see(ui):  # noqa: F811
    ui.fake.add(
        "main",
        [
            {"id": f"b{i}", "kind": "text", "md": f"block {i}\n\n" + "word\n\n" * 5, "state": "done"}
            for i in range(30)
        ],
    )
    fake, app, pilot = await ui((100, 24))
    await until(lambda: "block 29" in seen(app))
    await pilot.press("tab", "pageup", "pageup", "pageup")
    await settle(pilot)
    top = app.widget(app.top()[0])
    await pilot.press("down")
    await settle(pilot, 1)
    assert app.here() is top and top.data["id"] != "b29"
    await pilot.press("down")
    assert app.here().data["id"] == f"b{int(top.data['id'][1:]) + 1}"


async def test_tab_goes_round(ui):  # noqa: F811
    """From the empty message box through the conversation and all that stands beside it; esc and letters leave you where you read."""
    ui.fake.add(
        "main",
        [
            {"id": f"b{i}", "kind": "text", "md": f"block {i}\n\n" + "word\n\n" * 5, "state": "done"}
            for i in range(30)
        ],
    )
    fake, app, pilot = await ui((130, 30))
    for name in ("one", "two"):
        fake.block(kind="say", md=f"in {name}", id=name, pane=name)
    await until(lambda: len(app.pane.tiles) == 2)
    await pilot.press("escape")
    assert app.typing  # and does nothing else
    places = []
    for _ in range(4):
        await pilot.press("tab")
        await settle(pilot, 1)
        places.append("box" if app.typing else app.here().data["id"] if app.here() else app.focused.b["id"])
    assert places == ["b29", "one", "two", "box"]
    await pilot.press("tab")
    await until(lambda: "tab pane" in seen(app))
    await pilot.press("tab", "shift+tab")
    assert app.here().data["id"] == "b29"
    back = []
    for _ in range(4):
        await pilot.press("shift+tab")
        await settle(pilot, 1)
        back.append("box" if app.typing else app.here().data["id"] if app.here() else app.focused.b["id"])
    assert back == ["box", "two", "one", "b29"]

    await pilot.press("pageup", "pageup", "pageup")
    await settle(pilot)
    y = app.log_view.scroll_y
    await pilot.press("escape")
    await settle(pilot)
    assert app.typing and app.log_view.scroll_y == y and "ctrl+end latest" in seen(app)
    await pilot.press("tab")
    assert app.here() is app.widget(app.top()[0]) and app.here().data["id"] != "b29"
    await pilot.press("escape", "x")
    await pilot.press("ctrl+end")
    await settle(pilot)
    assert app.log_view.scroll_y == app.log_view.max_scroll_y and app.query_one("#prompt").text == "x"


async def test_a_waiting_message_is_not_sent_twice(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one("#prompt")
    await pilot.press(*"wait", "enter")
    await until(lambda: fake.of("user"))
    fake.unread("wait")
    await until(lambda: "take it back" in seen(app))
    await pilot.press("up")
    await until(lambda: box.text == "wait")
    assert fake.of("unqueue")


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
    for keys, text in (
        (["tab", "up"], "FIRST"),
        (["escape", "down"], "LAST"),
        (["down"], "OF THE KID"),
        (["down"], "step 1\nstep 2"),
    ):
        await pilot.press(*keys, "ctrl+x")
        await until(lambda text=text: app.clipboard.strip() == text)
