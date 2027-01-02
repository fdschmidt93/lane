"""What was found in the panels by those who looked for faults in them."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from test_pane import JOBS, into, table
from test_review_ui import burst, seen, settle, ui, until  # noqa: F401
from test_supervisor import Ui, start  # noqa: F401
from test_ui import Run, say
from textual import events

from lane.ui.agents import beside

WIDGETS = """from textual.containers import Vertical
from textual.widgets import DataTable, Input, OptionList
from lane.ui.api import app, panel
class Form(Vertical):
    def compose(self):
        yield Input()
        yield OptionList("first", "second", "third")
form = Form()
@panel("form")
def show_form(): return form
@panel("load")
def load(): return app.state.get("load")
"""


async def test_widgets_in_a_panel_have_their_keys(ui):  # noqa: F811
    ui.fake.root.joinpath(".lane/ui").mkdir(exist_ok=True)
    ui.fake.root.joinpath(".lane/ui/two.py").write_text(WIDGETS)
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    await until(lambda: "form" in seen(app))
    app.run_command("/show form")
    await until(lambda: type(app.focused).__name__ == "Input")
    await until(lambda: "esc back" in seen(app))
    assert "delete close" not in seen(app)  # that key is for the widget
    await asyncio.wait_for(pilot.press(*"abc", "up", "down", "delete"), 10)
    assert app.focused.value == "abc" and app.pane.large
    await asyncio.wait_for(pilot.press("tab", "down", "down"), 10)
    assert type(app.focused).__name__ == "OptionList" and app.focused.highlighted is not None
    await pilot.click("Input")
    await until(lambda: type(app.focused).__name__ == "Input")
    await pilot.press("d")
    assert "d" in app.focused.value
    await asyncio.wait_for(pilot.press("escape"), 10)
    await until(lambda: app.typing and "the conversation" in seen(app))


async def test_panels_of_plugins_are_new_and_come_back(ui):  # noqa: F811
    ui.fake.root.joinpath(".lane/ui").mkdir(exist_ok=True)
    ui.fake.root.joinpath(".lane/ui/two.py").write_text(WIDGETS)
    fake, app, pilot = await ui(size=(100, 30))
    await until(lambda: "form" in seen(app))
    say = lambda x: fake.send("ui.set", session="main", name="load", value=x)
    app.run_command("/show load")
    await settle(pilot)
    assert not fake.of("show")  # nobody looks for a file of this name
    await pilot.press("escape")
    say("GPU 81 %")
    await until(lambda: "panel-load" in app.pane.new)
    await into(app, pilot, "panel-load")
    assert "panel-load" not in app.pane.new and app.pane.large.text() == "GPU 81 %"
    await pilot.press("delete")
    await until(lambda: "panel-load" not in app.pane.listed)
    say("GPU 82 %")
    await settle(pilot)
    assert "panel-load" not in app.pane.listed
    say(None)
    await until(lambda: "panel-load" not in app.pane.panels)
    say("GPU 83 %")
    await until(lambda: "panel-load" in app.pane.listed)


async def test_an_answer_behind_an_open_tile(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="text", md="the conversation", state="done")
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await into(app, pilot, "p1")
    assert "new answer" not in seen(app)
    fake.status("main", "working")
    await until(lambda: "working" in seen(app))
    await pilot.press("tab")
    assert app.typing and "esc stops" not in seen(app)  # it brings the conversation back
    fake.sessions["main"]["done_at"] = app.pane.since["main"] + 1
    fake.status("main", "idle")
    await until(lambda: "new answer" in seen(app))
    await pilot.press("escape")
    await until(lambda: "new answer" not in seen(app) and "the conversation" in seen(app))
    fake.block(**table(JOBS, id="p1", pane="jobs", closed=False))
    await until(lambda: "p1" in app.pane.new)
    await into(app, pilot, "p1")
    fake.block(**table(JOBS, id="p1", pane="jobs", closed=False))
    await settle(pilot)
    assert "p1" not in app.pane.new  # you see it
    app.run_command("/close")
    await until(lambda: "the conversation" in seen(app))
    assert [m["id"] for m in fake.of("unshow")] == ["p1"] and not fake.of("end")
    fake.sessions["main"]["jobs"] = [{"name": "train", "path": "/x", "since": time.time(), "id": 1}]
    fake.status("main", "idle")
    await until(lambda: app.sessions["main"].get("jobs"))
    app.run_command("/close")
    await until(lambda: any("train" in n.message for n in app._notifications))
    assert not fake.of("end")  # it asks first, as now it is about the conversation


async def test_the_data_of_a_slow_file_has_the_time_of_the_user(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 30))
    when = datetime.fromisoformat("2026-07-02T10:06+00:00").timestamp()
    fake.block(**table(JOBS, id="p1", pane="jobs", asof=when))
    await into(app, pilot, "p1")
    await until(lambda: "data of 2026-07-02" in seen(app))
    for zone, hour in ("Europe/Berlin", "12"), ("Asia/Tokyo", "19"):
        app.take_settings({**app.settings, "timestamps": zone})
        await until(lambda h=hour: f"data of 2026-07-02 {h}:06" in seen(app))


async def test_what_is_new_stands_first(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(80, 30))
    for n in range(14):
        fake.block(**table(JOBS, id=f"p{n}", pane=f"panel-number-{n}"))
    await until(lambda: len(app.pane.tiles) == 14)
    app.pane.new.clear()
    fake.block(**table(JOBS, id="new", pane="newest"))
    await until(lambda: "pane  newest" in seen(app))
    line = next(x for x in seen(app).splitlines() if "pane  newest" in x)
    names = line.count("panel-number")
    assert line.rstrip().endswith(f"+{14 - names}") and names > 1


async def test_you_go_on_while_it_is_on_its_way(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 30))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.status("kid", "idle")
    app.pane.again("loss")
    await pilot.press(*"query")
    fake.block(**table(JOBS, id="p1", pane="loss"))
    await until(lambda: app.pane.large)
    await settle(pilot)
    await pilot.press(*"ing")
    assert app.typing and app.focused.text == "querying"
    app.pane.again("other")
    await app.show_session("kid")
    fake.block("kid", **table(JOBS, id="p2", pane="other"))
    await until(lambda: "p2" in app.pane.tiles)
    await settle(pilot)
    assert not app.pane.large  # it was for main
    app.pane.again("typo.json")
    fake.status("kid", "working")
    await until(lambda: "esc stops" in seen(app))
    await pilot.press("escape")
    await until(lambda: fake.of("stop"))  # and that alone
    fake.status("kid", "idle")
    await until(lambda: "esc stops" not in seen(app))
    fake.got.clear()
    app.pane.again("job x", passing=True)
    await pilot.press("escape")
    assert not app.pane.asked and fake.of("unshow")[-1]["name"] == "job x" and not fake.of("stop")


async def test_the_keys_of_pages_move_the_tile(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(100, 24))
    fake.block(kind="say", md="\n\n".join(f"line {n}" for n in range(200)), id="p1", pane="long")
    await into(app, pilot, "p1")
    app.type()
    await pilot.press("pagedown")
    await until(lambda: app.pane.large.body.scroll_y > 5)
    assert app.typing


async def test_the_output_of_a_job_in_several_windows(start):  # noqa: F811
    """It closes when the last window that shows it leaves it or is gone; what the agent shows by this name stays."""
    code = "j = bg(bash, 'echo started; sleep 60', name='train')"
    sup = await start({"main": [{"python": code}, "ok", {"python": "show('a.txt', 'job train')"}, "ok"]})
    (sup.root / "a.txt").write_text("of the agent\n")
    s = sup.new()
    sup.steer(s, "go")
    await until(lambda: s.status == "idle" and s.jobs, 15)
    b = lambda: s.blocks.get(f"{s.ids}-pane-job train") or {}
    shown = lambda: bool(b()) and not b().get("closed")
    one, two = await Ui.open(sup), await Ui.open(sup)
    look = lambda c: c.send("show", session="main", path=s.jobs[0]["path"], name="job train", passing=True)
    look(one), look(two)
    await until(lambda: shown() and len(sup.looking.get(f"{s.ids}-pane-job train", ())) == 2)
    assert b()["passing"]
    one.send("unshow", session="main", id=f"{s.ids}-pane-job train")
    await until(lambda: len(sup.looking[f"{s.ids}-pane-job train"]) == 1)
    assert shown()
    two.w.close()  # its window is gone
    await until(lambda: not shown(), 15)
    look(one), one.send("unshow", session="main", name="job train")  # before it was there
    await one.ask("models")
    await asyncio.sleep(0.5)
    assert not shown()
    sup.steer(s, "and now")
    await until(lambda: shown() and s.status == "idle", 15)
    assert not b().get("passing") and "of the agent" in str(b())


async def test_you_keep_the_output_of_a_job(start):  # noqa: F811
    """With /show it stays in the pane, and looking at it from the list of jobs then takes nothing away."""
    sup = await start({"main": [{"python": "j = bg(bash, 'echo started; sleep 60', name='train')"}, "ok"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: s.status == "idle" and s.jobs, 15)
        look = lambda: beside(app.sessions["main"], app.sessions["main"]["jobs"][0])
        await until(lambda: app.sessions["main"].get("jobs"))
        look()
        await until(lambda: app.pane.large and app.pane.large.b.get("passing"))
        await pilot.press("escape")
        await until(lambda: not app.pane.tiles)
        look()
        await until(lambda: app.pane.large)
        app.run_command("/show job train")
        await until(lambda: app.pane.large and not app.pane.large.b.get("passing"))
        for _ in range(2):
            await pilot.press("escape")
            await until(lambda: not app.pane.large and "job train" in seen(app))
            look()
            await until(lambda: app.pane.large)
        await pilot.press("delete")
        await until(lambda: not app.pane.tiles)


async def test_what_you_left_is_as_you_left_it_when_you_come_back(ui):  # noqa: F811
    """An output that was open in passing is gone, though another window still shows it; a tile covers an answer, and says so."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.sessions["kid"] = {**fake.sessions["main"], "name": "kid", "parent": "main"}
    fake.status("kid", "idle")
    fake.block(**table(JOBS, id="p1", pane="job x", passing=True, closed=False))
    await into(app, pilot, "p1")
    await app.show_session("kid")
    assert fake.of("unshow")[-1]["id"] == "p1"
    fake.block(**table(JOBS, id="p1", pane="job x", passing=True, closed=False))
    await settle(pilot)
    await app.show_session("main")
    await settle(pilot)
    assert not app.pane.large
    fake.block(**table(JOBS, id="p2", pane="jobs"))
    await into(app, pilot, "p2")
    await app.show_session("kid")
    fake.sessions["main"]["done_at"] = time.time() + 1
    fake.status("main", "idle")
    await settle(pilot)
    assert "new answer" not in seen(app)
    await app.show_session("main")
    await until(lambda: app.pane.large and "new answer" in seen(app))


async def test_a_file_that_is_not_there_is_waited_for_no_longer(start):  # noqa: F811
    sup = await start({"main": ["ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "/show losss")
        await until(lambda: "there is no file losss" in seen(app))
        await until(lambda: not app.pane.asked)


async def test_keys_that_come_right_after_it_opened_are_for_it(ui):  # noqa: F811
    """A slow computer or line must not lose them, or give them to the message box."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    tile = app.pane.tiles["p1"]
    for _ in range(3):
        app.pane.open_tile(tile)
        assert app.focused and tile in app.focused.ancestors_with_self
        app.pane.put_away()
    app.pane.open_tile(tile)
    await app.on_event(events.Key("escape", None))
    await until(lambda: not app.pane.large)
    app.pane.again("jobs")  # it opens with the next frame, if you have not gone on by then
    app.pane.put_away()
    await settle(pilot)
    assert not app.pane.large


async def test_backspace_closes_a_table_that_you_do_not_search(ui):  # noqa: F811
    """As it does any other panel. The one that takes the last letter of a search does not, and not the next few of a quick hand."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await until(lambda: "p1" in app.pane.tiles)
    await settle(pilot)
    text = next(part[1] for part in app.query_one("#dock").parts if "jobs" in str(part[1]))
    click = next(s.style.meta["@click"] for s in text.spans if getattr(s.style, "meta", None))
    await app.run_action(click)
    assert not fake.of("show")  # which is for a file
    await until(lambda: app.pane.large)
    for key in ("slash", "a", "backspace", "backspace", "backspace"):
        await pilot.press(key)
    assert app.pane.large and app.pane.large.find.typing
    app.again.last = None  # a while later
    await pilot.press("backspace", "backspace")  # it ends the search, and no more than that
    assert app.pane.large and not app.pane.large.find.typing
    app.again.last = None
    await pilot.press("backspace")
    await until(lambda: not app.pane.large)


async def test_one_that_is_taken_away_while_you_are_in_it_stays(ui):  # noqa: F811
    """What you type is no message then. It goes when you leave it, and a plugin that fails for a moment changes nothing."""
    ui.fake.root.joinpath(".lane/ui").mkdir(exist_ok=True)
    ui.fake.root.joinpath(".lane/ui/f.py").write_text(
        "from lane.ui.api import app, panel\n@panel('gpus')\ndef gpus(): return app.state.get('gpus')\n"
    )
    ui.fake.add("kid", parent="main")
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(**table(JOBS, id="p1", pane="jobs"))
    await into(app, pilot, "p1")
    await pilot.press(*"/tr")
    fake.block(kind="", state="gone", id="p1", pane="jobs")
    await until(lambda: "gone" in str(app.pane.large.head.content))
    await pilot.press(*"ain", "enter")
    assert app.pane.large.find.words == "train" and not fake.of("user")
    app.run_command("/show jobs")  # the one that is gone is no answer
    await until(lambda: fake.of("show"))
    fake.block(kind="", state="gone", id="p1", pane="jobs")
    await until(lambda: any("jobs" in n.message for n in app._notifications))
    await app.show_session("kid")
    await app.show_session("main")  # nor does it wait for you
    await until(lambda: not app.pane.tiles and not app.pane.large)
    app.type()
    fake.send("ui.set", session="main", name="gpus", value="81 %")
    await into(app, pilot, "panel-gpus")
    fake.send("ui.set", session="main", name="gpus", value=None)
    await until(lambda: "gone" in str(app.pane.large.head.content))
    fake.send("ui.set", session="main", name="gpus", value="82 %")
    await until(lambda: "gone" not in str(app.pane.large.head.content) and "82 %" in seen(app))


async def test_a_key_that_closes_one_does_nothing_in_the_message(ui):  # noqa: F811
    """While you still hold it down."""
    fake, app, pilot = await ui(size=(100, 30))
    fake.block(kind="say", md="text", id="p1", pane="note")
    await until(lambda: "p1" in app.pane.tiles)
    app.query_one("#prompt").text = "a draft"
    await into(app, pilot, "p1")
    burst(app, *["backspace"] * 8)
    await settle(pilot)
    assert not app.pane.large and app.written == "a draft"
    app.query_one("#prompt").move_cursor((0, 7))
    app.again.last = None  # a while later
    burst(app, *["backspace"] * 2)
    await until(lambda: app.written == "a dra")


async def test_what_was_shown_under_the_name_of_a_file(start):  # noqa: F811
    """/show opens it again, and does not take the file that is not there in its place."""
    sup = await start({"main": [{"python": "show([{'lr': 1}], 'best.csv')"}, "ok"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        await until(lambda: s.status == "idle" and app.pane.listed, 15)
        app.run_command("/show best.csv")
        await until(lambda: app.pane.large)
        await settle(pilot, 1)
        assert app.pane.large.table.rows == [[1]]
        app.run_command("/show nothing-here")
        await until(lambda: any("nothing-here" in n.message for n in app._notifications), 9)
