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
from lane.providers import APIS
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
    server.refuse(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}})
    server.reply(delta("stop", content="end"))
    await say(ui, s)
    assert texts(s) == ["one", "two", "end"] and s.report == "end" and len(server.requests) == 6
    sent = server.requests[-1]["body"]["messages"][2:]
    assert [m["content"] for m in sent if m["role"] == "tool"] == [
        "[ok, no output]",
        "1",
    ] and "half" not in str(sent)
    told = [m for m in ui.of("delta") if m.get("note")]
    assert len(told) == 3 and all(
        m["note"].endswith("Trying again")
        and "send the message" not in m["note"]
        and abs(m["again"] - time.time()) < 60
        for m in told
    )


async def test_you_see_that_the_notes_need_several_tries(lane):
    sup, s, ui, server = await lane()
    for x in "abcd":
        server.reply(delta("stop", content=x))
        await say(ui, s, "word " * 12000)
    server.refuse(500, {"error": {"message": "server is down"}})
    server.reply(delta("stop", content="Goal"))
    ui.send("command", session=s.name, line="/compact")
    await until(lambda: "Goal" in texts(s, "notice"))
    notes = [
        m
        for m in ui.of("delta")
        if m["block"] == next(b["id"] for b in s.blocks.values() if b["kind"] == "notice")
    ]
    assert (
        "server is down" in notes[0]["note"] and [*notes[1]] == ["op", "session", "block"] and len(notes) == 2
    )  # it answers, so the note goes


async def test_what_came_of_an_answer_that_broke_off_stays(lane):
    sup, s, ui, server = await lane()
    for _ in range(4):
        server.reply(delta(content="The answer is forty-"))
    await say(ui, s)
    assert s.status == "failed" and s.trouble == "network" and "broke off" in s.report
    assert [b["md"] for b in s.blocks.values() if b["kind"] == "text"] == ["The answer is forty-"]
    server.reply(delta("stop", content="two"))
    await say(ui, s, "go on")
    assert [m["content"] for m in server.requests[-1]["body"]["messages"][-2:]] == [
        "The answer is forty-",
        "go on",
    ] and s.status == "idle"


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


async def test_an_empty_reply_does_not_report_an_older_one(lane):
    sup, s, ui, server = await lane()
    server.reply(delta("stop", content="the old answer"))
    await say(ui, s)
    server.reply(delta("stop"))
    await say(ui, s)
    assert s.report == ""
    server.reply(delta("stop", content="new"))
    await say(ui, s)
    assert s.report == "new" and [m["role"] for m in server.requests[-1]["body"]["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
        "user",
    ]


async def test_stop_in_a_stream_and_while_waiting(lane):
    sup, s, ui, server = await lane()
    server.hang = True
    server.reply(delta(content="par"), call("1"))
    ui.send("user", session=s.name, text="go")
    await until(lambda: any(m.get("tool") for m in ui.of("delta")))
    ui.send("stop", session=s.name)
    await asyncio.wait_for(server.closed.wait(), 2)
    await until(lambda: s.status == "stopped")
    server.hang = False
    server.refuse(429, {"error": {"message": "x"}}, retry_after="30")
    ui.send("user", session=s.name, text="go")
    await until(lambda: any(m.get("note") for m in ui.of("delta")))
    why = lambda ui: [(b["note"], b["again"]) for b in ui.of("state")[0]["blocks"]["main"] if "note" in b]
    [(note, again)] = why(await Ui.open(sup))  # who comes back meanwhile sees it, too
    assert "too many requests" in note and 25 < again - time.time() <= 60
    begun = time.time()
    ui.send("stop", session=s.name)
    await until(lambda: s.status == "stopped")
    assert not why(await Ui.open(sup)) and "Trying again" not in (s.dir / "blocks.jsonl").read_text()
    assert time.time() - begun < 2 and len(server.requests) == 2


async def test_a_message_that_a_restart_leaves_without_an_answer(lane):
    sup, s, ui, server = await lane()
    server.refuse(503, {"error": {"message": "busy"}}, retry_after="30")
    ui.send("user", text="go")
    await until(lambda: any(m.get("note") for m in ui.of("delta")))
    ui.send("restart")
    await until(lambda: any("restarted" in x for x in texts(s, "notice")) and s.status == "idle")
    assert "stopped" in texts(s, "notice")


async def test_a_corrected_models_json_counts_at_once(lane, tmp_path):
    sup, s, ui, server = await lane()
    path = tmp_path / "home/models.json"
    good = path.read_text()
    path.write_text(good.replace(server.url, "http://127.0.0.1:1"))
    await say(ui, s)
    assert s.status == "failed" and "Check the network and baseUrl" in s.report
    path.write_text(good[:-1])
    await say(ui, s)
    assert s.status == "failed" and any("not valid JSON" in m["text"] for m in ui.of("notify"))
    path.write_text(good)
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    assert s.report == "ok" and s.status == "idle"


async def test_a_running_conversation_follows_the_files(lane, tmp_path):
    sup, s, ui, server = await lane("deepseek/deepseek-flash")
    path, told = (
        tmp_path / "home/models.json",
        lambda: len([m for m in ui.of("notify") if "not valid JSON" in m["text"]]),
    )
    good, limits = path.read_text(), "from lane.live import state; print(state.config['limits']['context'])"
    for n in (1, 2):  # the same mistake is told again
        path.write_text(good[:-1])
        server.reply(delta("stop", content="ok"))
        await say(ui, s)
        assert s.report == "ok" and told() == n  # still at the user's own server
        sup.load_models()  # as after /trust
        assert sup.find_model("deepseek/deepseek-flash")["baseUrl"] == server.url
        path.write_text(good)
        sup.find_model("local/m")
    d = json.loads(good)
    d["providers"]["deepseek"]["models"] = [{"id": "deepseek-flash", "contextWindow": 50000}]
    path.write_text(json.dumps(d))
    server.reply(call("1"), delta("tool_calls"))
    server.reply(call(limits, "call_1"), delta("tool_calls"))
    server.reply(
        delta("stop"),
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 90000,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 80000},
            },
        },
    )
    before = dict(s.usage)
    await say(ui, s)
    assert "50000" in str([b.get("output") for b in s.blocks.values()])
    assert (
        s.context == 90000 and s.usage["cached"] - before["cached"] == 80000
    )  # what the provider counted, also if the reply is empty


async def test_trust_brings_the_models_of_the_project(lane, tmp_path):
    sup, s, ui, server = await lane()
    write(
        sup.home / "models.json",
        {"local": {"models": [{"id": "m", "contextWindow": 50000}, {"id": "bad", "input": 1}]}},
    )
    await ui.ask("trust")
    await until(lambda: any('"input" has the wrong kind' in m["text"] for m in ui.of("notify")))
    server.reply(
        call("from lane.live import state; print(state.config['limits']['context'])"), delta("tool_calls")
    )
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    assert "50000" in str([b.get("output") for b in s.blocks.values()])


async def test_compaction_follows_the_model(lane, tmp_path):
    home, local = tmp_path / "home", {"baseUrl": "http://x", "api": "openai-completions", "apiKey": "none"}
    write(
        home / "models.json",
        {"local": {**local, "models": [{"id": "m"}, {"id": "a/big", "contextWindow": 200000}]}},
    )
    (home / "settings.json").write_text(
        json.dumps(
            {
                "compaction": {
                    "keepRecentTokens": 30000,
                    "modelOverrides": {"local/a/big": {"reserveTokens": 60000}, "big": {"reserveTokens": 1}},
                }
            }
        )
    )
    sup, s, ui, server = await lane()

    async def limits():
        calls = lambda: [b for b in s.blocks.values() if b["kind"] == "tool" and b["state"] == "done"]
        n = len(calls())
        ui.send("python", session=s.name, text="from lane.live import compact\ncompact.limits()")
        await until(lambda: len(calls()) > n)
        return calls()[-1]["output"]

    assert await limits() == "{'on': True, 'at': 111616, 'keep': 30000}"  # 128000 - 16384
    await ui.ask("set", session=s.name, model="big")
    assert await limits() == "{'on': True, 'at': 140000, 'keep': 30000}"
    await ui.ask("set", session=s.name, model="local/m")
    assert await limits() == "{'on': True, 'at': 111616, 'keep': 30000}"


async def test_the_reply_gets_the_room_that_the_provider_counted(lane, tmp_path):
    """Else a server that adds max_tokens to the input refuses long before the conversation is shortened."""
    sup, s, ui, server = await lane()
    write(
        tmp_path / "home/models.json",
        {
            "local": {
                "baseUrl": server.url,
                "api": "openai-completions",
                "apiKey": "none",
                "models": [{"id": "m", "maxTokens": 100000}],
            }
        },
    )
    server.reply(
        delta("stop", content="a"), {"choices": [], "usage": {"prompt_tokens": 60000, "completion_tokens": 0}}
    )
    server.reply(delta("stop", content="b"))
    await say(ui, s)
    await say(ui, s, "next")
    first, second = (r["body"]["max_completion_tokens"] for r in server.requests)
    assert first == 100000 and 128000 - 60000 * 1.15 - 200 < second < 128000 - 60000 * 1.15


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


@pytest.mark.parametrize("wrong", [["claude-small"], [{"provider": "anthropic"}], "x"])
async def test_wrong_fallbacks_do_not_keep_the_interface_out(lane, tmp_path, wrong):
    sup, s, ui, server = await lane("ant/c")
    good = {
        "baseUrl": server.url,
        "api": "anthropic-messages",
        "apiKey": KEY,
        "models": [{"id": "c", "reasoning": True}],
    }
    write(tmp_path / "home/models.json", {"ant": good})
    server.reply(*anthropic())
    server.refuse(400, {"error": {"message": "enough"}})
    await say(ui, s)
    good["models"][0]["compat"] = {"allowedFallbackModels": wrong}
    write(tmp_path / "home/models.json", {"ant": good})
    await ui.ask("set", session=s.name, thinking="low")
    late = await asyncio.wait_for(Ui.open(sup), 5)
    assert late.of("state") and "allowedFallbackModels" in str(sup.registry.problems)


async def test_a_name_keeps_its_model(lane, tmp_path):
    sup, *_ = await lane()
    sup.settings["defaultProvider"], sup.settings["defaultModel"] = (
        "openrouter",
        "anthropic/claude-opus-5",
    )  # an id with a "/"
    assert sup.new("routed").model == "openrouter/anthropic/claude-opus-5"
    sup.settings["defaultModel"] = "local/m"
    assert sup.default_model() == "local/m"  # of another provider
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
    assert len(waits) == 6 == len({round(w, 3) for w in waits}) and 5 <= min(waits) <= max(waits) <= 10


async def test_a_provider_that_wants_an_hour_is_not_asked_again(lane):
    sup, s, ui, server = await lane()
    server.refuse(429, {"error": {"message": "x"}}, retry_after="3600")
    ui.send("user", session=s.name, text="go")
    await until(lambda: s.status == "failed")
    assert len(server.requests) == 1 and "Wait 60 min" in s.report


def always(server, answer):
    """The server gives answer(body), a function that says server.reply() or server.refuse(), to all requests."""
    queue = server.replies

    def pop(_):
        answer(server.requests[-1]["body"])
        return queue.pop()

    server.replies = types.SimpleNamespace(append=queue.append, pop=pop)


@pytest.mark.parametrize(
    "status, others, ends",
    [(503, False, "failed"), (429, False, "failed"), (503, True, "failed"), (429, True, "idle")],
)
async def test_time_decides_when_lane_stops_trying(lane, monkeypatch, status, others, ends):
    """A limit that lets others through is no failure; an error that only this request has is one."""
    monkeypatch.setattr(sv, "PATIENCE", 0.5)
    sup, s, ui, server = await lane()
    del sup.settings["retry"]["maxRetries"]
    other, began = sup.new("other"), time.monotonic()
    other.model = s.model
    await until(lambda: other.status == "idle")
    sup.settings["retry"]["baseDelayMs"] = 50

    def answer(body):
        if "mine" in str(body["messages"][-1]["content"]) and time.monotonic() < began + 2.5:
            server.refuse(status, BUSY)
        else:
            server.reply(delta("stop", content="hi"))

    always(server, answer)
    ui.send("user", session=s.name, text="mine")
    while others and s.status in ("idle", "working") and time.monotonic() < began + 3.5:
        await say(ui, other)
    await until(lambda: s.status == ends, 5)
    assert (time.monotonic() - began > 2.5) == (ends == "idle") and len(server.requests) > 3


async def test_a_wait_that_does_not_fit_any_more(lane, monkeypatch):
    sup, s, ui, server = await lane()
    monkeypatch.setattr(sv, "PATIENCE", 1.5)
    always(server, lambda body: server.refuse(429, {"error": {"message": "x"}}, retry_after="1"))
    await say(ui, s)
    assert s.status == "failed" and len(server.requests) == 2 and "Wait 1 s, then" in s.report


async def test_a_provider_plugin_in_a_session(lane, tmp_path, monkeypatch):
    monkeypatch.setitem(APIS, "mine", None)  # taken out again afterwards
    sup, s, ui, _ = await lane()
    code = """
turns = []
async def stream(model, body, key, emit, *, timeout=300):
    turns.append(body)
    if len(turns) == 1:
        emit("text", "hal")
        return {"message": {"content": "half", "tool_calls": [{"name": "python", "arguments": {"code": "print(6 * 7)"}}]}}
    if len(turns) == 2:
        raise KeyError("oops " + key)
    return {"message": {"content": body["messages"][-1]["content"] + "!"}}
register("mine", stream)
register_provider("own", {"baseUrl": "http://x", "api": "mine", "apiKey": "secret-123456", "models": [{"id": "m"}]})
"""
    path = tmp_path / "home/providers/own.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text(code)
    s.model = "own/m"
    await say(ui, s)
    assert "KeyError" in str(s.trouble or s.report) + str(s.blocks) and "secret-123456" not in str(
        s.blocks
    ) + str(ui.got)
    assert "42" in str([b.get("output") for b in s.blocks.values()])
    await say(ui, s, "again")
    assert s.status == "idle" and "again" in s.report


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


async def test_another_model_while_the_provider_is_busy(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    sup.settings["spendingCap"] = 50
    server.refuse(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}}, retry_after="40")
    server.reply(
        delta("stop", content="hi"),
        {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 100}},
    )
    ui.send("user", text="go")
    await until(lambda: any(m.get("note") for m in ui.of("delta")))
    await ui.ask("set", model="own/free")  # now, not after the 40 s
    await until(lambda: "hi" in texts(s) and s.status == "idle")
    assert [r["body"]["model"] for r in server.requests] == ["a", "free"] and s.used[0] == "own/free"
    assert (
        sup.spent == sup.reserved == sup.top(s).held == 0
    )  # at the price of the new one, which costs nothing and so needs no room under the cap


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


async def test_half_an_answer_stays_whatever_comes_of_the_next_tries(lane):
    sup, s, ui, server = await lane()
    server.reply(delta(content="The first reason is"))
    server.refuse(401, {"error": {"message": "no"}})
    await say(ui, s)
    assert texts(s) == ["The first reason is"] and texts(s, "notice")[-1].startswith(
        "turn failed: local did not accept"
    )
    sup.settings["retry"]["baseDelayMs"] = 9_000
    server.reply(delta(content="The second one"))
    ui.send("user", text="go on")
    await until(lambda: waits(ui))
    assert not any(m.get("reset") for m in ui.of("delta"))  # you can read it while it waits
    ui.send("stop")
    await until(lambda: s.status == "stopped")
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    assert [m["content"] for m in server.requests[-1]["body"]["messages"] if m["role"] == "assistant"] == [
        "The first reason is",
        "The second one",
    ]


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


async def test_going_back_while_the_notes_are_written_leaves_nothing_of_it(lane):
    sup, s, ui, server = await lane()
    await long(ui, s, server)
    sup.settings["retry"]["baseDelayMs"] = 300
    server.refuse(503, BUSY)
    ui.send("command", session=s.name, line="/compact")
    await until(lambda: waits(ui))
    [id] = (b["id"] for b in s.blocks.values() if b["kind"] == "notice")
    await ui.ask("back", session=s.name, block=next(b["id"] for b in s.blocks.values() if b.get("md") == "b"))
    n = len(ui.got)
    await until(lambda: not s.calls)  # nobody needs them any more
    server.reply(delta("stop", content="d"))
    await say(ui, s)
    assert texts(s)[-1] == "d" and id not in s.blocks and id not in str(ui.got[n:])


async def test_another_model_takes_only_the_turn_with_it(lane, tmp_path):
    """The new model has limits of its own, and a question beside the turn stays with the model it was meant for."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    sup.settings["retry"]["baseDelayMs"], sup.settings["spendingCap"] = 300, 50
    for _ in range(2):
        server.refuse(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}})
    for _ in range(2):
        server.reply(
            delta("stop", content="hi"),
            {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 100}},
        )
    side = asyncio.create_task(
        sup._model(
            s,
            {
                "body": {
                    "messages": [{"role": "user", "content": "aside: 1+1"}],
                    "tools": [],
                    "model": "one/a",
                    "thinking": None,
                }
            },
        )
    )
    ui.send("user", text="go")
    await until(lambda: len(server.requests) == 2)
    await ui.ask("set", model="one/b")
    await until(lambda: "hi" in texts(s) and s.status == "idle")
    assert (await side)["message"]["model"] == "one/a" and s.used[0] == "one/b"
    bodies = [r["body"] for r in server.requests]
    assert sorted(
        (b["model"], b["max_completion_tokens"], "aside: 1+1" in str(b["messages"])) for b in bodies
    ) == [("a", 2000, False), ("a", 2000, True), ("a", 2000, True), ("b", 50000, False)]


async def test_a_cap_and_a_model_without_a_price(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    sup.settings["retry"]["baseDelayMs"] = 300
    await ui.ask("set", cap=5)
    server.refuse(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}})
    ui.send("user", text="go")
    await until(lambda: any(m.get("note") for m in ui.of("delta")))
    await ui.ask("set", model="own/r1")
    await until(lambda: any("no price is known for r1" in (m.get("note") or "") for m in ui.of("delta")))
    assert s.status == "working" and len(server.requests) == 1 and s.used is None  # neither has read anything
    data = json.loads((tmp_path / "home/models.json").read_text())["providers"]
    free = {
        "r1": {"cost": dict.fromkeys(PRICE, 0)},
        "r1:free": {"cost": {"input": 0}},
        "free": {"cost": {"output": 3}},
    }
    server.reply(delta("stop", content="hi"))
    write(tmp_path / "home/models.json", {**data, "own": {**data["own"], "modelOverrides": free}})
    assert [bool(sup.find_model(f"own/{x}").get("free")) for x in free] == [True, False, False]
    await until(lambda: s.status == "idle" and texts(s))  # it has one now, and the call that waited goes on


@pytest.mark.parametrize(
    "wanted, first",
    [
        (["one/a", "own/qwen3:8b"], "own/qwen3:8b"),
        (["own/r1:free"], "own/r1:free"),
        (["one/b:high"], "one/b"),
    ],
)
async def test_ctrl_p_and_names_with_a_colon(lane, tmp_path, wanted, first):
    """Only a level at the end is pi's name:level."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    await ui.ask("set", settings={"enabledModels": wanted})
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+p")
        await until(lambda: notes(app))
        assert s.model == first
        await ui.ask("set", settings={"enabledModels": ["nosuch/*"]})
        await until(lambda: app.settings["enabledModels"] == ["nosuch/*"])
        await pilot.press("ctrl+p")
        await until(lambda: any("nosuch/*" in x for x in notes(app)))
        assert s.model == first


async def test_the_same_model_of_two_providers(lane, tmp_path):
    """The status line says whose it is, but only if there is a choice."""
    sup, s, ui, server = await lane("one/a")
    base = {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY}
    write(
        tmp_path / "home/models.json",
        {
            "one": {**base, "models": [{"id": "a"}, {"id": "b"}]},
            "two": {**base, "models": [{"id": "a"}]},
            "three": {**base, "apiKey": "$NO_SUCH_KEY", "models": [{"id": "b"}]},
        },
    )
    async with Run(sup) as (app, pilot):
        await until(lambda: " one/a" in status(app))
        await type_(app, pilot, "/model two/a")
        await until(lambda: " two/a" in status(app))
        await type_(app, pilot, "/model one/b")
        await until(lambda: " b" in status(app) and "one/b" not in status(app))


async def test_levels_that_models_json_has_got_since(lane, tmp_path):
    sup, s, ui, server = await lane("one/plain")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        await pilot.press("alt+t")
        await until(lambda: notes(app) == ["this model has no thinking levels"])
        put(tmp_path, server, **THINKS)
        await pilot.press("alt+t")
        await until(lambda: "plain • high" in status(app))
        put(tmp_path, server)
        sup.find_model("one/a")  # as any agent does with its next step
        await until(lambda: "plain" in status(app) and "plain •" not in status(app))
        put(tmp_path, server, **THINKS)
        await type_(app, pilot, "/thinking")
        await until(lambda: len(app.screen_stack) == 2)


async def test_lane_again_after_a_change_in_models_json(lane, tmp_path):
    """What the change brings comes after the first picture of everything, which `lane` waits for."""
    sup, s, ui, server = await lane("one/plain")
    put(tmp_path, server)
    sup.find_model("one/a")
    put(tmp_path, server, **THINKS)
    await cli.first(sup.socket, None, False)


async def test_the_picker_prefers_models_with_a_key(lane, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        await pilot.press("ctrl+l")
        await until(lambda: app.screen.query("Input"))
        await pilot.press(*"claude", "enter")
        await until(lambda: s.model != "one/a")
        assert s.model.startswith("openrouter/")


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


async def test_a_model_without_a_key_says_so(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        await type_(app, pilot, "/model openrouter/anthropic/claude-sonnet-5")
        await until(lambda: any("there is no key for openrouter: /login openrouter" in n for n in notes(app)))


async def test_commands_say_what_is_wrong_before_they_ask(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        for line, text in (
            ("/login OpenAI", "there is no provider 'OpenAI'; did you mean openai?"),
            ("/logout OpenAI", "there is no provider 'OpenAI'; did you mean openai?"),
            ("/logout", "Usage: /logout provider"),
            ("/cap inf", "not an amount: inf"),
            ("/cap -inf", "not an amount: -inf"),
            ("/cap nan", "not an amount: nan"),
            ("/cap -5", "not an amount: -5"),
        ):
            await type_(app, pilot, line)
            await until(lambda: text in notes(app))
        assert len(app.screen_stack) == 1 and sup.settings["spendingCap"] is None
        data = json.loads((tmp_path / "home/models.json").read_text())["providers"]
        write(
            tmp_path / "home/models.json",
            {**data, "acme": {"baseUrl": server.url, "api": "openai-completions"}},
        )  # without models, as for an MCP server that uses its key
        await type_(app, pilot, "/login acme")
        await until(lambda: len(app.screen_stack) == 2)
        await pilot.press(*"sk-1", "enter")
        await until(lambda: "key for acme stored" in notes(app))


async def test_a_default_that_the_project_covers(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    async with Run(sup) as (app, pilot):
        await type_(app, pilot, "/model one/b!")
        await until(lambda: "model one/b" in notes(app))
        (sup.root / ".lane/settings.json").write_text('{"defaultProvider": "one", "defaultModel": "a"}')
        config.trust(sup.root)
        await type_(app, pilot, "/model one/b!")
        await until(
            lambda: "model one/b; new conversations here begin with the default of this project" in notes(app)
        )
        (sup.root / ".lane/settings.json").write_text('{"defaultThinkingLevel": "low", "theme": "nord"}')
        await type_(app, pilot, "/thinking high!")
        await until(
            lambda: any(
                n.startswith("thinking: ")
                and n.endswith("; new conversations here begin with the default of this project")
                for n in notes(app)
            )
        )
        await type_(app, pilot, "/theme dracula!")
        await until(
            lambda: "this project has a theme of its own, which counts here when lane starts" in notes(app)
        )
        assert (
            app.theme == "dracula" and config.read_json(tmp_path / "home/settings.json")["theme"] == "dracula"
        )


async def test_a_model_without_an_answer_is_there_again(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    await ui.ask("set", model="one/b")
    ui.send("bash", session="main", text="echo hand")
    await until(lambda: any(b.get("output") == "hand" for b in s.blocks.values()))
    await ui.ask("end", session="main")
    assert sup.new(resume=True).model == "one/b"


async def test_a_conversation_whose_model_is_gone(lane, tmp_path):
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    await ui.ask("end", session="main")
    write(
        tmp_path / "home/models.json",
        {"one": {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY, "models": [{"id": "b"}]}},
    )
    sup.save({"defaultProvider": "one", "defaultModel": "b"})
    said = lambda: [m["text"] for m in ui.of("notify") if "goes on with another model" in m["text"]]
    copy, _ = await sup.fork("main")
    await until(lambda: said() == [f"{copy.name} goes on with another model: one/a is not there any more"])
    for _ in range(2):  # it is told once: from then on it has this one
        assert sup.new(resume=True).model == "one/b"
        await until(lambda: said()[1:] == ["main goes on with another model: one/a is not there any more"])
        await ui.ask("end", session="main")
    await ui.ask("set", session=copy.name, model="one/b")
    await ui.ask("end", session=copy.name)
    sup.given["defaultModel"] = "b"  # with --model you have chosen another one yourself
    write(
        tmp_path / "home/models.json",
        {
            "one": {
                "baseUrl": server.url,
                "api": "openai-completions",
                "apiKey": KEY,
                "models": [{"id": "b"}, {"id": "c"}],
            }
        },
    )
    sup.new(copy.name, resume=True)
    await ui.ask("models")
    assert len(said()) == 2


async def test_a_default_that_is_gone(lane, tmp_path):
    """Nobody says that there is another one, but how to choose it."""
    sup, s, ui, server = await lane("one/a")
    put(tmp_path, server)
    server.reply(delta("stop", content="ok"))
    await say(ui, s)
    await ui.ask("end", session="main")
    write(
        tmp_path / "home/models.json",
        {"one": {"baseUrl": server.url, "api": "openai-completions", "apiKey": KEY, "models": [{"id": "b"}]}},
    )
    sup.save({"defaultProvider": "one", "defaultModel": "a"})
    sup.new(resume=True), sup.new("fresh")
    said = lambda: [m["text"].partition(" /model")[0] for m in ui.of("notify") if "model" in m["text"]]
    await until(lambda: said() == [f"{name} has no model: one/a is not there." for name in ("main", "fresh")])
