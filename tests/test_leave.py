"""Which conversations end when you leave: those that no other window has open, and none if you detach or lose the connection."""

import asyncio

from conftest import listed
from test_agents_ui import Run
from test_queue import WORK, send, working
from test_supervisor import Ui, start, texts, until  # noqa: F401

from lane.ui.app import LaneApp


async def two(sup, one, two):
    """Two windows with these conversations on their screens."""
    out = []
    for name in (one, two):
        out.append(c := await Ui.open(sup))
        c.send("shows", session=name)
        await until(lambda: any(x.shows == name for x in sup.clients))
        await asyncio.sleep(0.05)
    return out


async def test_the_last_window_ends_everything(start):  # noqa: F811
    """It says first what is at work, in all conversations that it has opened."""
    sup = await start({"main": [WORK], "btw": [WORK]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "go", "enter")
        await working(s)
        await send(app, pilot, "/btw why?", "enter")
        await until(lambda: "btw" in sup.sessions and sup.sessions["btw"].status == "working")
        await send(app, pilot, "/new other", "enter")
        await until(lambda: app.current == "other")
        await pilot.press("ctrl+c")
        await until(
            lambda: any("end 2 agents" in n.message and "/detach" in n.message for n in app._notifications)
        )
        assert not sup.over.is_set()
        await pilot.press("ctrl+c")
        await until(sup.over.is_set)


async def test_a_window_beside_another_one_ends_only_its_own(start):  # noqa: F811
    sup = await start({"main": [WORK], "other": [WORK]})
    s, other = sup.new(), sup.new("other")
    sup.seen = "other"
    async with Run(sup) as (app, pilot):
        await until(lambda: app.current == "other")
        beside = await Ui.open(sup)
        beside.send("shows", session="main")
        for x in (s, other):
            beside.send("user", session=x.name, text="go")
            await working(x)
        [x.windows.clear() for x in (s, other)]  # as if each had been made in its window
        s.windows, other.windows = {next(c.id for c in sup.clients if c.shows == "main")}, {app.window}
        left = []
        app.exit = lambda *a, **kw: left.append(kw)
        await send(app, pilot, "/quit", "enter")
        await until(lambda: left)
        await until(lambda: other.closing == "asleep" and not other.running)
        assert s.status == "working" and not sup.over.is_set()
        assert "1 agent ended" in left[0]["message"]
        assert not sup.sessions["other"].running  # it sleeps, and is still listed
        assert "go" in texts(sup.sessions["other"], "user")


async def test_two_windows_with_the_same_conversation(start):  # noqa: F811
    """It goes on until the last of them leaves; an editor that has loaded it counts, too. What is paused is no work that ends."""
    sup = await start({"main": [WORK]})
    s = sup.new()
    a, b = await two(sup, "main", "main")
    editor = await Ui.open(sup)
    editor.send("hello", kind="acp"), editor.send("open", session="main")
    a.send("user", text="go")
    await working(s)
    r = await a.ask("leave", dry=True)
    assert not (r["here"] or r["agents"] or r["jobs"])
    await a.ask("leave"), await b.ask("leave")
    assert s.status == "working" and (await editor.ask("leave", dry=True))["agents"] == 1
    editor.send("user", text="more", later=True), editor.send("stop", hold=True)
    await until(lambda: s.status == "paused" and s.unread)
    assert not (await editor.ask("leave", dry=True))["agents"]
    editor.send("leave")
    await until(sup.over.is_set)


async def test_what_is_left_running_ends_with_the_window_that_comes_back(start):  # noqa: F811
    """Not with one that was there all the time."""
    sup = await start({"main": [WORK], "other": [WORK]})
    s, other = sup.new(), sup.new("other")
    a = await Ui.open(sup)
    for x in (s, other):
        a.send("shows", session=x.name), a.send("user", session=x.name, text="go")
        await working(x)
    sup.new("third")
    there = await Ui.open(sup)
    there.send("shows", session="third")
    await until(lambda: any(c.shows == "third" for c in sup.clients))
    a.w.close()  # /detach, a closed terminal, a lost connection
    await until(lambda: len(sup.clients) == 1)
    await there.ask("leave")
    there.w.close()
    await until(lambda: not sup.clients)
    await asyncio.sleep(0.2)
    assert [*sup.sessions] == ["main", "other"] and s.status == other.status == "working"
    b = await Ui.open(sup)
    b.send("shows", session="main")
    assert (await b.ask("leave", dry=True))["agents"] == 2
    b.send("leave")
    await until(sup.over.is_set)


async def test_an_interface_that_starts_again_is_the_same_window(start):  # noqa: F811
    sup = await start()
    for name in ("main", "other"):
        sup.new(name)
    keeps = await Ui.open(sup)
    keeps.send("shows", session="main")
    for name in ("other", "main"):
        c = await Ui.open(sup)
        c.send("hello", window="w"), c.send("shows", session=name)
        await until(lambda: any(x.id == "w" and x.shows == name for x in sup.clients))
        sup.sessions["other"].windows &= {"w"}
        if name == "other":
            c.w.close()
            await until(lambda: len(sup.clients) == 1)
    await c.ask("leave")
    assert [*sup.sessions] == ["main"]


async def test_a_window_whose_interface_begins_anew_still_counts(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    for id in ("a", "b"):
        holds = await Ui.open(sup)
        holds.send("hold", window=id)
    a, b = await two(sup, "main", "main")
    (
        a.send("hello", window="a"),
        a.send("shows", session="main"),
        b.send("hello", window="b"),
        b.send("shows", session="main"),
    )
    a.send("user", text="go")
    await working(s)
    b.w.close()  # /reload
    await until(lambda: len(sup.clients) == 1 or not any(c.id == "b" for c in sup.clients))
    await a.ask("leave")
    await asyncio.sleep(0.3)
    assert s.status == "working" and not sup.over.is_set()


async def test_the_last_window_says_what_goes_on(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    a = await Ui.open(sup)
    a.send("shows", session="main"), a.send("user", text="go")
    await working(s)
    sup.new("other")
    sup.seen = "other"
    async with Run(sup) as (app, pilot):
        await until(lambda: app.current == "other")
        a.w.close()
        await until(lambda: len(sup.clients) == 1)
        await pilot.press("ctrl+c")
        await until(lambda: any("main goes on" in n.message for n in app._notifications))
        left = []
        app.exit = lambda *a, message=None, **kw: left.append(message)
        await pilot.press("ctrl+c")
        await until(lambda: left)
        assert "main goes on here" in left[0] and s.status == "working"


async def test_going_on_waits_until_what_ends_has_ended_and_forgets_what_was_closed(start):  # noqa: F811
    sup = await start({"other": ["hi"]})
    sup.new()
    keeps = await Ui.open(sup)
    keeps.send("shows", session="main")
    c = await Ui.open(sup)
    await c.ask("new", name="other")
    c.send("shows", session="other"), c.send("user", session="other", text="hello")
    await until(lambda: "hi" in texts(sup.sessions["other"]))
    c.send("leave")
    d = await Ui.open(sup)
    assert (await d.ask("reopen"))["name"] == "other" and "hi" in texts(sup.sessions["other"])
    await d.ask("end", session="other")
    assert "other" not in listed(sup.root)[0]
    await d.ask("reopen")
    assert "other" not in sup.sessions


async def test_an_editor_that_does_nothing_does_not_keep_what_a_lost_window_had(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    editor, a = await Ui.open(sup), await Ui.open(sup)
    editor.send("hello", kind="acp")
    await editor.ask("new", name="chat")
    s.windows.clear()  # it had said hello as a window first
    a.send("shows", session="main"), a.send("user", text="go")
    await working(s)
    a.w.close()
    await until(lambda: len(sup.clients) == 1)
    b = await Ui.open(sup)
    await until(lambda: sup.sessions["main"].windows and len(sup.clients) == 2)
    await b.ask("leave")
    assert {*sup.sessions} == {"chat", "main"} and not sup.sessions["main"].running


async def test_what_you_type_before_the_interface_is_there_goes_where_it_should(start):  # noqa: F811
    sup = await start({"main-2": ["hi"]})
    sup.new()
    app = LaneApp(str(sup.socket))
    app.submit("/new"), app.submit("hello")
    async with app.run_test():
        await until(lambda: "main-2" in sup.sessions and "hi" in texts(sup.sessions["main-2"]))
        assert "hello" not in texts(sup.sessions["main"], "user")


async def test_two_windows_share_all_but_what_you_type(start):  # noqa: F811
    sup = await start({"main": [WORK, "done"]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        box = app.query_one("#prompt")
        assert "only in this window" not in str(box.placeholder)
        other = await Ui.open(sup)
        other.send("shows", session="main")
        await until(lambda: "only in this window" in str(box.placeholder))
        await send(app, pilot, "go", "enter")
        await working(s)
        await send(app, pilot, "mine"), other.send("user", text="theirs", later=True)
        await until(lambda: len(s.unread) == 2)
        await pilot.press("up")
        await until(lambda: box.text == "mine")
        await pilot.press("ctrl+u", "up")
        await pilot.pause(0.3)
        assert [b["text"] for b in s.unread] == ["theirs"] and "theirs" not in box.text
        other.w.close()
        await until(lambda: "only in this window" not in str(box.placeholder) or box.text)


async def test_an_answer_that_comes_too_late_is_no_message(start):  # noqa: F811
    sup = await start(
        {"main": [{"python": "from lane.api import ask\nprint(ask('Release now?', ['yes', 'no']))"}, "done"]}
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "go", "enter")
        await until(lambda: app.question("main"))
        await pilot.pause(0.6)
        other = await Ui.open(sup)
        await pilot.press("2")
        await other.ask("answer", id=next(iter(sup.asks)), answer="yes")
        await until(lambda: not app.question("main"))
        await pilot.press("enter")
        await until(lambda: "done" in texts(s))
        assert app.query_one("#prompt").text == "2" and texts(s, "user") == ["go"]


async def test_a_window_that_has_just_come_keeps_the_conversation_it_gets(start):  # noqa: F811
    """The other one leaves before lane hears what the new one shows."""
    sup = await start({"main": ["before", "done"]})
    s = sup.new()
    one = await Ui.open(sup)
    one.send("shows", session="main"), one.send("user", text="first")
    await until(lambda: "before" in texts(s) and s.rests)
    new = await Ui.open(sup)
    assert (await one.ask("leave"))["stays"] == [] and not s.closing
    new.send("shows", session="main"), new.send("user", text="hello?")
    await until(lambda: "done" in texts(s))
    new.send("leave")
    await until(sup.over.is_set)


async def test_nobody_joins_a_lane_that_ends(start):  # noqa: F811
    """Who was connected by then hears that, and starts another one."""
    sup = await start()
    sup.new()
    c = await Ui.open(sup)
    over = sup.close()  # from here on, also if it has done nothing yet
    c.send("hold", rid=1, window="b")
    await asyncio.wait_for(c.task, 5)
    assert not c.of("answer")
    await over
