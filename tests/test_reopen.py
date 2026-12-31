"""lane -c: the conversations that were open are open again, and the one you wrote to last is on screen."""
import asyncio
import json
import os
import shutil
import time
from types import SimpleNamespace

import pytest
from test_agents_ui import dock
from test_history import sent
from test_history import talk as says
from test_keys import status
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Prompt, Run, say

from lane.core import supervisor as sv

KID = {"python": 'agent("look", name="kid").wait()'}
ahead = [0]  # seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Which one was used last is known by the second: for the supervisor two pass with each message."""
    ahead[0] = 0
    monkeypatch.setattr(sv, "time", SimpleNamespace(**{**vars(time), "time": lambda: time.time() + ahead[0]}))


async def talk(ui, s, text):
    ahead[0] += 2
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
    async with Run(sup) as (app, _):
        await until(lambda: "main" in str(app.sessions) and app.current == "exp")
    assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"]  # attached to one that runs: nothing is opened twice
    ui = await Ui.open(sup)
    await talk(ui, sup.sessions["main"], "now you")
    assert (await ui.ask("reopen"))["name"] == "exp"  # where you are counts, not to whom you have written from there
    for looks_at, back_in in (("kid", "main"), ("exp", "exp")):
        ui.send("shows", session=looks_at)
        await until(lambda n=back_in: sup.seen == n)
        assert (await ui.ask("reopen"))["name"] == back_in == json.loads((sup.home / "s/open.json").read_text())["last"]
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

    sup = await start(scripts())  # it still runs when lane -c comes
    sup.new()
    async with Run(sup) as (app, pilot):  # another terminal shows it, with a message half written
        await pilot.press(*"half")
        ui = await Ui.open(sup)
        assert (await ui.ask("reopen"))["name"] == "exp" and mine(sup) == ["main", "exp"]
        await until(lambda: [*app.sessions] == ["main", "exp"] and any(b.get("text") == "first" for b in app.blocks["main"].values()))
        assert (app.current, app.query_one(Prompt).text) == ("main", "half")
    await talk(ui, sup.sessions["exp"], "go on with the work")
    assert "second" in texts(sup.sessions["exp"], "user") and written(sup) == ["main", "exp"]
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
    ahead[0] += 2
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


# -- what was there is there ------------------------------------------------------------------------------------------

LEFT = "lane was ended before it had finished; a message makes it go on"


def now(s):
    f = s.dir / "now.json"
    return f.read_text() if f.exists() else ""


async def end(sup, s, how):
    """lane ends, or is killed: then its files stay as they are at this moment."""
    files = {f: (f.read_bytes(), f.stat().st_mtime) for f in s.dir.parent.glob("*/*.json*")} if how == "killed" else {}
    await sup.close()
    for f, (data, at) in files.items():
        f.write_bytes(data), os.utime(f, (at, at))


@pytest.mark.parametrize("how", ["ended", "killed"])
async def test_an_answer_that_was_cut_off(start, how):  # noqa: F811
    async def speaks(s, body, emit):
        emit("reasoning", "hm"), emit("text", "One two"), emit("text", " three")
        await asyncio.sleep(60)

    sup = await start()
    sup.fake_model = speaks
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="count")
    await until(lambda: "One two three" in now(s))
    await end(sup, s, how)
    seen = []
    for _ in range(2):  # it is told once
        sup = await start({"main": [lambda b: seen.append(b["messages"]) or "four"]})
        s = sup.new(resume=True)
        assert texts(s) == ["One two three"] and texts(s, "notice").count(LEFT) == 1 and not [b for b in s.blocks.values() if b.get("state") == "running"]
        await until(lambda: s.status == "idle")  # noqa: B023
        await sup.close()
    sup = await start({"main": [lambda b: seen.append(b["messages"]) or "four"]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    ui.send("user", text="go on")
    await until(lambda: "four" in texts(s))
    assert [(m["role"], m["content"].split("\n")[-1]) for m in seen[0][1:]] == [("user", "count"), ("assistant", "One two three"), ("user", "go on")]


@pytest.mark.parametrize("how", ["ended", "killed"])
async def test_a_call_and_an_answer_that_had_not_come(start, how):  # noqa: F811
    sup = await start({"main": [{"python": "print('begun', flush=True)\nimport time; time.sleep(60)", "wait": 60}]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "sleep(60)" in now(s))
    await end(sup, s, how)
    sup = await start({"main": [lambda b: asyncio.sleep(60)]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    assert [b["state"] for b in s.blocks.values() if b["kind"] == "tool"] == ["failed"] and LEFT in texts(s, "notice")
    ui.send("user", text="and now?")
    await until(lambda: s.busy and any(b.get("state") == "running" for b in s.blocks.values()))
    await end(sup, s, how)
    sup = await start()
    assert texts(sup.new(resume=True), "notice").count(LEFT) == 2


async def test_a_conversation_that_was_closed_at_work_says_so(start):  # noqa: F811
    sup = await start({"main": [{"python": "import time; time.sleep(60)", "wait": 60}]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
    await ui.ask("end", session="main")
    assert "stopped" in texts(sup.new(resume=True), "notice") and LEFT not in texts(sup.sessions["main"], "notice")


@pytest.mark.parametrize("how", ["ended", "killed"])
async def test_how_long_an_agent_had_worked(start, how):  # noqa: F811
    """Also the time in which it only waited."""
    sup = await start({"main": [{"python": "agent('go', name='kid')"}, "started"], "kid": [{"python": "agent('go', name='low')"}, "I wait"], "low": [lambda b: asyncio.sleep(60, "never")]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "low" in sup.sessions and sup.sessions["kid"].status == "idle" and sup.sessions["kid"].waiting_for)
    await asyncio.sleep(2)  # the times of blocks are whole seconds
    await end(sup, s, how)
    sup = await start()
    sup.new(resume=True)
    kid = sup.sessions["kid"]
    assert kid.status == "stopped" and 1.5 < kid.ended - kid.began < 5


@pytest.mark.parametrize("how", ["ended", "killed"])
async def test_jobs_that_ended_with_lane_are_named(start, how):  # noqa: F811
    code = "bg(bash, 'echo on; sleep 60', name='train'); bg(lambda: __import__('time').sleep(60), name='watch'); agent('go', name='kid')"
    sup = await start({"main": [{"python": code}, "started"], "kid": [{"python": "bg(bash, 'echo on; sleep 60', name='tests')"}, "runs"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("bash", session="main", text="nohup sleep 61 > /dev/null 2>&1 &")
    ui.send("user", text="go")
    await until(lambda: len(s.jobs) == 2 and s.status == "idle" and "kid" in sup.sessions and sup.sessions["kid"].jobs)
    kid = sup.sessions["kid"]
    for name, x in ("job train", s), ("job tests", kid):
        ui.send("show", session="main", path=x.jobs[0]["path"], name=name)
        await until(lambda: any(b.get("pane") == name for b in s.blocks.values()))  # noqa: B023
    await end(sup, s, how)
    ended = "train, watch" + ", `nohup sleep 61 > /dev/null 2>&1 &`" * (how == "ended")
    for _ in range(2):  # until the agent has read it
        sup = await start({"main": [sent([])]})
        s = sup.new(resume=True)
        assert ["The Python process of main is a new one" in x and f"Ended with the old one: {ended}." in x for x in texts(s, "notice")][-1] and len(texts(s, "notice")) == 1
        assert not any("pane" in b for b in s.blocks.values())
        await until(lambda: s.status == "idle")  # noqa: B023
        await sup.close()
    assert "Ended with the old one: tests." in texts(sup.sessions["kid"], "notice")[-1]
    sup = await start({"main": [sent([]), sent([])]})
    s, ui = sup.new(resume=True), await Ui.open(sup)
    await until(lambda: s.status == "idle")
    await asyncio.sleep(0.3)
    assert texts(s)[-1] == "started" and s.status == "idle"  # that alone starts no turn
    await says(ui, s, "is train done?")
    assert f"[ended with the old one: {ended}]" in (s.dir / "messages.jsonl").read_text()
    await sup.close()
    sup = await start()
    assert "jobs" not in texts(sup.new(resume=True), "notice")[-1]


async def test_a_restart_keeps_the_list_of_jobs(start):  # noqa: F811
    code = "bg(bash, 'exit 4', name='bad'); bg(bash, 'sleep 60', name='long'); bg(lambda: __import__('time').sleep(60), name='func')"
    sup = await start({"main": [{"python": code}, "ok", "ok", "ok", "ok"]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: [j["name"] for j in s.jobs_ended] == ["bad"] and len(s.jobs) == 2 and s.status == "idle")
    since = {j["name"]: j["since"] for j in s.jobs}
    n = len(ui.of("ready"))
    ui.send("restart", session="main")
    await until(lambda: len(ui.of("ready")) > n)
    await until(lambda: s.pong and [j["name"] for j in s.jobs] == ["long"])
    await asyncio.sleep(0.5)
    assert [(j["name"], j["how"]) for j in s.jobs_ended] == [("bad", "exit 4"), ("func", "stopped with the old process")]
    assert [(j["name"], j["since"]) for j in s.jobs] == [("long", since["long"])]
    ui.send("user", text="thanks")
    await until(lambda: not s.jobs_ended)


async def test_arrow_up_has_all_that_you_wrote(start):  # noqa: F811
    sup = await start(scripts())
    sup.new()
    async with Run(sup) as (app, pilot):
        for text in ("hello", "!echo hist", ">print('it')"):
            await say(app, pilot, text)
            await until(lambda: app.session["status"] == "idle" and len([b for b in sup.sessions["main"].blocks.values() if b.get("state", "done") == "done"]) >= 2)
        await until(lambda: "it" in [b.get("output") for b in sup.sessions["main"].blocks.values()])
    await sup.close()
    sup = await start(scripts())
    sup.reopen()
    async with Run(sup) as (app, pilot):
        await until(lambda: app.query_one(Prompt).past)
        assert app.query_one(Prompt).past == ["hello", "!echo hist", ">print('it')"]


async def on_screen(sup):
    async with Run(sup) as (app, _):
        return app.current


@pytest.mark.parametrize("before", [False, True])
async def test_you_come_back_to_what_was_on_the_screen(start, before):  # noqa: F811
    """With `lane`, `lane attach` and `lane -c` alike, whatever you did in the others."""
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "one")
    if before:  # lane -c, and another one begun there
        await sup.close()
        sup = await start(scripts())
        sup.reopen()
    async with Run(sup) as (app, pilot):
        assert app.current == "main"
        await say(app, pilot, "/new exp")
        await until(lambda: app.current == "exp")
        ui = await Ui.open(sup)
        assert sup.on_screen() == "exp"  # nothing has been said there yet
        await talk(ui, sup.sessions["exp"], "two")
    assert await on_screen(sup) == "exp"
    ui.send("user", session="main", text="from elsewhere")  # as a question with /btw
    await until(lambda: "from elsewhere" in str(sup.sessions["main"].blocks) and sup.sessions["main"].rests)
    assert await on_screen(sup) == "exp"
    await sup.close()
    sup = await start(scripts())
    assert sup.reopen() == "exp" == await on_screen(sup)


async def test_one_that_you_went_back_in_to_the_beginning_is_still_open(start):  # noqa: F811
    sup = await start(scripts())
    main, ui = sup.new(), await Ui.open(sup)
    await talk(ui, main, "one")
    await ui.ask("new", name="exp")
    exp = sup.sessions["exp"]
    await talk(ui, exp, "two")
    ui.send("shows", session="exp")
    await ui.ask("back", session="exp", block=next(b["id"] for b in exp.blocks.values() if b["kind"] == "user"))
    assert not [b for b in exp.blocks.values() if b["kind"] == "user"]
    await sup.close()
    for _ in range(2):
        sup = await start(scripts())
        assert sup.reopen() == "exp" and mine(sup) == ["main", "exp"]
        await sup.close()


async def test_a_window_whose_conversation_is_gone_says_where_you_can_go(start):  # noqa: F811
    """`lane -c` in another window ends one in which nobody has done anything."""
    sup = await start(scripts())
    main, ui = sup.new("exp"), await Ui.open(sup)
    await talk(ui, main, "one")
    await sup.close()
    sup = await start(scripts())
    sup.new()
    async with Run(sup) as (app, pilot):
        app.query_one(Prompt).text = "a draft"
        other = await Ui.open(sup)
        await other.ask("reopen")
        await until(lambda: list(app.sessions) == ["exp"] and "main is closed; you see it until" in str([n.message for n in app._notifications]))
        assert app.current == "main" and app.query_one(Prompt).text == "a draft"
        await pilot.press("ctrl+pageup")
        await until(lambda: app.current == "exp" and "one" in str(app.blocks["exp"]))
        await say(app, pilot, "hello")
        await until(lambda: "hello" in str(sup.sessions["exp"].blocks))
        assert any("a draft" in t for t in app.query_one(Prompt).past)


async def test_what_was_not_answered_is_no_news(start):  # noqa: F811
    """A question on the side has the answers of the conversation it is a copy of; opening it again is no work."""
    from lane.ui.agents import news, tree
    from test_agents_ui import dock

    sup = await start({"main": ["red heron"], "btw": [lambda body: asyncio.sleep(60)]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="which bird?")
    await until(lambda: "red heron" in texts(s) and s.status == "idle")
    await ui.ask("fork", session="main", aside="and why?")
    await until(lambda: "btw" in sup.sessions and sup.sessions["btw"].status == "working" and not sup.sessions["btw"].unread)
    ui.send("shows", session="main")
    await sup.close()
    sup = await start()
    sup.reopen()
    async with Run(sup) as (app, pilot):
        await app.show_session("main")
        await until(lambda: [s["status"] for s in app.sessions.values()] == ["idle"] * 2 and "btw" in dock(app))
        await pilot.pause()
        assert news(tree()) is None and "red heron" not in dock(app)


# -- what you chose, read and saw --------------------------------------------------------------------------------------

@pytest.fixture
def two(monkeypatch, tmp_path):
    """Two models, m and b, with three levels each. two(model, level) makes these the default in your settings."""
    known = {f"demo/{n}": {"provider": "demo", "id": n, "contextWindow": 10**6, "maxTokens": 8000, "cost": {}, "reasoning": True, "thinkingLevelMap": {"off": None, "minimal": None, "xhigh": None}} for n in "mb"}
    find = lambda self, name: known.get(name if "/" in str(name) else f"demo/{name}")  # noqa: E731
    monkeypatch.setattr(sv.Supervisor, "find_model", find)
    monkeypatch.setattr(sv.Supervisor, "load_models", lambda self: setattr(self, "registry", SimpleNamespace(find=lambda name: find(None, name), has_key=lambda name: True, seen=None, providers={}, alone=lambda m: True, variables=set)))

    def default(model, level):
        (tmp_path / "home").mkdir(exist_ok=True)
        (tmp_path / "home/settings.json").write_text(json.dumps({"defaultModel": f"demo/{model}", "defaultThinkingLevel": level}))

    default("m", "high")
    return default


def has(s):
    return s.public()["model"], s.public()["thinking"]


async def test_what_you_choose_is_kept_at_once(start, two):  # noqa: F811
    """Also while it answers, whose answer comes later and is of the model before; for an agent, too; and nobody has to write after it."""
    waits = asyncio.Event()

    async def slow(body=None):
        await waits.wait()
        return {"message": {"role": "assistant", "content": "late", "model": "demo/m"}, "finish": "stop", "usage": {"input": 1000}}

    sup = await start({"main": [KID, slow], "kid": [lambda body: slow()]})
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and sup.sessions["kid"].status == "working")
    for name in ("main", "kid"):
        await ui.ask("set", session=name, model="demo/b", thinking="low")
    waits.set()
    await until(lambda: "late" in texts(s) and s.status == "idle")
    c = s.public()["change"]
    assert has(s) == has(sup.sessions["kid"]) == ("demo/b", "low") and c["from"] == "high" and c["rereads"]
    await sup.close()
    sup = await start()
    sup.reopen()
    s, ui = sup.sessions["main"], await Ui.open(sup)
    assert has(s) == has(sup.sessions["kid"]) == ("demo/b", "low") and s.public()["change"] == c  # it still says what the change costs
    assert "no thinking level" in (await ui.ask("set", model="demo/m", thinking="hgh"))["error"] and has(s) == ("demo/b", "low")
    await ui.ask("set", settings={"defaultThinkingLevel": None})  # back to the default, in /settings
    assert has(s) == ("demo/b", "medium")
    await sup.close()
    sup = await start()
    assert sup.reopen() == "main" and has(sup.sessions["main"]) == ("demo/b", "medium")
    await sup.close()
    sup = await start(defaultModel="demo/m", defaultThinkingLevel="low")  # lane -c -m m -t low
    sup.reopen()
    await sup.close()
    sup = await start()
    sup.reopen()
    assert has(sup.sessions["main"]) == ("demo/m", "low")


async def test_one_in_which_nothing_was_done_begins_with_the_default_of_then(start, two):  # noqa: F811
    sup = await start()
    sup.new()
    await sup.close()
    two("b", "low")
    sup = await start()
    assert sup.reopen() == "main" and has(sup.sessions["main"]) == ("demo/b", "low")


async def test_what_you_have_read_stays_read_and_what_failed_failed(start):  # noqa: F811
    async def refuses():
        raise RuntimeError("no credit")

    sup = await start({"main": ["the first"], "two": ["the second", lambda body: refuses()], "three": ["the third"], "four": ["the fourth"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        for name in ("main", "two", "three"):
            if name != "main":
                await say(app, pilot, f"/new {name}")
                await until(lambda n=name: app.current == n and app.session["status"] == "idle")
            await say(app, pilot, "go")
            await until(lambda n=name: texts(sup.sessions[n]) and app.session["status"] == "idle" and app.session["done_at"])
        await say(app, pilot, "/new empty")
        await until(lambda: app.current == "empty" and app.session["status"] == "idle")
        await say(app, pilot, "/agents main")
        await until(lambda: app.current == "main")
        app.send("user", session="two", text="again")
        await until(lambda: "✗ two" in dock(app))
        assert "●" not in dock(app)
        await pilot.press("down")
        await until(lambda: "no credit" in dock(app))
        await pilot.press("escape")
        await until(lambda: "✗" not in dock(app))
    async with Run(sup) as (app, pilot):  # another window, or after /reload
        await until(lambda: "two" in dock(app))
        assert "●" not in dock(app) and "✗" not in dock(app) and app.sessions["two"]["error"] == "no credit"
    ui = await Ui.open(sup)
    await ui.ask("new", name="four")
    ui.send("user", session="four", text="go")
    await until(lambda: "the fourth" in texts(sup.sessions["four"]) and sup.sessions["four"].status == "idle")
    await sup.close()

    sup = await start({"two": ["credit again"]})
    sup.reopen()
    async with Run(sup) as (app, pilot):
        await until(lambda: "● four: the fourth" in dock(app))  # this one you have not read
        assert "✗" not in dock(app) and app.sessions["two"]["error"] == "no credit"
        await say(app, pilot, "/agents four")
        await until(lambda: "●" not in dock(app))
        app.send("user", session="two", text="and now?")
        await until(lambda: "● two: credit again" in dock(app) and "error" not in app.sessions["two"])


async def test_the_dollars_are_those_that_the_cap_counts(start):  # noqa: F811
    paid = {"message": {"role": "assistant", "content": "done"}, "finish": "stop", "usage": {"input": 1000, "output": 10, "cost": 0.51}}
    sup = await start({"big": [paid]})
    sup.new(), sup.new("big")
    async with Run(sup) as (app, pilot):
        app.send("user", session="big", text="go")
        await until(lambda: "$0.51" in status(app))
        await say(app, pilot, "/close big")
        await until(lambda: "big" not in app.sessions)
        await pilot.pause()
        assert "$0.51" in status(app)
        app.send("new", name="big", resume=True, parent=None)
        await until(lambda: "big" in app.sessions)
        await pilot.pause()
        assert "$0.51" in status(app)  # and it does not count twice
    await sup.close()
    sup = await start()
    sup.reopen()
    async with Run(sup) as (app, pilot):
        await until(lambda: "$0.51" in status(app))  # what the open ones had cost is still there, but the cap begins anew
        assert not sup.spent and app.spent


@pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
async def test_a_conversation_that_loses_its_sandbox_says_so(start):  # noqa: F811
    sup = await start(sandbox="on")
    sup.steer(sup.new(), "go")
    await until(lambda: "done" in texts(sup.sessions["main"]))
    for kind, told in ("on", 0), ("off", 1), ("off", 1):  # once
        await sup.close()
        sup = await start(sandbox=kind)
        sup.reopen()
        assert sum("was on, and is off now" in x for x in texts(sup.sessions["main"], "notice")) == told
