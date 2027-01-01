"""The thinking level: stored with each user message, changed without losing the provider's cache where that is possible."""

import asyncio
import json
import time

import pytest
from test_providers import ask, clean, models, server  # noqa: F401
from test_supervisor import Ui, start, texts, until  # noqa: F401
from test_ui import Run, say

from lane.core import past
from lane.providers import ProviderError, anthropic_messages, common, openai_responses, rereads

CLAUDE, GPT = "anthropic/claude-opus-5-6", "openai/gpt-6.3-astra"
SYSTEM = {"role": "system", "content": "sys"}
LINE = "[your thinking level: "


def user(text, level=None):
    return {"role": "user", "content": text, **({"thinking": level} if level else {})}


def said(text):
    return {"role": "assistant", "content": text}


CALL = {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "python", "arguments": "{}"}]}
RESULT = {"role": "tool", "tool_call_id": "t1", "name": "python", "content": "r"}


@pytest.fixture(autouse=True)
def nothing_refused():
    common.REFUSED.clear()
    yield
    common.REFUSED.clear()


def sent(model, *msgs, level):
    """(level on top, the conversation with marks as ("mark", level), the whole body)."""
    body, c = {"messages": [SYSTEM, *msgs], "tools": [], "thinking": level}, model.get("compat") or {}
    if model["api"] == "openai-responses":
        out = openai_responses.payload(model, body, c)
        rows = [
            ("mark", x["reasoning"]["effort"]) if x.get("type") == "configuration_update" else x
            for x in out.pop("input")
        ]
        return out["reasoning"]["effort"], rows, out
    out, betas = anthropic_messages.payload(model, body, c)
    rows = []
    for m in out.pop("messages"):
        assert m["role"] != "system" or m["content"] == []
        rows.append(
            ("mark", m["output_config"]["effort"])
            if m["role"] == "system"
            else json.loads(json.dumps(m).replace(', "cache_control": {"type": "ephemeral"}', ""))
        )
    assert ("mid-conversation-output-config-2026-07-01" in betas) == any(isinstance(x, tuple) for x in rows)
    return out.get("output_config", {}).get("effort"), rows, out


def marks(rows):
    return [(i, x[1]) for i, x in enumerate(rows) if isinstance(x, tuple)]


@pytest.mark.parametrize("name", [CLAUDE, GPT])
def test_a_change_keeps_everything_before_it(models, name):  # noqa: F811
    model, msgs, before = models.find(name), [], None
    for n, level in enumerate(["medium", "high", "high", "low"]):
        msgs.append(user(f"q{n}", level))
        top, rows, rest = sent(model, *msgs, level=level)
        assert top == "medium"
        if before:
            assert rows[: len(before[0])] == before[0] and rest == before[1]
        before = rows, rest
        msgs.append(said(f"a{n}"))
    assert [x for _, x in marks(rows)] == ["high", "low"] and rows[-2] == ("mark", "low")


@pytest.mark.parametrize("name", [CLAUDE, GPT])
def test_a_refused_level_does_not_stay(models, name):  # noqa: F811
    model = models.find(name)
    top, rows, _ = sent(
        model, user("1", "max"), user("2", "low"), level="low"
    )  # the very first one was refused
    assert (top, marks(rows)) == ("low", [])
    top, rows, _ = sent(model, user("1", "low"), said("a"), user("2", "max"), user("3", "low"), level="low")
    assert (top, marks(rows)) == ("low", [])
    top, rows, _ = sent(
        model, user("1", "low"), CALL, RESULT, user("2", "high"), level="high"
    )  # Esc in a tool loop, then a message
    assert top == "low" and rows[-2] == ("mark", "high")


def test_off_old_logs_and_hooks(models):  # noqa: F811
    haiku, opus = models.find("anthropic/claude-haiku-5-5"), models.find(CLAUDE)
    top, rows, rest = sent(haiku, user("1", "low"), said("a"), user("2", "off"), level="off")
    assert (top, marks(rows), rest["thinking"]) == (None, [], {"type": "disabled"})
    top, rows, _ = sent(
        haiku, user("1", "low"), said("a"), user("2", "off"), said("b"), user("3", "high"), level="high"
    )
    assert top == "low" and [x for _, x in marks(rows)] == ["high"]
    top, rows, _ = sent(opus, user("old"), said("a"), user("2", "high"), level="high")
    assert (top, marks(rows)) == ("high", [])
    top, rows, _ = sent(
        opus, user("1", "low"), said("a"), user("2", "high"), level="max"
    )  # a hook wants max for this request
    assert (top, marks(rows)) == ("max", [])
    older = models.find("anthropic/claude-sonnet-4-6")
    assert not any(
        isinstance(x, tuple)
        for x in sent(older, user("1", "low"), said("a"), user("2", "high"), level="high")[1]
    )


CHANGED = [SYSTEM, user("1", "low"), said("a"), user("2", "high")]
FINE = [
    ("message_start", {"message": {"usage": {"input_tokens": 5}}}),
    ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": "ok"}}),
    ("message_delta", {"delta": {"stop_reason": "end_turn"}}),
    ("message_stop", {}),
]


async def test_a_provider_that_refuses_the_marks_gets_the_plain_request_once(models, server):  # noqa: F811
    model = models.find(CLAUDE)
    server.refuse(
        400,
        {
            "error": {
                "type": "invalid_request_error",
                "message": "messages.2.output_config: Extra inputs are not permitted",
            }
        },
    )
    server.reply(*FINE)
    assert (await ask(model, CHANGED, thinking="high"))[0]["message"]["content"] == "ok"
    first, second = (r["body"] for r in server.requests)
    assert first["output_config"] == {"effort": "low"} and [m["role"] for m in first["messages"]] == [
        "user",
        "assistant",
        "system",
        "user",
    ]
    assert second["output_config"] == {"effort": "high"} and [m["role"] for m in second["messages"]] == [
        "user",
        "assistant",
        "user",
    ]
    assert "mid-conversation" not in server.requests[1]["headers"]["anthropic-beta"]
    server.reply(*FINE)
    await ask(model, CHANGED, thinking="high")  # it is not tried again, and the interface tells the cost
    assert (
        len(server.requests) == 3 and server.requests[2]["body"] == second and rereads(model, "low", "high")
    )


async def test_other_errors_are_not_blamed_on_the_marks(models, server):  # noqa: F811
    model = models.find(CLAUDE)
    server.refuse(401, {"error": {"type": "authentication_error", "message": "no"}})
    with pytest.raises(ProviderError):
        await ask(model, CHANGED, thinking="high")
    assert len(server.requests) == 1
    for _ in range(2):  # wrong for another reason: the plain request fails, too, and the marks stay in use
        server.refuse(400, {"error": {"type": "invalid_request_error", "message": "something else"}})
    with pytest.raises(ProviderError, match="something else"):
        await ask(model, CHANGED, thinking="high")
    assert len(server.requests) == 3 and not common.REFUSED
    server.refuse(400, {"error": {"type": "invalid_request_error", "message": "no marks were sent"}})
    with pytest.raises(ProviderError):
        await ask(model, CHANGED[:2], thinking="low")
    assert len(server.requests) == 4


async def test_openai_falls_back_and_others_never_see_the_level(models, server):  # noqa: F811
    model = models.find(GPT)
    server.refuse(
        400, {"error": {"message": "Invalid value: 'configuration_update'.", "type": "invalid_request_error"}}
    )
    done = {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}
    server.reply(
        {
            "type": "response.completed",
            "response": {"status": "completed", "output": [done], "usage": {"input_tokens": 5}},
        }
    )
    assert (await ask(model, CHANGED, thinking="high"))[0]["message"]["content"] == "ok"
    first, second = (r["body"] for r in server.requests)
    assert (
        first["input"][3] == {"type": "configuration_update", "reasoning": {"effort": "high"}}
        and first["reasoning"]["effort"] == "low"
    )
    assert len(second["input"]) == 4 and second["reasoning"]["effort"] == "high"


def test_what_costs_a_reread(models):  # noqa: F811
    opus, haiku, glm = (
        models.find(CLAUDE),
        models.find("anthropic/claude-haiku-5-5"),
        models.find("zai/glm-5.4"),
    )
    assert not rereads(opus, "low", "max") and rereads(haiku, "low", "off") and rereads(haiku, "off", "low")
    assert rereads(glm, "high", "max") and not rereads(glm, "high", "high")
    same = {**glm, "thinkingLevelMap": {"low": "high", "medium": "high"}}
    assert not rereads(same, "low", "medium") and rereads({**glm, "api": "of-a-plugin"}, "low", "high")


# -- in a session ----------------------------------------------------------------------------------------------

LEVELS = ["low", "high", "max"]
TURN = {"turn": {"thinking": "low"}, "config": {"limits": {"levels": LEVELS}}}


def choose(d, level):
    d.wire.send("config", config={"limits": {"levels": LEVELS}}, turn={"thinking": level})


def users(d):
    return [(m["content"], m.get("thinking")) for m in d.messages if m["role"] == "user"]


def test_the_level_changes_only_with_a_user_message(lane):
    def change(body):
        choose(d, "high")
        return {"python": "import time; time.sleep(0.3)"}

    cut = {"message": {"role": "assistant", "content": "half"}, "finish": "length", "usage": {}}
    d = lane([change, cut, "one", "two", "three"], **TURN)
    d.turn("a")
    d.turn("b")
    d.turn("c")
    assert [r["thinking"] for r in d.requests] == ["low", "low", "low", "high", "high"]
    texts = users(d)
    assert (
        texts[0] == ("a", "low") and texts[1][1] == "low" and LINE not in texts[1][0]
    )  # cut off at the limit
    assert texts[2:] == [(f"b\n\n{LINE}high]", "high"), ("c", "high")]


def test_a_model_without_levels_gets_no_line(lane):
    d = lane(["ok"], turn={"thinking": "off"}, config={"limits": {"levels": ["off"]}})
    d.turn("a")
    assert users(d) == [("a", None)]


def test_compaction_keeps_the_level_in_force(lane):
    d = lane(["one " * 3000], **TURN)
    d.turn("a")

    def compact(body):
        choose(d, "max")  # waits for the next turn, also when the conversation is shortened in between
        return {
            "python": "import time; time.sleep(0.3); from lane.api import compact; print(compact.compact(keep=0))"
        }

    d.script[:] = [compact, "two", "three"]
    d.turn("b")
    assert any("shortened" in b.get("text", "") for b in d.blocks.values())
    assert [r["thinking"] for r in d.requests] == ["low"] * 3
    assert [x[1] for x in users(d)] == ["low"] and LINE not in users(d)[0][0]
    d.turn("c")
    assert d.requests[-1]["thinking"] == "max" and users(d)[-1] == (f"c\n\n{LINE}max]", "max")


def test_the_level_stays_when_the_agent_changes_its_settings(lane):
    """turn.py, settings, is the place that the prompt names for "the 10 s"."""
    d = lane(
        [{"python": "edit(me.copy_of('turn'), '\"wait\": 10,', '\"wait\": 77,')"}, "end", "more"], **TURN
    )
    d.turn("go"), d.turn("and now")
    assert d.py("from lane.api import turn; turn.settings['wait']") == "77"
    assert users(d) == [("go", "low"), ("and now", "low")] and d.requests[-1]["thinking"] == "low"


@pytest.mark.parametrize("how", ["stop", "another choice"])
def test_what_a_timer_says_after_a_choice_is_not_part_of_it(lane, how):
    sleep = {
        "python": "import time; from lane.api import ui; me.thinking = 'high'; chosen = False; ui.status('chosen')\nwhile not chosen: time.sleep(0.02)"
    }
    d = lane([sleep, "one", "two", "three"], **TURN)
    d.handlers["think"] = lambda m: {"text": "x"}
    d.wire.send("user", text="go")
    d.wait_for(lambda: any(m.get("name") == "status" and m.get("value") == "chosen" for m in d.sent))
    d.py(
        "wake('the plan')\nloop.timer(0.05, lambda: wake('the deploy FAILED'))"
    )  # another cell of the same turn, and a timer
    time.sleep(0.2)
    if how == "stop":
        d.wire.send("stop")
    else:
        d.py("me.thinking = 'low'; chosen = True")
    d.wait_for(lambda: [m for m in d.sent if m["op"] == "status"][-1]["status"] in ("idle", "stopped"))
    d.turn("so?")
    assert "the deploy FAILED" in str(d.messages) and "the plan" not in str(users(d))


def test_a_timer_may_choose_a_level_and_say_what_for(lane):
    d = lane([{"python": "import time; time.sleep(1)"}, "one", "two"], **TURN)
    d.handlers["think"] = lambda m: choose(d, m["thinking"]) or {"text": "x"}
    d.py("def later():\n    me.thinking = 'high'\n    wake('prove it')\nloop.timer(0.3, later)")
    d.wire.send("user", text="go")
    d.wait_for(lambda: d.messages and d.messages[-1]["content"] == "two")
    assert users(d) == [("go", "low"), (f"[wake()] prove it\n\n{LINE}high]", "high")]


# -- with the supervisor ------------------------------------------------------------------------------------------

THINKER = {
    "provider": "demo",
    "id": "thinker",
    "api": "openai-completions",
    "baseUrl": "http://x",
    "contextWindow": 128000,
    "maxTokens": 8000,
    "cost": {"input": 2, "cacheRead": 1, "output": 3},
    "reasoning": True,
    "thinkingLevelMap": {"off": None, "minimal": None, "medium": None, "max": "max"},
}
OTHER = {**THINKER, "id": "other"}


def used(text, n=84000):
    return {"message": said(text), "finish": "stop", "usage": {"input": n, "output": 100}}


@pytest.fixture
def thinker(start, monkeypatch):  # noqa: F811
    async def go(scripts=None, **kw):
        sup = await start(scripts, **kw)
        monkeypatch.setattr(sup, "find_model", lambda name: OTHER if name and "other" in name else THINKER)
        return sup

    return go


def log(s):
    return [json.loads(x) for x in open(s.dir / "messages.jsonl")]


async def test_a_level_for_new_agents(thinker):
    seen = {}

    def note(who):
        return lambda body: seen.setdefault(who, []).append(body["thinking"]) or "ok"

    code = """
a = agent('x', name='kid', thinking='high')
b = agent('y', name='copy', thinking='max', fork=True)
c = agent('z', name='same')
for x in (a, b, c): x.wait(20)
from lane.api import oneshot
print(oneshot('q'), oneshot('q', thinking='max'))
for kw in ({'thinking': 'hgh'},):
    try: agent('bad', **kw)
    except Exception as e: print(e)
print(sorted(a.name for a in me.agents))"""
    sup = await thinker(
        {
            "main": [{"python": code, "wait": 60}, note("one"), note("one"), "done"],
            "kid": [note("kid")],
            "copy": [note("copy")],
            "same": [note("same")],
        }
    )
    s = sup.new(thinking="low")  # without a parent this was ignored once
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "done" in texts(s), 40)
    assert seen == {"kid": ["high"], "copy": ["max"], "same": ["low"], "one": ["low", "max"]}
    out = next(b["output"] for b in s.blocks.values() if b["kind"] == "tool")
    assert "no thinking level 'hgh'" in out and "['copy', 'kid', 'same']" in out
    copied = [m for m in past.messages(log(sup.sessions["copy"])) if m["role"] == "user"]
    assert [m.get("thinking") for m in copied] == ["low", None, "max"] and copied[-1]["content"].endswith(
        f"{LINE}max]"
    )
    r = await ui.ask("new", name="run", thinking="max")
    assert sup.sessions[r["name"]].public()["thinking"] == "max"
    assert "no thinking level" in (await ui.ask("new", name="bad", thinking="hgh"))["error"]
    assert "bad" not in sup.sessions and not (sup.home / "s/bad").exists()  # nothing was begun


async def test_an_agent_with_tags_and_a_level(thinker):
    """Both travel with the same request, to the agent, to the interface and to the agent that started it."""
    seen = []
    code = """a = agent('look', name='kid', tags=['Review', 'second pass'], thinking='high'); a.wait(20)
from lane.api import everyone
print(a.tags, me.agents.tagged('second pass') == [a], [(x['tags'], x['thinking']) for x in everyone() if x['name'] == 'kid'])"""
    sup = await thinker(
        {
            "main": [{"python": code, "wait": 40}, "done"],
            "kid": [lambda body: seen.append(body["thinking"]) or "ok"],
        }
    )
    s = sup.new(thinking="low")
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "done" in texts(s), 30)
    kid = sup.sessions["kid"]
    assert seen == ["high"] and (kid.public()["tags"], kid.public()["thinking"]) == (
        ["Review", "second-pass"],
        "high",
    )
    assert s.public()["thinking"] == "low" and [m["thinking"] for m in log(kid) if m["role"] == "user"] == [
        "high"
    ]
    assert [b["tags"] for b in s.blocks.values() if b["kind"] == "agent"] == [["Review", "second-pass"]]
    out = next(b["output"] for b in s.blocks.values() if b["kind"] == "tool")
    assert out.strip() == "['Review', 'second-pass'] True [(['Review', 'second-pass'], 'high')]"


async def test_resume_goes_on_with_model_and_level(thinker):
    sup = await thinker({"main": [{"message": {**said("a"), "model": "x"}, "finish": "stop", "usage": {}}]})
    s = sup.new(thinking="max", model="demo/other")
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "a" in texts(s) and s.status == "idle")
    await ui.ask("end", session="main")
    s = sup.new(resume=True)
    assert (s.public()["model"], s.public()["thinking"]) == ("demo/other", "max")
    await ui.ask("end", session="main")
    with open(s.dir / "messages.jsonl", "a") as f:
        f.write(
            'nonsense\n[1]\n{"reset": [{"role": "user", "content": "x", "thinking": "high"}]}\n{"role": "user", "content": "y", "thinking": "junk"}\n'
        )
    s = sup.new(resume=True)
    assert (s.public()["model"], s.public()["thinking"]) == ("demo/other", "max")
    assert (await ui.ask("set", thinking="low"))["thinking"] == "low"  # and nothing is said after it
    await ui.ask("end", session="main")
    s = sup.new(resume=True)
    assert (s.public()["model"], s.public()["thinking"]) == ("demo/other", "low")
    await ui.ask("end", session="main")
    sup.given.update(defaultModel="thinker", defaultThinkingLevel="high")  # lane -c -m thinker -t high
    sup.settings.update(defaultModel="thinker", defaultThinkingLevel="high")
    s = sup.new(resume=True)
    assert (s.public()["model"], s.public()["thinking"]) == ("demo/thinker", "high")


async def test_what_the_next_turn_changes(thinker):
    async def broken():
        raise RuntimeError("refused")

    wait = asyncio.Event()

    async def slow():
        await wait.wait()
        return used("three")

    sup = await thinker(
        {"main": [used("one"), lambda b: broken(), lambda b: slow()]}, defaultThinkingLevel="low"
    )
    s = sup.new()
    ui = await Ui.open(sup)
    assert s.public()["change"] is None
    ui.send("user", text="go")
    await until(lambda: "one" in texts(s) and s.status == "idle")
    c = s.public()["change"]
    assert (c["from"], c["tokens"], c["rereads"], round(c["cost"], 4)) == (
        "low",
        84100,
        ["high", "max"],
        0.0841,
    )
    assert (await ui.ask("set", thinking="medium"))["thinking"] == "high"
    ui.send("user", text="again")
    await until(lambda: s.status == "failed")
    assert s.public()["change"]["from"] == "low"  # nothing was read
    ui.send("user", text="again")
    await until(
        lambda: s.status == "working" and s.public()["change"]["from"] == "high"
    )  # as soon as the turn starts
    wait.set()
    await until(lambda: "three" in texts(s) and s.status == "idle")
    s.model = "demo/other"
    c = s.public()
    assert c["change"]["rereads"] == LEVELS and (c["change"]["from"], c["thinking"]) == ("high", "high")


async def test_a_change_while_the_process_starts_is_not_lost(thinker, monkeypatch):
    seen = []
    sup = await thinker(
        {"main": [lambda body: seen.append(body["thinking"]) or "ok"]}, defaultThinkingLevel="low"
    )
    command = sup._command
    monkeypatch.setattr(sup, "_command", lambda s: sup.think(s, "max") or command(s))
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    assert seen == ["max"]


async def test_what_the_agent_planned_ends_with_a_new_choice_or_esc(thinker):
    seen = []

    def note(answer):
        return lambda body: seen.append((body["thinking"], body["messages"][-1]["content"])) or answer

    change = {"python": "me.thinking = 'high'; wake('old plan'); me.thinking = 'low'; wake('new plan')"}
    wait = {
        "python": "me.thinking = 'high'; wake('go on'); print('planned', flush=True); import time\nfor i in range(200): time.sleep(0.1)",
        "wait": 30,
    }
    sup = await thinker(
        {"main": [change, "first", note("second"), wait, note("third")]}, defaultThinkingLevel="low"
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="a")
    await until(lambda: "second" in texts(s) and s.status == "idle")
    assert seen == [("low", "[wake()] new plan")]
    ui.send("user", text="b")
    await until(lambda: s.thinking == "high")
    ui.send("stop", session="main")
    await until(lambda: "stopped" in texts(s, "notice"))
    await asyncio.sleep(0.5)
    assert len(seen) == 1 and s.status == "stopped"  # you stopped it, so it does not go on by itself
    ui.send("user", text="c")
    await until(lambda: "third" in texts(s))
    assert seen[1] == ("high", f"c\n\n{LINE}high]")


async def test_the_agent_chooses_its_level(thinker):
    seen = []

    def note(answer):
        return lambda body: seen.append((body["thinking"], body["messages"][-1]["content"])) or answer

    code = "me.thinking = None\nme.thinking = 'high'; wake('now prove it')"
    sup = await thinker(
        {"main": [used("hello"), {"python": code}, note("first done"), note("proved")]},
        defaultThinkingLevel="low",
    )
    s = sup.new()
    ui = await Ui.open(sup)
    ui.send("user", text="hi")
    await until(lambda: "hello" in texts(s) and s.status == "idle")
    ui.send("user", text="go")
    await until(lambda: "proved" in texts(s) and s.status == "idle")
    assert seen[0][0] == "low" and seen[1] == ("high", f"[wake()] now prove it\n\n{LINE}high]")
    out = next(b["output"] for b in s.blocks.values() if b["kind"] == "tool")
    assert (
        "thinking: low; there are low, high, max. Changing to high, max makes" in out
        and "about 84,100 tokens, $0.08" in out
    )
    assert (
        "thinking: high from your next turn, low until then" in out
        and "me.thinking = 'low' takes it back" in out
    )
    assert "the agent chose thinking: high, from its next turn" in texts(s, "notice")


# -- in the interface -------------------------------------------------------------------------------------------------


def status(app):
    w = app.base.query_one("#status")
    return "\n".join(x.render_line(y).text for x in w.children for y in range(x.size.height))


async def test_status_line_and_picker(thinker):
    from lane.ui.choices import Choices

    sup = await thinker(
        {"main": [used("one"), {"bash": "sleep 1.5"}, used("two")]}, defaultThinkingLevel="low"
    )
    s = sup.new()
    async with Run(sup) as (app, pilot):
        await until(lambda: "thinker • low" in status(app))
        await say(app, pilot, "go")
        await until(lambda: "one" in texts(s) and s.status == "idle")
        await pilot.press("alt+t")
        await until(lambda: "thinker • low → high, reads about 84k again" in status(app))
        await say(app, pilot, "/thinking")
        await until(lambda: app.screen.query(Choices))
        rows = [label for _, label in app.screen.rows]
        assert rows == [
            "low",
            "high   now   reads about 84k again, $0.08",
            "max   reads about 84k again, $0.08",
        ]
        await pilot.press("escape")
        await pilot.press("alt+t", "alt+t")
        await until(lambda: "→" not in status(app) and "again" not in status(app))  # taken back
        await say(app, pilot, "work")
        await until(lambda: s.status == "working")
        await pilot.press("alt+t")
        await until(lambda: any("from the next turn. Esc stops" in n.message for n in app._notifications))
        await until(lambda: "low → high" in status(app))
        await until(lambda: "two" in texts(s) and s.status == "idle")
        s.model = "demo/other"
        s.thinking = "low"
        sup.changed(s)
        await until(lambda: "other • low, reads about 84k again" in status(app))


def test_an_unknown_level_on_the_command_line(capsys, tmp_path, monkeypatch):
    from lane import cli

    monkeypatch.setenv("LANE_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["run", "-t", "hgh", "task"])
    assert "invalid choice: 'hgh'" in capsys.readouterr().err
