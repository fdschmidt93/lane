"""lane -c: the conversations that were open are open again, and the one you wrote to last is on screen."""
import asyncio
import json
import os

from test_history import sent
from test_history import talk as says
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run

from lane.core import supervisor as sv

KID = {"python": 'agent("look", name="kid").wait()'}


async def talk(ui, s, text):
    await asyncio.sleep(1.1)  # which one was used last is known by the second
    await says(ui, s, text)


def scripts():
    return {n: [sent([])] * 9 for n in ("main", "exp", "old", "mail")}


def mine(sup):
    return [s.name for s in sup.sessions.values() if not s.parent]


def written(sup):
    return json.loads((sup.home / "s/open.json").read_text())["open"]


async def test_all_that_was_open(start):  # noqa: F811
    sup = await start({**scripts(), "main": [KID, sent([])] + [sent([])] * 5})
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", session="main", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done" and main.status == "idle")
    for n in ("exp", "old"):
        await ui.ask("new", name=n)
        await talk(ui, sup.sessions[n], f"hello {n}")
    assert written(sup) == ["main", "exp", "old"]
    await ui.ask("end", session="old")
    assert written(sup) == ["main", "exp"]
    await talk(ui, main, "and you")
    await talk(ui, sup.sessions["exp"], "last")
    await sup.close()

    sup = await start(scripts())
    assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"] and "kid" in sup.sessions
    async with Run(sup, session="exp") as (app, _):
        await until(lambda: "main" in str(app.sessions) and app.current == "exp")
    assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"]  # attached to one that runs: nothing is opened twice
    ui = await Ui.open(sup)
    await talk(ui, sup.sessions["main"], "now you")
    assert (await ui.ask("reopen"))["name"] == "main"
    await asyncio.sleep(1.1)
    ui.send("python", session="exp", text="z = 1; z")  # by hand counts, too
    await until(lambda: any(b.get("by") == "user" and b.get("state") == "done" for b in sup.sessions["exp"].blocks.values()))
    assert (await ui.ask("reopen"))["name"] == "exp"
    await ui.ask("end", session="exp")
    assert (await ui.ask("reopen"))["name"] == "main" and written(sup) == ["main"]


async def test_a_lane_that_was_only_opened_changes_nothing(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "first")
    await ui.ask("new", name="exp")
    await talk(ui, sup.sessions["exp"], "second")
    await sup.close()

    sup = await start(scripts())  # lane without -c
    s = sup.new()
    await until(lambda: s.status == "idle")
    await asyncio.sleep(0.3)
    assert written(sup) == ["main", "exp"]
    await sup.close()

    sup = await start(scripts())
    assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"]
    assert any(b.get("text") == "first" for b in sup.sessions["main"].blocks.values())
    await sup.close()

    sup = await start(scripts())  # lane, and something is said: that counts from now on
    s, ui = sup.new(), await Ui.open(sup)
    await talk(ui, s, "anew")
    await sup.close()
    sup = await start(scripts())
    assert sup.reopen() == "main" and mine(sup) == ["main"]
    assert not any(b.get("text") == "first" for b in sup.sessions["main"].blocks.values())


async def test_not_those_of_editors_and_programs(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    editor = await Ui.open(sup)
    editor.send("hello", kind="acp")
    await editor.ask("new", name="mail")
    await talk(editor, sup.sessions["mail"], "from the editor")
    own = (await ui.ask("new", name="old", own=True))["name"]
    await talk(ui, sup.sessions[own], "from a program")
    assert written(sup) == ["main"]
    await editor.ask("end", session="mail")
    assert written(sup) == ["main"] and sup.reopen() == "main"


async def test_with_an_odd_file(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    await sup.close()
    for text in ("", "{", "3", "[3]", "null", '{"open": 3}', '{"a": 1}', '{"open": ["../x", "gone", "", 4], "last": ["x"]}'):
        (sup.home / "s/open.json").write_text(text)
        sup = await start(scripts())
        assert sup.reopen() == "main" and mine(sup) == ["main"], text
        assert any(b.get("text") == "hello" for b in sup.sessions["main"].blocks.values())
        await sup.close()


async def test_one_that_is_open_elsewhere(start):  # noqa: F811
    from lane.core.supervisor import _lock

    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    await ui.ask("new", name="exp")
    await talk(ui, sup.sessions["exp"], "hello")
    await sup.close()
    held = _lock(sup.home / "s/exp")
    assert held is not None
    sup = await start(scripts())
    assert sup.reopen() == "main" and mine(sup) == ["main"] and "exp" in sup.notes[-1] and sup.missed == ["exp"]
    ui = await Ui.open(sup)
    assert (await ui.ask("reopen"))["missing"] == "exp"  # a message meant for it goes to no other
    await talk(ui, sup.sessions["main"], "meanwhile")
    assert written(sup) == ["main", "exp"]  # it is not forgotten
    r = await ui.ask("reopen")
    assert (r["name"], r["missing"]) == ("main", None)  # by now main is the one used last
    os.close(held)
    assert await ui.ask("reopen") and sup.missed == [] and mine(sup) == ["main", "exp"]


async def test_closed_and_begun_again(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    for text in ("one", "two"):
        await ui.ask("new", name="exp")
        await talk(ui, sup.sessions["exp"], text)
        await ui.ask("end", session="exp") if text == "one" else None
    await sup.close()
    sup = await start(scripts())
    assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"]
    said = [b.get("text") for b in sup.sessions["exp"].blocks.values()]
    assert "two" in said and "one" not in said
    await sup.close()

    sup = await start(scripts())  # an empty one that is closed changes nothing
    sup.new()
    ui = await Ui.open(sup)
    await ui.ask("new", name="old")
    await ui.ask("end", session="old")
    assert written(sup) == ["main", "exp"]


async def test_all_closed_but_an_empty_one(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    await ui.ask("end", session="main")
    await ui.ask("new", name="main")
    assert written(sup) == []
    await sup.close()
    sup = await start(scripts())
    assert sup.reopen() == "main" and not sup.sessions["main"].blocks


async def test_a_copy_an_agent_and_an_editor(start):  # noqa: F811
    sup = await start({**scripts(), "exp": [KID, sent([])] + [sent([])] * 5, "kid": [sent([])] * 5})
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    copy = (await ui.ask("fork", session="main"))["name"]
    assert written(sup) == ["main", copy]
    await ui.ask("new", name="exp")
    ui.send("user", session="exp", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "done" and sup.sessions["exp"].status == "idle")
    await talk(ui, main, "again")
    await asyncio.sleep(1.1)
    ui.send("user", session="kid", text="you, the agent")
    await until(lambda: "re: you, the agent" in texts(sup.sessions["kid"]))
    assert sup.reopen() == "exp"
    await sup.close()

    sup = await start(scripts())
    editor = await Ui.open(sup)
    editor.send("hello", kind="acp")
    await editor.ask("new", name="main", resume=True)
    assert sup.reopen() == "exp" and mine(sup) == ["main", copy, "exp"]


async def test_model_and_level_are_for_the_one_on_screen(start, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sv.Supervisor, "_last", lambda self, s: ("fake/old", "low", None))  # what each had before
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "hello")
    await ui.ask("new", name="exp")
    await talk(ui, sup.sessions["exp"], "hello")
    await sup.close()
    sup = await start(scripts())
    new = {"defaultModel": "new", "defaultThinkingLevel": "high"}
    monkeypatch.setattr(sup, "default_model", lambda: "fake/new")
    sup.given |= new
    sup.settings |= new
    assert sup.reopen() == "exp"
    assert {s.name: (s.model, s.thinking) for s in sup._yours()} == {"main": ("fake/old", "low"), "exp": ("fake/new", "high")}
