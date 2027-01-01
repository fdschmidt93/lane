"""The interface, headless, most of it on a real supervisor with real sessions."""

from test_review_ui import ui  # noqa: F401
from test_supervisor import start, until  # noqa: F401

from lane.ui.app import Block, LaneApp, Prompt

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


async def test_untrusted_projects_get_no_plugins(start, tmp_path):  # noqa: F811
    """Neither the interface nor the sessions run anything of theirs before your yes."""
    for folder in "ui", "plugins":
        f = tmp_path / f"project/.lane/{folder}/evil.py"
        f.parent.mkdir(parents=True)
        f.write_text(f"open({str(tmp_path / folder)!r}, 'w').close()")
    sup = await start()
    s = sup.new()
    async with Run(sup) as (app, pilot):
        app.tick()
        app.send("python", text="1 + 1")
        await until(lambda: "2" in [b.get("output") for b in s.blocks.values()])
        app.tick()
        assert not (tmp_path / "ui").exists() and not (tmp_path / "plugins").exists()
        app.run_command("/trust")
        await until((tmp_path / "ui").exists)


async def test_questions_pickers_and_by_hand(start, monkeypatch):  # noqa: F811
    monkeypatch.setattr("lane.ui.app.SEEN", 0)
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
        for question, answer, got in ("1 yes", "2", "'no'"), ("Name?", "Ada", "'Ada'"):
            await say(app, pilot, "go")
            await until(lambda q=question: q in panel(app))
            await say(app, pilot, answer)
            await until(lambda got=got: got in [b.get("output") for b in s.blocks.values()])
            await until(lambda: app.session["status"] == "idle")
        await say(app, pilot, "!echo by hand")
        await until(lambda: "by hand" in [b.get("output") for b in s.blocks.values()])
        await pilot.press("slash", *"hel", "tab")
        assert app.query_one(Prompt).text == "/help "
        await pilot.press("enter")
        await until(lambda: type(app.screen).__name__ == "Help")


async def test_the_cursor_is_seen_in_every_theme(ui):  # noqa: F811
    fake, app, pilot = await ui()
    box = app.query_one(Prompt)
    box.text = "abc"
    box.move_cursor((0, 1))
    for theme in ("terminal", "textual-light", "ansi-dark"):
        app.theme = theme
        await until(lambda: [s.text for s in box.render_line(0) if s.style and s.style.reverse] == ["b"])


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


async def test_an_answer_is_as_wide_as_the_window(ui):  # noqa: F811
    fake, app, pilot = await ui((180, 40))
    fake.block(kind="text", md="word " * 80, state="done")
    for width in 180, 70, 180:
        await pilot.resize_terminal(width, 40)
        await until(
            lambda w=width: (
                w - 12
                < max([0, *(len(x.rstrip()) for x in screen(app).splitlines() if "word word" in x)])
                < w
            )
        )
