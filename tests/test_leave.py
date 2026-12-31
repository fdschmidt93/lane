"""Which conversations end when you leave: those that no other window has open, and none if you detach or lose the connection."""
import asyncio

import pytest
from test_agents_ui import Run
from test_queue import WORK, send, working
from test_supervisor import Ui, start, texts, until  # noqa: F401


async def two(sup, one, two):
    """Two windows with these conversations on their screens."""
    out = []
    for name in (one, two):
        out.append(c := await Ui.open(sup))
        c.send("shows", session=name)
        await until(lambda: any(x.shows == name for x in sup.clients))  # noqa: B023
        await asyncio.sleep(0.05)
    return out


async def test_the_last_window_ends_everything(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await send(app, pilot, "go", "enter")
        await working(s)
        await send(app, pilot, "/new other", "enter")
        await until(lambda: app.current == "other")
        await pilot.press("ctrl+c")
        await until(lambda: any("end 1 agent" in n.message and "/detach" in n.message for n in app._notifications))
        assert not sup.over.is_set()
        await pilot.press("ctrl+c")
        await until(sup.over.is_set)


@pytest.mark.parametrize("how", ["/quit", "ctrl+d"])
async def test_a_window_beside_another_one_ends_only_its_own(start, how):  # noqa: F811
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
        if how == "/quit":
            await send(app, pilot, how, "enter")
        else:
            await pilot.press(how, how)
        await until(lambda: left)
        assert [*sup.sessions] == ["main"] and s.status == "working" and not sup.over.is_set()
        assert (await beside.ask("reopen"))["name"] == "other" and "go" in texts(sup.sessions["other"], "user")  # as `lane -c` does


async def test_two_windows_with_the_same_conversation(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    a, b = await two(sup, "main", "main")
    a.send("user", text="go")
    await working(s)
    r = await a.ask("leave", dry=True)
    assert not (r["here"] or r["agents"] or r["jobs"])
    await a.ask("leave")
    assert s.status == "working" and (await b.ask("leave", dry=True))["agents"] == 1
    b.send("leave")
    await until(sup.over.is_set)


async def test_what_is_left_running_ends_with_the_window_that_comes_back(start):  # noqa: F811
    sup = await start({"main": [WORK], "other": [WORK]})
    s, other = sup.new(), sup.new("other")
    a = await Ui.open(sup)
    for x in (s, other):
        a.send("shows", session=x.name), a.send("user", session=x.name, text="go")
        await working(x)
    a.w.close()  # /detach, a closed terminal, a lost connection
    await until(lambda: not sup.clients)
    await asyncio.sleep(0.3)
    assert s.status == other.status == "working"
    b = await Ui.open(sup)
    b.send("shows", session="main")
    assert (await b.ask("leave", dry=True))["agents"] == 2
    b.send("leave")
    await until(sup.over.is_set)


async def test_what_is_left_running_is_not_of_a_window_that_was_there(start):  # noqa: F811
    sup = await start({"main": [WORK]})
    s = sup.new()
    a = await Ui.open(sup)
    a.send("shows", session="main"), a.send("user", text="go")
    await working(s)
    sup.new("other")
    b = await Ui.open(sup)
    b.send("shows", session="other")
    await asyncio.sleep(0.1)
    a.w.close()
    await until(lambda: len(sup.clients) == 1)
    await b.ask("leave")
    assert [*sup.sessions] == ["main"] and s.status == "working" and not sup.over.is_set()


async def test_an_interface_that_starts_again_is_the_same_window(start):  # noqa: F811
    sup = await start()
    for name in ("main", "other"):
        sup.new(name)
    keeps = await Ui.open(sup)
    keeps.send("shows", session="main")
    for name in ("other", "main"):
        c = await Ui.open(sup)
        c.send("hello", window="w"), c.send("shows", session=name)
        await until(lambda: any(x.id == "w" and x.shows == name for x in sup.clients))  # noqa: B023
        sup.sessions["other"].windows &= {"w"}
        if name == "other":
            c.w.close()
            await until(lambda: len(sup.clients) == 1)
    await c.ask("leave")
    assert [*sup.sessions] == ["main"]
