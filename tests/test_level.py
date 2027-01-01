"""The thinking level: stored with each user message, changed without losing the provider's cache where that is possible."""

import asyncio
import json
import re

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
    wrong = lambda text: {"error": {"type": "invalid_request_error", "message": text}}
    for _ in range(2):  # wrong for another reason: the plain request fails, too, and the marks stay in use
        server.refuse(400, wrong("something else"))
    with pytest.raises(ProviderError, match="something else"):
        await ask(model, CHANGED, thinking="high")
    assert len(server.requests) == 2 and not common.REFUSED
    server.requests.clear()
    server.refuse(400, wrong("messages.2.output_config: Extra inputs are not permitted"))
    server.reply(*FINE)
    assert (await ask(model, CHANGED, thinking="high"))[0]["message"]["content"] == "ok"
    first, second = (r["body"] for r in server.requests)
    roles = lambda body: [m["role"] for m in body["messages"]]
    assert first["output_config"] == {"effort": "low"}
    assert roles(first) == ["user", "assistant", "system", "user"]
    assert second["output_config"] == {"effort": "high"} and roles(second) == ["user", "assistant", "user"]
    assert "mid-conversation" not in server.requests[1]["headers"]["anthropic-beta"]
    assert re.match(
        r"lane/\d\S* \(.*python/3", server.requests[1]["headers"]["user-agent"]
    )  # who it is, for those who run the models
    server.reply(*FINE)
    await ask(model, CHANGED, thinking="high")  # it is not tried again, and the interface tells the cost
    assert len(server.requests) == 3 and server.requests[2]["body"] == second
    assert rereads(model, "low", "high")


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


def until_chosen(level):
    return f"import time; from lane.api import compact, turn\nwhile turn.choice['thinking'] != '{level}': time.sleep(0.02)\n"


def test_the_level_changes_only_with_a_user_message(lane):
    """Also if the agent changes its turn.py in between, which has the level in use."""

    def change(body):
        choose(d, "high")
        edit = "edit(me.copy_of('turn'), '\"wait\": 10,', '\"wait\": 77,')"
        return {"python": until_chosen("high") + edit}

    cut = {"message": {"role": "assistant", "content": "half"}, "finish": "length", "usage": {}}
    d = lane([change, cut, "one", "two", "three"], **TURN)
    d.turn("a")
    assert d.py("from lane.api import turn; turn.settings['wait']") == "77"
    d.turn("b")
    d.turn("c")
    assert [r["thinking"] for r in d.requests] == ["low", "low", "low", "high", "high"]
    texts = users(d)
    assert texts[0] == ("a", "low")
    assert texts[1][1] == "low" and LINE not in texts[1][0]  # cut off at the limit
    assert texts[2:] == [(f"b\n\n{LINE}high]", "high"), ("c", "high")]


def test_compaction_keeps_the_level_in_force(lane):
    d = lane(["one " * 3000], **TURN)
    d.turn("a")

    def compact(body):
        choose(d, "max")  # waits for the next turn, also when the conversation is shortened in between
        return {"python": until_chosen("max") + "print(compact.compact(keep=0))"}

    d.script[:] = [compact, "two", "three"]
    d.turn("b")
    assert any("shortened" in b.get("text", "") for b in d.blocks.values())
    assert [r["thinking"] for r in d.requests] == ["low"] * 3
    assert [x[1] for x in users(d)] == ["low"] and LINE not in users(d)[0][0]
    d.turn("c")
    assert d.requests[-1]["thinking"] == "max" and users(d)[-1] == (f"c\n\n{LINE}max]", "max")


def test_what_a_timer_says_after_a_choice_is_not_part_of_it(lane):
    """Another choice, or a stop, drops what was planned for the level, and nothing else."""
    work = {"python": "import os, time\nwhile not os.path.exists('go'): time.sleep(0.02)\nos.remove('go')"}
    plan = "me.thinking = 'high'; wake('the plan'); loop.timer(0.01, lambda: wake('the deploy FAILED'))"
    wait = "import time; from lane.live import attention\nwhile len(attention.inbox) < 2: time.sleep(0.02)"
    d = lane([work, "one", "two", work, "three", "four"], **TURN)
    d.handlers["think"] = lambda m: {"text": "x"}
    over = lambda: [m for m in d.sent if m["op"] == "status"][-1]["status"] in ("idle", "stopped")
    for n, how in enumerate(("another choice", "stop"), 1):
        d.wire.send("user", text="go")
        d.wait_for(lambda n=n: len([b for b in d.blocks.values() if "while not" in str(b.get("args"))]) == n)
        d.py(plan), d.py(wait)
        if how == "stop":
            d.wire.send("stop")
        else:
            d.py("me.thinking = 'low'; open('go', 'w').close()")
        d.wait_for(over)
        d.turn("so?")
        assert str(d.messages).count("the deploy FAILED") == n and "the plan" not in str(users(d)), how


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


async def test_a_level_and_tags_for_new_agents(thinker):
    """They reach the agent, the interface and the one that has started it."""
    seen = {}

    def note(who):
        return lambda body: seen.setdefault(who, []).append(body["thinking"]) or "ok"

    code = """
a = agent('x', name='kid', thinking='high', tags=['Review', 'second pass'])
b = agent('y', name='copy', thinking='max', fork=True)
c = agent('z', name='same')
for x in (a, b, c): x.wait(20)
from lane.api import everyone, oneshot
print(oneshot('q'), oneshot('q', thinking='max'))
try: agent('bad', thinking='hgh')
except Exception as e: print(e)
print(sorted(a.name for a in me.agents))
print(a.tags, me.agents.tagged('second pass') == [a], [(x['tags'], x['thinking']) for x in everyone() if x['name'] == 'kid'])"""
    sup = await thinker(
        {
            "main": [{"python": code, "wait": 60}, note("one"), note("one"), "done"],
            **{n: [note(n)] for n in ("kid", "copy", "same")},
        }
    )
    s = sup.new(thinking="low")
    ui = await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "done" in texts(s), 40)
    assert seen == {"kid": ["high"], "copy": ["max"], "same": ["low"], "one": ["low", "max"]}
    out = next(b["output"] for b in s.blocks.values() if b["kind"] == "tool")
    assert "no thinking level 'hgh'" in out and "['copy', 'kid', 'same']" in out
    assert out.strip().endswith("['Review', 'second-pass'] True [(['Review', 'second-pass'], 'high')]")
    now = sup.sessions["kid"].public()
    assert (now["tags"], now["thinking"], s.public()["thinking"]) == (
        ["Review", "second-pass"],
        "high",
        "low",
    )
    assert [b["tags"] for b in s.blocks.values() if b["kind"] == "agent"][0] == ["Review", "second-pass"]
    copied = [m for m in past.messages(log(sup.sessions["copy"])) if m["role"] == "user"]
    assert [m.get("thinking") for m in copied] == ["low", None, "max"]
    assert copied[-1]["content"].endswith(f"{LINE}max]")
    r = await ui.ask("new", name="run", thinking="max")
    assert sup.sessions[r["name"]].public()["thinking"] == "max"
    assert "no thinking level" in (await ui.ask("new", name="bad", thinking="hgh"))["error"]
    assert "bad" not in sup.sessions and not (sup.home / "s/bad").exists()  # nothing was begun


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


async def test_what_the_agent_planned_ends_with_a_new_choice_or_esc(thinker):
    seen = []

    def note(answer):
        return lambda body: seen.append((body["thinking"], body["messages"][-1]["content"])) or answer

    change = {"python": "me.thinking = 'high'; wake('old plan'); me.thinking = 'low'; wake('new plan')"}
    wait = {
        "python": "me.thinking = 'high'; wake('go on'); import time\nfor i in range(200): time.sleep(0.1)",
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
        defaultThinkingLevel="high",
    )
    ui, s = await Ui.open(sup), sup.new()
    assert s.status == "starting"
    await asyncio.sleep(0)  # its process has been told high already
    await ui.ask("set", thinking="low")
    ui.send("user", text="hi")
    await until(lambda: "hello" in texts(s) and s.status == "idle")
    ui.send("user", text="go")
    await until(lambda: "proved" in texts(s) and s.status == "idle")
    assert seen[0][0] == "low" and seen[1] == ("high", f"[wake()] now prove it\n\n{LINE}high]")
    out = next(b["output"] for b in s.blocks.values() if b["kind"] == "tool")
    assert "84,100 tokens, $0.08" in out  # what it costs to read all of it again
    assert any("thinking: high" in x for x in texts(s, "notice"))  # you see it


# -- in the interface -------------------------------------------------------------------------------------------------


def status(app):
    w = app.base.query_one("#status")
    return "\n".join(x.render_line(y).text for x in w.children for y in range(x.size.height))


async def test_status_line_and_picker(thinker):
    from lane.ui.choices import Choices

    go = asyncio.Event()

    async def slow():
        await go.wait()
        return used("two")

    sup = await thinker({"main": [used("one"), lambda b: slow()]}, defaultThinkingLevel="low")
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
        go.set()
        await until(lambda: "two" in texts(s) and s.status == "idle")
        s.model = "demo/other"
        s.thinking = "low"
        sup.changed(s)
        await until(lambda: "other • low, reads about 84k again" in status(app))
