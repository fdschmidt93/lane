"""Real sessions that ask a model over HTTP: the supervisor, the providers and the conversation together."""

import asyncio
import json
import re
import time
import types

import pytest
from test_level import status
from test_providers import Server, anthropic, clean, delta, fragment, gemini, responses, write  # noqa: F401
from test_supervisor import LOAD, Ui, start, texts, until  # noqa: F401
from test_ui import Run
from test_ui import say as type_

from lane import cli
from lane.core import config
from lane.core import supervisor as sv
from lane.ui.choices import Choices

KEY = "sk-key-1234567"


def call(code, id="call_0"):
    return delta(tool_calls=[fragment(0, id, "python", json.dumps({"code": code}))])


@pytest.fixture
async def lane(start, tmp_path, monkeypatch):  # noqa: F811
    """lane(model) → (supervisor, its session, a client, the server that all providers live on)"""
    server, home = await Server().start(), tmp_path / "home"
    server.size = 10**6
    entries = {
        n: {"baseUrl": server.url, "apiKey": KEY} for n in ("deepseek", "openai", "anthropic", "google")
    }
    write(
        home / "models.json",
        {
            **entries,
            "local": {
                "baseUrl": server.url,
                "api": "openai-completions",
                "apiKey": "none",
                "models": [{"id": "m"}],
            },
        },
    )
    monkeypatch.setattr(sv.Supervisor, "load_models", LOAD)

    async def go(model="local/m"):
        sup = await start(retry={"enabled": True, "maxRetries": 3, "baseDelayMs": 10})
        sup.fake_model = None
        s, ui = sup.new(), await Ui.open(sup)
        s.model = model
        await until(lambda: s.status == "idle")
        return sup, s, ui, server

    yield go
    server.server.close()


async def say(ui, s, text="go"):
    n = len(s.blocks)
    ui.send("user", session=s.name, text=text)
    await until(lambda: len(s.blocks) > n and s.status in ("idle", "failed", "stopped"))


async def test_a_reply_that_needs_several_tries(lane):
    sup, s, ui, server = await lane()
    server.reply(delta(content="one"), call("x = 1"), delta("tool_calls"))
    server.refuse(429, {"error": {"message": "slow down"}})
    server.reply(delta(content="half"), call("x = 'never'"))  # it breaks off here
    server.reply(delta(content="two"), call("print(x)"), delta("tool_calls"))
    server.refuse(529, BUSY)
    server.reply(delta("stop", content="end"))
    await say(ui, s)
    assert texts(s) == ["one", "two", "end"] and s.report == "end" and len(server.requests) == 6
    sent = server.requests[-1]["body"]["messages"][2:]
    assert [m["content"] for m in sent if m["role"] == "tool"] == ["[ok, no output]", "1"]
    assert "half" not in str(sent)
    told = [m for m in ui.of("delta") if m.get("note")]
    assert len(told) == 3 and all(abs(m["again"] - time.time()) < 60 for m in told)


async def test_what_came_of_an_answer_that_broke_off_stays(lane):
    sup, s, ui, server = await lane()
    for _ in range(4):
        server.reply(delta(content="The first reason is"))
    await say(ui, s)
    assert s.status == "failed" and s.trouble == "network" and texts(s) == ["The first reason is"]
    server.reply(delta(content="The second one"))
    server.refuse(401, {"error": {"message": "no"}})
    await say(ui, s, "go on")
    assert s.trouble == "auth" and texts(s)[1:] == ["The second one"]
    sup.settings["retry"]["baseDelayMs"] = 9_000
    server.reply(delta(content="The third"))
    n = len(ui.got)
    ui.send("user", text="go on")
    await until(lambda: waits(ui))
    assert not any(m.get("reset") for m in ui.got[n:])  # you can read it while it waits
    ui.send("stop")
    await until(lambda: s.status == "stopped")
    server.reply(delta("stop"))  # says nothing
    await say(ui, s)
    assert s.report == ""
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    said = [m["content"] for m in server.requests[-1]["body"]["messages"] if m["role"] == "assistant"]
    assert said == ["The first reason is", "The second one", "The third"]


async def test_every_step_with_another_model(lane):
    """The ids start again in every reply of the local model, and each API gets the calls of all others."""
    sup, s, ui, server = await lane()
    for _ in range(2):
        server.reply(call("print('r')"), delta("tool_calls"))
    server.reply(delta("stop", content="a"))
    await say(ui, s)
    calls = {
        "anthropic/claude-sonnet-5": anthropic(), "openai/gpt-daybreak-blue-latest": responses()[0], "deepseek/deepseek-flash": [call("3", "d1"), delta("tool_calls")],
        "google/gemini-3.1-pro-preview": [gemini({"functionCall": {"name": "python", "args": {"code": "4"}}}, finish="STOP")],
    }  # fmt: skip
    for model, events in calls.items():
        assert (await ui.ask("set", session=s.name, model=model))["model"] == model
        server.reply(*events)
        server.refuse(400, {"error": {"message": "enough"}})  # what counts is the request with the results
        await say(ui, s)
        sent = json.dumps(server.requests[-1]["body"])
        ids = re.findall(r'"(?:call_id|tool_use_id|tool_call_id|id)": "((?!fc_|rs_|msg_)[^"]*)"', sent)
        assert (
            "enough" in s.report
            and not server.replies
            and len(ids) >= 6
            and all(ids.count(i) == 2 for i in ids)
        ), (model, s.report, ids)


async def test_stop_in_a_stream_and_while_waiting(lane):
    sup, s, ui, server = await lane()
    server.hang = True
    server.reply(delta(content="par"), call("1"))
    ui.send("user", session=s.name, text="go")
    await until(lambda: any(m.get("tool") for m in ui.of("delta")))
    ui.send("stop", session=s.name)
    await asyncio.wait_for(server.closed.wait(), 10)
    await until(lambda: s.status == "stopped")
    server.hang = False
    server.refuse(429, {"error": {"message": "x"}}, retry_after="30")
    ui.send("user", session=s.name, text="go")
    await until(lambda: waits(ui))
    why = lambda ui: [(b["note"], b["again"]) for b in ui.of("state")[0]["blocks"]["main"] if "note" in b]
    [(note, again)] = why(await Ui.open(sup))  # who comes back meanwhile sees it, too
    assert "too many requests" in note and 15 < again - time.time() <= 60
    ui.send("stop", session=s.name)
    await until(lambda: s.status == "stopped")  # not after the 30 s
    assert not why(await Ui.open(sup)) and note not in (s.dir / "blocks.jsonl").read_text()
    server.refuse(503, BUSY, retry_after="30")
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    ui.send("restart")
    await until(lambda: any("restarted" in x for x in texts(s, "notice")) and s.status == "idle")
    assert texts(s, "notice").count("stopped") == 3 and len(server.requests) == 3


async def test_a_running_conversation_follows_the_files(lane, tmp_path):
    sup, s, ui, server = await lane("deepseek/deepseek-flash")
    path, told = tmp_path / "home/models.json", lambda text: text in str([m["text"] for m in ui.of("notify")])
    good, limits = path.read_text(), "from lane.live import state; print(state.config['limits']['context'])"
    shown = lambda: str([b.get("output") for b in s.blocks.values()])
    path.write_text(good.replace(server.url, "http://127.0.0.1:1"))
    await say(ui, s)
    assert s.status == "failed" and "baseUrl" in s.report
    path.write_text(good)
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    assert s.report == "ok"
    path.write_text(good[:-1])
    server.reply(delta("stop", content="still at the user's own server"))
    await say(ui, s)
    assert "still" in s.report and told("not valid JSON")
    d = json.loads(good)
    d["providers"]["deepseek"]["models"] = [{"id": "deepseek-flash", "contextWindow": 50000}]
    path.write_text(json.dumps(d))
    server.reply(call("1"), delta("tool_calls"))
    server.reply(call(limits, "call_1"), delta("tool_calls"))
    server.reply(delta("stop"), counts(40_000))
    await say(ui, s)
    assert "50000" in shown() and s.context == 40_010  # what the provider counted, also if the reply is empty
    models = [{"id": "deepseek-flash", "contextWindow": 60000}, {"id": "bad", "input": 1}]
    write(sup.home / "models.json", {"deepseek": {"models": models}})  # of the project
    await ui.ask("trust")
    await until(lambda: told('"input" has the wrong kind'))
    server.reply(call(limits, "call_2"), delta("tool_calls"))
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    assert "60000" in shown()


async def test_compaction_follows_the_model(lane, tmp_path):
    home, local = tmp_path / "home", {"baseUrl": "http://x", "api": "openai-completions", "apiKey": "none"}
    write(home / "models.json", {"local": {**local, "models": [{"id": "m"}, {"id": "a/big", "contextWindow": 200000}]}})  # fmt: skip
    reserve = {"local/a/big": {"reserveTokens": 60000}, "big": {"reserveTokens": 1}}
    (home / "settings.json").write_text(json.dumps({"compaction": {"modelOverrides": reserve}}))
    sup, s, ui, server = await lane()
    for model, at in (("local/m", 128000 - 16384), ("big", 200000 - 60000)):
        await ui.ask("set", session=s.name, model=model)
        ui.send("python", session=s.name, text="from lane.live import compact\ncompact.limits()['at']")
        await until(lambda at=at: str(at) in [b.get("output") for b in s.blocks.values()])


async def test_a_provider_that_does_not_count(lane, start, tmp_path):  # noqa: F811
    """What lane guesses then stays, also when it is opened again."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    server.reply(delta("stop", content="hi"))
    await say(ui, s, "word " * 9000)
    cost, context = sup.cost, s.context
    await sup.close()
    sup = await start()
    sup.reopen()
    assert 0 < cost == sup.cost and 9000 < context == sup.sessions["main"].context


async def test_a_name_keeps_its_model(lane):
    sup, *_ = await lane()
    for provider, model, name in (
        ("openrouter", "anthropic/claude-opus-5", "openrouter/anthropic/claude-opus-5"),
        ("openrouter", "local/m", "local/m"),  # of another provider
    ):
        sup.settings["defaultProvider"], sup.settings["defaultModel"] = provider, model
        assert sup.default_model() == name
    sup.settings["defaultProvider"], sup.settings["defaultModel"] = "", "local/m*"
    assert sup.new("other").model == "local/m"


async def test_agents_that_were_refused_together_do_not_come_back_together(lane, monkeypatch):
    sup, s, ui, server = await lane()
    waits = []

    async def record(t, sooner):
        waits.append(t)

    for _ in range(8):
        server.refuse(429, {"error": {"message": "x"}}, retry_after="5")
    monkeypatch.setattr(sup, "_wait", record)
    body = {"messages": [{"role": "user", "content": "x"}]}
    await asyncio.gather(*(sup.on_model(s, {"body": dict(body)}) for _ in range(2)), return_exceptions=True)
    assert len({round(w, 3) for w in waits}) == len(waits) > 1 and min(waits) >= 5


async def test_nobody_waits_longer_than_makes_sense(lane, monkeypatch):
    sup, s, ui, server = await lane()
    server.refuse(429, {"error": {"message": "x"}}, retry_after="3600")
    await say(ui, s)
    assert s.status == "failed" and len(server.requests) == 1 and "60 min" in s.report
    monkeypatch.setattr(sv, "PATIENCE", 1.5)  # fits once
    always(server, lambda body: server.refuse(429, {"error": {"message": "x"}}, retry_after="1"))
    await say(ui, s)
    assert s.status == "failed" and len(server.requests) == 3


def always(server, answer):
    """The server gives answer(body), a function that says server.reply() or server.refuse(), to all requests."""
    queue = server.replies

    def pop(_):
        answer(server.requests[-1]["body"])
        return queue.pop()

    server.replies = types.SimpleNamespace(append=queue.append, pop=pop)


async def test_time_decides_when_lane_stops_trying(lane, monkeypatch):
    """A limit that lets others through is no failure; an error that only this request has is one."""
    monkeypatch.setattr(sv, "PATIENCE", 0.6)
    sup, s, ui, server = await lane()
    del sup.settings["retry"]["maxRetries"]
    limit, broken = sup.new("limit"), sup.new("broken")
    limit.model = broken.model = s.model
    await until(lambda: limit.status == broken.status == "idle")
    sup.settings["retry"]["baseDelayMs"], until_then = 50, time.monotonic() + 1.8

    def answer(body):
        text = str(body["messages"][-1]["content"])
        if "mine" in text and time.monotonic() < until_then:
            server.refuse(429 if "limit" in text else 503, BUSY)
        else:
            server.reply(delta("stop", content="hi"))

    always(server, answer)
    ui.send("user", session="limit", text="mine: limit")
    ui.send("user", session="broken", text="mine: broken")
    while time.monotonic() < until_then:
        assert limit.status in ("idle", "working")
        await say(ui, s)
    await until(lambda: limit.status == "idle" and limit.report == "hi")
    assert broken.status == "failed"


# -- choosing one ------------------------------------------------------------------------------------------------

THINKS = {"reasoning": True, "thinkingLevelMap": {"minimal": None, "max": "max"}}
PRICE = {"input": 1, "output": 10, "cacheRead": 0.1, "cacheWrite": 0}


def put(tmp_path, server, **more):
    """models.json with these models of two providers."""
    base = {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY}
    one = [
        *({"id": x, **THINKS, "cost": PRICE, "maxTokens": n} for x, n in (("a", 2000), ("b", 50000))),
        {"id": "plain", **more},
    ]
    write(
        tmp_path / "home/models.json",
        {
            "one": {**base, "models": one},
            "own": {
                **base,
                "models": [
                    {"id": "qwen3:8b"},
                    {"id": "r1"},
                    {"id": "r1:free"},
                    {"id": "free", "cost": dict.fromkeys(PRICE, 0)},
                ],
            },
        },
    )


def notes(app):
    return [n.message for n in app._notifications]


def waits(ui):
    """Does the last word about a reply say why it does not come?"""
    return bool((ui.of("delta") or [{}])[-1].get("note"))


def counts(n):
    return {"choices": [], "usage": {"prompt_tokens": n, "completion_tokens": 10}}


BUSY = {"error": {"type": "overloaded_error", "message": "Overloaded"}}


async def long(ui, s, server):
    """A conversation that can be shortened."""
    for x in "abc":
        server.reply(delta("stop", content=x), counts(41_000))
        await say(ui, s, "word " * 12000)


async def test_another_model_while_the_notes_or_the_cap_wait(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    await long(ui, s, server)
    server.refuse(529, BUSY, retry_after="40")
    server.reply(delta("stop", content="Goal"))
    ui.send("command", session=s.name, line="/compact")
    await until(lambda: waits(ui))
    await ui.ask("set", model="one/b")
    await until(lambda: "Goal" in texts(s, "notice"))
    await ui.ask("set", cap=5)
    sup.reserved = 5  # by others
    server.reply(delta("stop", content="hi"))
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    await ui.ask("set", model="own/free")
    await until(lambda: "hi" in texts(s) and s.status == "idle")
    assert [r["body"]["model"] for r in server.requests[3:]] == ["a", "b", "free"] and sup.reserved == 5


async def test_a_smaller_model_gets_the_notes_of_the_one_before(lane, tmp_path):
    """It could not read the conversation; also if it is chosen while the other one is busy."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server, contextWindow=20_000)
    await long(ui, s, server)
    server.refuse(529, BUSY, retry_after="40")
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    server.reply(delta("stop", content="Goal"))
    server.reply(delta("stop", content="hi"))
    await ui.ask("set", model="one/plain")
    await until(lambda: "hi" in texts(s) and s.status == "idle")
    assert [r["body"]["model"] for r in server.requests[3:]] == ["a", "a", "plain"] and "Goal" in texts(
        s, "notice"
    )
    assert (
        "Goal" in str(server.requests[-1]["body"]["messages"][1])
        and len(str(server.requests[-1]["body"]["messages"])) < 60_000
    )


async def test_the_window_is_what_the_provider_takes(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    window = lambda: s.public()["window"]
    known = window()
    await long(ui, s, server)
    server.refuse(400, {"error": {"message": "prompt is too long: 60000 tokens > 50000 maximum"}})
    server.reply(delta("stop", content="hi"), counts(9000))
    await say(ui, s)
    assert (
        s.report == "hi"
        and 41_000 <= window() < 70_000
        and ui.of("session")[-1]["session"]["window"] == window()
    )
    server.reply(delta("stop", content="hi"), counts(90_000))
    await say(ui, s)
    assert window() == known  # it does take more
    s.refused = ("one/a", known, 5000)
    assert (
        window() == 5000 and (await ui.ask("set", model="one/a")) and window() == known
    )  # you begin anew with it


async def test_another_key_is_tried_at_once(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    server.refuse(429, {"error": {"message": "slow down"}}, retry_after="40")
    server.reply(delta("stop", content="hi"))
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    await ui.ask("login", provider="one", key="sk-another-key")
    await until(lambda: s.report == "hi")
    assert server.requests[-1]["headers"]["authorization"] == "Bearer sk-another-key"


async def test_you_see_when_it_is_asked_again(lane):
    """Not the old error for as long as the provider takes to answer."""
    sup, s, ui, server = await lane()
    sup.settings["retry"]["baseDelayMs"] = 300
    server.refuse(503, BUSY)
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    server.reply("")
    server.hang = True
    await until(lambda: len(server.requests) == 2)
    assert not waits(ui) and not any(b.get("note") for b in s.blocks.values())


async def test_another_model_takes_only_the_turn_with_it(lane, tmp_path):
    """The new model has limits and a price of its own, and a question beside the turn stays with the model it was meant for."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    sup.settings["spendingCap"] = 50
    for _ in range(2):
        server.refuse(529, BUSY, retry_after="1")
    for _ in range(2):
        server.reply(delta("stop", content="hi"), counts(1000))
    aside = {"messages": [{"role": "user", "content": "aside: 1+1"}], "tools": [], "model": "one/a", "thinking": None}  # fmt: skip
    side = asyncio.create_task(sup._model(s, {"body": aside}))
    ui.send("user", text="go")
    await until(lambda: len(server.requests) == 2)
    await ui.ask("set", model="one/b")
    await until(lambda: "hi" in texts(s) and s.status == "idle")
    assert (await side)["message"]["model"] == "one/a" and s.used[0] == "one/b"
    sent = [(b["model"], b["max_completion_tokens"], "aside" in str(b["messages"])) for b in (r["body"] for r in server.requests)]  # fmt: skip
    assert sorted(sent) == [("a", 2000, False), ("a", 2000, True), ("a", 2000, True), ("b", 50000, False)]
    server.refuse(529, BUSY, retry_after="40")
    server.reply(delta("stop", content="for nothing"), counts(1000))
    spent = sup.spent
    ui.send("user", text="go")
    await until(lambda: waits(ui))
    await ui.ask("set", model="own/free")  # now, not after the 40 s
    await until(lambda: "for nothing" in texts(s) and s.status == "idle")
    assert sup.spent == spent > 0 == sup.reserved == sup.top(s).held


async def test_a_price_that_a_call_waits_for(lane, tmp_path):
    """With a cap nothing runs of which nobody knows what it costs."""
    sup, s, ui, server = await lane("own/r1")
    put(tmp_path, server)
    await ui.ask("set", cap=5)
    ui.send("user", text="go")
    await until(lambda: any("no price is known for r1" in (m.get("note") or "") for m in ui.of("delta")))
    assert s.status == "working" and not server.requests
    data = json.loads((tmp_path / "home/models.json").read_text())["providers"]
    server.reply(delta("stop", content="hi"))
    data["own"]["modelOverrides"] = {"r1": {"cost": dict.fromkeys(PRICE, 0)}}
    write(tmp_path / "home/models.json", data)
    await until(lambda: s.status == "idle" and texts(s))


async def test_choosing_a_model(lane, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        # only a level at the end is pi's name:level
        await ui.ask("set", settings={"enabledModels": ["own/r1:free", "one/b:high"]})
        for name in "one/b", "own/r1:free":
            await pilot.press("ctrl+p")
            await until(lambda name=name: s.model == name)
        await ui.ask("set", settings={"enabledModels": ["nosuch/*"]})
        await until(lambda: app.settings["enabledModels"] == ["nosuch/*"])
        await pilot.press("ctrl+p")
        await until(lambda: any("nosuch/*" in x for x in notes(app)))
        await pilot.press("ctrl+l")
        await until(lambda: app.screen.query("Input"))
        await pilot.press(*"claude", "enter")
        await until(lambda: s.model != "own/r1:free")
        assert s.model.startswith("openrouter/")  # the one with a key
        await type_(app, pilot, "/model one/b!")
        await until(lambda: "model one/b" in notes(app))
        assert sup.default_model() == "one/b"
        (sup.root / ".lane/settings.json").write_text('{"defaultProvider": "one", "defaultModel": "a"}')
        config.trust(sup.root)
        await type_(app, pilot, "/model one/b!")
        await until(lambda: any("default of this project" in x for x in notes(app)))


async def test_the_same_model_of_two_providers(lane, tmp_path):
    """The status line says whose it is, but only if there is a choice."""
    sup, s, ui, server = await lane("one/a")
    base = {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY}
    write(tmp_path / "home/models.json", {
        "one": {**base, "models": [{"id": "a"}, {"id": "b"}]}, "two": {**base, "models": [{"id": "a"}]},
        "three": {**base, "apiKey": "$NO_SUCH_KEY", "models": [{"id": "b"}]},
    })  # fmt: skip
    async with Run(sup) as (app, pilot):
        await until(lambda: " one/a" in status(app))
        await type_(app, pilot, "/model two/a")
        await until(lambda: " two/a" in status(app))
        await type_(app, pilot, "/model one/b")
        await until(lambda: " b" in status(app) and "one/b" not in status(app))
        await type_(app, pilot, "/model three/b")
        await until(lambda: any("no key for three: /login three" in n for n in notes(app)))


async def test_levels_that_models_json_has_got_since(lane, tmp_path):
    sup, s, ui, server = await lane("one/plain")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        await pilot.press("alt+t")
        await until(lambda: notes(app) == ["this model has no thinking levels"])
        put(tmp_path, server, **THINKS)
        await pilot.press("alt+t")
        await until(lambda: "plain • high" in status(app))


async def test_lane_again_after_a_change_in_models_json(lane, tmp_path):
    """What the change brings comes after the first picture of everything, which `lane` waits for."""
    sup, s, ui, server = await lane("one/plain")
    put(tmp_path, server)
    sup.find_model("one/a")
    put(tmp_path, server, **THINKS)
    await cli.first(sup.socket, None, False)


async def test_a_list_begins_with_what_is_now_and_each_key_counts(lane, tmp_path, monkeypatch):
    """Open the list and press Enter: nothing has changed. A key held down, or pressed before lane has answered, goes on from where the one before it led."""
    sup, s, ui, server = await lane("one/b")
    put(tmp_path, server, **THINKS)
    async with Run(sup) as (app, pilot):
        await type_(app, pilot, "/thinking high")
        await until(lambda: s.public()["thinking"] == "high")
        for line in "/model", "/thinking", "/theme":
            before = s.model, s.thinking, app.theme
            await type_(app, pilot, line)
            await until(lambda: len(app.screen_stack) == 2)
            await pilot.pause()
            box = app.screen.query_one(Choices)
            assert "   now" in box.render_line(box.at - box.top).text
            await pilot.press("enter")
            await until(lambda: len(app.screen_stack) == 1)
            assert (s.model, s.thinking, app.theme) == before
        levels = s.public()["levels"]
        for _ in range(3):
            app.press("alt+t")
        await until(
            lambda: (
                s.public()["thinking"] == levels[(levels.index("high") + 3) % len(levels)]
                and not app.stepping.locked()
            )
        )
        app.settings["enabledModels"] = ["one/*"]
        names = [f"one/{m['id']}" for m in sup.registry.list() if m["provider"] == "one"]
        for _ in range(2):
            app.press("ctrl+p")
        await until(
            lambda: s.model == names[(names.index("one/b") + 2) % len(names)] and not app.stepping.locked()
        )


async def test_keys_from_the_command_line(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    data = json.loads((tmp_path / "home/models.json").read_text())["providers"]
    # without models, as for an MCP server that uses its key
    acme = {"baseUrl": server.url, "api": "openai-completions"}
    write(tmp_path / "home/models.json", {**data, "acme": acme})
    key = lambda: sup.registry.key({"provider": "acme"})
    async with Run(sup) as (app, pilot):
        for line in "/login Acme", "/logout Acme":
            await type_(app, pilot, line)
            await until(lambda: notes(app) and "did you mean acme?" in notes(app)[-1])
            app.clear_notifications()
        assert len(app.screen_stack) == 1  # it did not ask for a key
        await type_(app, pilot, "/login acme")
        await until(lambda: len(app.screen_stack) == 2)
        await pilot.press(*"sk-1", "enter")
        await until(lambda: key() == "sk-1")
        await type_(app, pilot, "/logout acme")
        await until(lambda: key() is None)
        await type_(app, pilot, "/cap nan")
        await until(lambda: any("not an amount" in x for x in notes(app)))
        assert sup.settings["spendingCap"] is None


async def test_a_conversation_whose_model_is_gone(lane, tmp_path):
    sup, s, ui, server = await lane("one/b")
    put(tmp_path, server)
    await ui.ask("set", model="one/a")
    ui.send("bash", session="main", text="echo hand")
    await until(lambda: any(b.get("output") == "hand" for b in s.blocks.values()))
    await ui.ask("end", session="main")
    assert sup.new(resume=True).model == "one/a"  # also without an answer of it
    await ui.ask("end", session="main")
    one = {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY, "models": [{"id": "b"}]}
    write(tmp_path / "home/models.json", {"one": one})
    sup.save({"defaultProvider": "one", "defaultModel": "b"})
    said = lambda: [m["text"] for m in ui.of("notify") if "one/a is not there" in m["text"]]
    for _ in range(2):  # it is told once: from then on it has this one
        assert sup.new(resume=True).model == "one/b"
        await until(lambda: len(said()) == 1 and "goes on with another model" in said()[0])
        await ui.ask("end", session="main")
    sup.save({"defaultProvider": "one", "defaultModel": "a"})
    sup.new("fresh")  # nobody says that there is another one, but how to choose it
    await until(lambda: len(said()) == 2 and "goes on" not in said()[1] and "/model" in said()[1])
