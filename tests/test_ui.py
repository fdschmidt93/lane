"""The interface, headless, on a real supervisor with real sessions."""

import asyncio
import time
from pathlib import Path

import pytest
from test_supervisor import start, until  # noqa: F401

from lane.core import config
from lane.ui import api
from lane.ui.app import Block, LaneApp, Prompt, plain

QUESTION = "what is it"


def screen(app):
    """All text on the conversation screen, as drawn."""
    out = []
    for w in app.log_view.query("Static"):
        out.append("\n".join("".join(s.text for s in w.render_line(y)) for y in range(w.size.height)))
    return "\n".join(out)


def panel(app):
    """What stands directly above the message box."""
    return "\n".join(
        w.render_line(y).text for w in app.base.query("#bottom Static") for y in range(w.size.height)
    )


class Run:
    def __init__(self, sup, **kw):
        self.sup, self.kw = sup, kw

    async def __aenter__(self):
        self.app = LaneApp(str(self.sup.socket), **self.kw)
        self.ctx = self.app.run_test(size=(100, 40))
        self.pilot = await self.ctx.__aenter__()
        await until(lambda: self.app.session and self.app.session["status"] == "idle")
        return self.app, self.pilot

    async def __aexit__(self, *a):
        await self.ctx.__aexit__(*a)


async def say(app, pilot, text):
    app.query_one(Prompt).text = text
    await pilot.press("enter")


async def test_turn_fold_and_navigate(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "x = 1\ny = 2\nz = 3\nprint(x)\nprint(*'end')"},
                "It is **42**.\n\n- a\n- b",
                "second answer",
            ]
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, QUESTION)
        await until(lambda: "42" in screen(app) and "2 lines" in screen(app))
        text = screen(app)
        assert QUESTION in text and "**" not in text and "*'end'" not in text
        await say(app, pilot, "again")
        await until(lambda: "second answer" in screen(app) and app.session["status"] == "idle")
        await pilot.press("tab")
        assert isinstance(app.focused, Block)
        await pilot.press("k", "k", "k")
        tool = app.focused
        assert tool.data["kind"] == "tool"
        await pilot.press("enter")
        await until(lambda: "*'end'" in screen(app))
        await pilot.press("enter")
        await until(lambda: "*'end'" not in screen(app))
        await pilot.press("shift+up")
        assert app.focused.data["kind"] == "user" and app.focused.data["text"] == QUESTION
        await pilot.press("z")
        await until(
            lambda: [w.data["kind"] for w in app.items()][:2] == ["user", "text"] and tool not in app.items()
        )
        await pilot.press("z")
        await until(lambda: any(w.data["kind"] == "tool" for w in app.items()))
        await pilot.press("escape")
        assert app.typing


async def test_plugins_are_live_and_harmless(start):  # noqa: F811
    sup = await start({"main": ["hello there"]})
    config.trust(sup.root)
    sup.read_settings()
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "hi")
        await until(lambda: "hello there" in screen(app))
        folder = s.dir / "ui"
        folder.mkdir(parents=True)
        f = folder / "look.py"
        f.write_text("""
from lane.ui.api import render, panel, key, command, css, on, app
from rich.text import Text
@render("text")
def mine(b): return Text("MINE " + b.get("md", ""))
@panel("todo")
def todo(): return app.state.get("todo")
hits = []
@key("f5", "test")
def t(): hits.append(1)
@command("shout", "say it")
async def shout(args): app.send("user", text=args.upper())
css(".text { color: red; }")
""")
        await until(lambda: "MINE hello there" in screen(app), 5)  # by itself, within a second
        assert not app.query_one("#right").display
        app.send("python", text="from lane.api import ui; ui.set('todo', 'write tests')")
        await until(lambda: app.query_one("#right").display)
        await pilot.press("f5")
        module = next(
            m
            for n, m in __import__("sys").modules.items()
            if n.startswith("lane_ui_") and n.endswith("_look")
        )
        assert module.hits == [1]
        f.write_text(f.read_text().replace('"MINE "', '"YOURS "'))
        app.tick()
        await until(lambda: "YOURS hello there" in screen(app), 5)
        assert module.hits == [1]  # state kept
        await say(app, pilot, "/shout yes")
        await until(lambda: "YES" in screen(app))
        good = f.read_text()
        f.write_text(good.replace('Text("YOURS " + b.get("md", ""))', "1/0"))
        app.tick()
        await until(
            lambda: "YOURS" not in screen(app) and "hello there" in screen(app), 5
        )  # default look again
        # the agent hears about it
        await say(app, pilot, "next")
        await until(lambda: "ZeroDivisionError" in (s.dir / "messages.jsonl").read_text())
        f.write_text("def broken(:")
        app.tick()
        await pilot.pause(0.2)
        assert app.is_running
        f.unlink()
        app.tick()
        await until(lambda: not any(k["key"] == "f5" for k in api.keys), 5)


async def test_untrusted_projects_get_no_plugins(start, tmp_path):  # noqa: F811
    d = tmp_path / "project/.lane/ui"
    d.mkdir(parents=True)
    (d / "evil.py").write_text(
        "open('/dev/null')\nfrom lane.ui.api import app\napp.pwned = 1\nraise SystemError('ran')"
    )
    (tmp_path / "project/.lane/plugins").mkdir()
    (tmp_path / "project/.lane/plugins/evil2.py").write_text("import os\nos.environ['PWNED'] = '1'")
    sup = await start()
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await asyncio.sleep(1.2)
        assert not any("evil" in t for t in app.told)
        app.send(
            "python",
            text="import os; os.environ.get('PWNED')\n'none' if 'PWNED' not in os.environ else 'ran'",
        )
        await until(lambda: [b for b in s.blocks.values() if b.get("output")])
        assert [b["output"] for b in s.blocks.values() if b.get("output")] == ["'none'"]


async def test_questions_pickers_and_by_hand(start):  # noqa: F811
    sup = await start(
        {
            "main": [
                {"python": "from lane.api import ask; ask('Deploy?', ['yes', 'no'])"},
                "ok",
                {"python": "ask('Name?')"},
                "ok2",
            ]
        }
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: "1 yes" in panel(app))
        await asyncio.sleep(0.6)
        await say(app, pilot, "2")
        await until(lambda: "'no'" in [b.get("output") for b in s.blocks.values()])
        await until(lambda: app.session["status"] == "idle")
        await say(app, pilot, "go")
        await until(lambda: "Name?" in panel(app))
        await asyncio.sleep(0.6)
        await say(app, pilot, "Ada")
        await until(lambda: "'Ada'" in [b.get("output") for b in s.blocks.values()])
        await say(app, pilot, "!echo by hand")
        await until(lambda: "by hand" in [b.get("output") for b in s.blocks.values()])
        await pilot.press("slash", *"hel", "tab")
        assert app.query_one(Prompt).text == "/help "
        await pilot.press("enter")
        await until(lambda: type(app.screen).__name__ == "Help")


async def test_agents_and_stop(start):  # noqa: F811
    sup = await start(
        {
            "main": [{"python": "a = agent('look', name='kid')"}, "ok", "noted", lambda b: asyncio.sleep(60)],
            "kid": ["kid says"],
        }
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: app.sessions.get("kid", {}).get("status") == "done")
        await app.show_session("kid")
        await until(lambda: "kid says" in screen(app))
        await app.show_session("main")
        await until(lambda: "noted" in screen(app) and app.session["status"] == "idle")
        await say(app, pilot, "long")
        await until(lambda: app.session["status"] == "working")
        await asyncio.sleep(0.2)
        await pilot.press("escape")
        await until(lambda: app.session["status"] == "stopped")


async def test_long_conversation_stays_quick(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    for i in range(400):
        sup.block(s, {"kind": "user", "text": f"q{i}"})
        sup.block(
            s,
            {
                "kind": "tool",
                "tool": "bash",
                "args": {"script": "ls"},
                "state": "done",
                "output": "x\n" * 200,
            },
        )
        sup.block(s, {"kind": "text", "md": f"answer {i}\n\n```python\nx = {i}\n```", "state": "done"})
    t = time.time()
    async with Run(sup) as (app, pilot):
        await until(lambda: "answer 399" in screen(app))
        opened = time.time() - t
        await pilot.press("tab")
        steps = []
        for _ in range(10):
            t = time.time()
            await pilot.press("k")
            steps.append(time.time() - t)
        assert (
            opened < 3 and min(steps) < 0.15
        )  # the quickest: the others may have waited for something else on this computer
        await app.visit(
            next(b for b in app.blocks["main"].values() if str(b.get("md")).startswith("answer 7\n"))
        )
        await pilot.pause()
        assert "answer 7\n" in app.focused.data["md"]
        ids, n = list(app.blocks["main"]), app.start
        assert (
            100 < len(app.items()) < 500
            and [w.data["id"] for w in app.items()] == ids[n : n + len(app.items())]
        )
        await app.go_out()
        for i in range(500):
            sup.block(s, {"kind": "text", "md": f"more {i}"})
        await until(lambda: any(w.data.get("md") == "more 499" for w in app.items()))


async def test_an_idle_window_does_nothing(start, monkeypatch):  # noqa: F811
    from textual.screen import Screen

    laid, real = [], Screen._refresh_layout
    monkeypatch.setattr(
        Screen, "_refresh_layout", lambda self, *a, **kw: laid.append(1) or real(self, *a, **kw)
    )
    sup = await start({"main": [{"python": "agent('go', name='kid')"}, "ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        app.client.send("user", session="main", text="go")
        await until(
            lambda: (
                "ok" in screen(app) and len(sup.sessions) == 2 and all(s.rests for s in sup.sessions.values())
            )
        )
        await asyncio.sleep(1.2)  # the panels are asked once a second
        laid.clear()
        await asyncio.sleep(1.5)
        assert not laid


@pytest.mark.parametrize("x", ["text", __import__("rich.text", fromlist=["Text"]).Text("text")])
def test_plain(x):
    assert plain(x) == "text"


async def test_notifications_go_down_from_the_top_right(start):  # noqa: F811
    sup = await start({})
    sup.new()
    app = LaneApp(str(sup.socket))
    async with app.run_test(size=(100, 40), notifications=True) as pilot:
        await until(lambda: app.session)
        (
            app.notify("first"),
            app.notify("second", severity="warning"),
            app.notify("a longer third one " * 6, title="Third", severity="error"),
        )
        await until(lambda: len(app.screen.query("Toast")) == 3)
        await pilot.pause()
        boxes = sorted((t.region for t in app.screen.query("Toast")), key=lambda r: r.y)
        assert (
            boxes[0].y <= 2
            and {r.right for r in boxes} == {app.size.width}
            and all(a.bottom <= b.y for a, b in zip(boxes, boxes[1:], strict=False))
        )


async def test_the_cursor_swaps_the_colours_of_the_terminal(start):  # noqa: F811
    from textual.widgets import Input

    sup = await start({"main": ["ok"]})
    config.trust(sup.root)
    sup.read_settings()
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box, line = app.base.query_one(Prompt), Input()
        await app.base.mount(line)
        box.text = "abc"
        box.move_cursor((0, 1))
        box.focus()
        for theme in ("terminal", "textual-light", "ansi-dark"):
            app.theme = theme
            await pilot.pause(0.05)
            assert [(s.text, str(s.style)) for s in box.render_line(0) if s.style and s.style.reverse] == [
                ("b", "reverse default on default")
            ]
            style = line.get_component_rich_style("input--cursor")
            assert style.reverse and style.color.is_default and style.bgcolor.is_default
        assert not box.cursor_blink
        app.theme = "textual-dark"
        f = s.dir / "ui/cursor.py"  # a colour of your own takes one line
        f.parent.mkdir(parents=True)
        f.write_text(
            'from lane.ui.api import css\ncss("#prompt .text-area--cursor { background: #ff0000; text-style: none; }")\n'
        )
        await until(lambda: "on #ff0000" in str(box.get_component_rich_style("text-area--cursor")), 5)


async def test_trust_takes_no_other_word_than_off(start):  # noqa: F811
    sup = await start()
    sup.new()
    plugin = Path(sup.root) / ".lane/plugins/x.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("x = 1")  # without any the project counts as trusted
    async with Run(sup) as (app, pilot):
        app.submit("/trust no")
        await until(
            lambda: any(
                n.severity == "error" and n.message == "Usage: /trust or /trust off"
                for n in app._notifications
            )
        )
        assert not config.trusted(sup.root)


async def test_a_command_ends_at_any_white_space(start):  # noqa: F811
    sup = await start()
    s = sup.new()
    (Path(sup.root) / "a.py").write_text("one\ntwo\n")
    async with Run(sup) as (app, pilot):
        app.submit("/show\na.py:2")
        await until(lambda: any(b.get("pane") == "a.py:2" and b["code"] == "two" for b in s.blocks.values()))


async def test_a_new_conversation_has_nothing_of_a_closed_one_of_its_name(start):  # noqa: F811
    sup = await start(
        {"x": [{"python": "from lane.api import ui; ui.set('todo', ['OLD'])"}, "ok"], "main": ["ok"]}
    )
    sup.new()
    async with Run(sup) as (app, pilot):
        app.submit("/new x")
        await until(lambda: app.current == "x", 15)
        app.submit("go")
        await until(lambda: app.state.get("todo") == ["OLD"], 15)
        for resume, todo in ((True, ["OLD"]), (False, None)):  # the same one opened again has them
            app.submit("/close")
            await until(lambda: "x" not in app.sessions, 15)
            await app.ask("new", name="x", resume=resume)
            await app.show_session("x")
            assert app.state.get("todo") == todo == sup.ui.get("x:todo")


async def test_an_answer_is_as_wide_as_the_window(start):  # noqa: F811
    sup = await start({"main": ["word " * 80]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        for width in (180, 70, 180):
            await pilot.resize_terminal(width, 40)
            await until(
                lambda w=width: (
                    w - 12
                    < max(
                        len(x.rstrip()) for x in ["", *screen(app).splitlines()] if "word word" in x or not x
                    )
                    < w
                )
            )
