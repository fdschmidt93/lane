"""The conversation: turns, stopping, messages midway, odd replies, compaction, ask() and show()."""

import json
import threading
import time

import pytest
from conftest import reply


def said(text, finish="stop", calls=None, **more):
    """A reply in the form of a provider."""
    return {
        "message": {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {}), **more},
        "finish": finish,
        "usage": {},
    }


def call(id, code, **more):
    return {"id": id, "name": "python", "arguments": json.dumps({"code": code, **more})}


def valid(msgs):
    """Every call has one result, directly after it, and nothing else has one."""
    open_ = []
    for m in msgs:
        if m["role"] == "tool":
            assert m["tool_call_id"] in open_, m
            open_.remove(m["tool_call_id"])
        else:
            assert not open_, (open_, m)
            open_ = [c["id"] for c in m.get("tool_calls") or []]
            assert len(set(open_)) == len(open_), open_
    assert not open_
    return True


def notices(s):
    return [b["text"] for b in s.blocks.values() if b["kind"] == "notice"]


def results(s):
    return [m["content"] for m in s.messages if m["role"] == "tool"]


def last(s):
    return [m for m in s.sent if m["op"] == "status"][-1]


def rest(s, status="idle"):
    """Wait until the agent rests again."""
    s.wait_for(lambda: any(m["op"] == "status" for m in s.sent) and last(s)["status"] == status)


BUSY = {"python": "import time\nfor i in range(200): time.sleep(.05)"}  # until it is stopped


# -- odd replies --------------------------------------------------------------------------------------------------


def test_a_report_is_of_this_turn(lane):
    s = lane(
        [
            "first",
            said(""),
            {"message": {**said("on it", "tool_calls", [call("a", "1")])["message"]}, "finish": "tool_calls"},
            said("", reasoning_content="hm"),
        ]
    )
    reports = []
    for text in "abc":
        s.turn(text)
        reports.append(last(s)["report"])
    assert reports == ["first", "", "on it"]


def test_a_call_that_came_as_text_is_asked_for_again_once(lane):
    hermes = '<tool_call>\n{"name": "python", "arguments": {"code": "1"}}\n</tool_call>'
    deepseek = "I look.\n<\uff5ctool\u2581calls\u2581end\uff5c>"
    s = lane([hermes, {"python": "1"}, "done", deepseek, deepseek, "it ends with `</tool_call>`", "never"])
    s.turn("go")
    assert last(s)["report"] == "done" and "came as text" in s.requests[1]["messages"][-1]["content"]
    s.turn("again")
    assert last(s)["report"] == f"{deepseek}\n\n{deepseek}"
    s.turn("what is at the end of a call?")  # an answer about it is none
    assert s.script == ["never"]


def test_what_is_always_cut_off_ends_the_turn(lane):
    thought, half = (
        said("", "length", reasoning_content="hm"),
        said("Now I write it.", "length", [call("a", "write('a.py', 'x")]),
    )
    s = lane([thought] * 3 + [half] * 3 + ["never"])
    for left in (4, 1):
        s.turn("go")
        assert last(s)["status"] == "failed" and "cut off" in last(s)["report"] and len(s.script) == left
    assert valid(s.messages)


def test_replies_that_are_cut_off_go_on(lane):
    thought = said("", "length", reasoning_content="hm")
    big = lambda id: said(
        "", "length", [{"id": id, "name": "python", "arguments": "{\"code\": \"write('a.py', 'xxxx"}]
    )
    call_ = said("I look first.", "tool_calls", [call("a", "1")])
    s = lane(
        [
            *(said("[1, 2,", "length"), " 3]"),
            *(big("a"), big("b"), {"python": "'small part'"}, "done"),
            *(call_, thought, "It is 2."),
        ]
    )
    s.turn("go")
    assert last(s)["report"] == "[1, 2, 3]"  # the rest of an answer belongs to it
    s.turn("write a long file")
    assert last(s)["report"] == "done" and valid(s.messages) and results(s) == ["'small part'"]
    assert [m["role"] for m in s.messages[2:5]] == ["assistant", "user", "assistant"]
    assert all("cut off" in s.messages[i]["content"] for i in (3, 6, 7))
    s.turn("and now")
    assert last(s)["report"] == "It is 2."
    took = [b["md"] for b in s.blocks.values() if b.get("took")]
    assert took == [" 3]", "done", "It is 2."]  # the line that closes a turn comes once


def test_replacing_the_conversation_inside_a_call_keeps_it_valid(lane):
    s = lane(
        [
            [{"python": "from lane.api import turn; turn.reset(turn.messages[:1])"}, {"python": "'two'"}],
            "ok",
            {"python": "turn.reset(turn.closed(turn.messages)); 'three'"},
            "end",
        ]
    )
    s.turn("go")
    assert valid(s.requests[-1]["messages"]) and valid(s.messages) and "'two'" in str(s.messages)
    s.turn("more")
    assert valid(s.requests[-1]["messages"]) and valid(s.messages) and "'three'" in str(s.messages)


def test_results_of_finished_calls_survive_a_crash_in_a_later_call(lane, tmp_path):
    s = lane([[{"python": "'first result'"}, {"python": "import os; os._exit(3)"}]])
    s.wire.send("user", text="go")
    s.proc.wait(10)
    log = s.dir / "messages.jsonl"
    until = time.time() + 5
    while "first result" not in log.read_text().splitlines()[-1]:
        assert time.time() < until
        time.sleep(0.02)
    t = lane(["on it"], tmp=tmp_path, restarted="it ended with code 3")
    t.turn("go on")
    sent = t.requests[0]["messages"]
    assert valid(sent) and "a new one (it ended with code 3)" in sent[-1]["content"]


def test_long_results_keep_their_beginning_and_end(lane):
    s = lane([{"big": {}}, "ok"])
    s.py(
        "from lane.api import add_tool\ndef big():\n    'Big.'\n    return 'begin' + 'x' * 10**6 + 'end'\nadd_tool(big)"
    )
    s.turn("go")
    [out] = results(s)
    assert 49_000 < len(out) < 51_000 and out.startswith("beginxxx") and out.endswith("xxxend")
    out = s.py("print('a\\n' + 'b' * 60000 + 'the end\\n\\nz')")
    assert out.startswith("a\nbbb") and out.endswith("bthe end\n\nz") and 49_000 < len(out) < 51_000


# -- stopping and going on ------------------------------------------------------------------------------------------


def test_stopped_between_calls_and_what_you_say_then(lane):
    """The call that hangs, those after it, a message that was waiting and one that comes at once."""
    s = lane([[{"python": "1"}, BUSY, {"python": "3"}], "yes"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: "sleep" in str([*s.blocks.values()]))
    time.sleep(0.2)
    s.wire.send("user", text="waiting"), s.wire.send("stop"), s.wire.send("user", text="after")
    s.wait_for(lambda: s.messages[-1]["content"] == "yes")
    assert results(s) == ["1", "[stopped by the user]", "[stopped by the user before this ran]"] and valid(
        s.messages
    )
    assert "waiting\nafter" in s.messages[-2]["content"]  # answered, not only written down


GATE = "until [ -e {} ]; do sleep .05; done; ".format


def test_after_a_stop_only_what_ends_later_wakes_it(lane):
    """Not what was there already, though it would have."""
    s = lane(
        [
            {"bash": f"{GATE('a')}echo zeb''ra", "wait": 0},
            {
                "python": f"bg(bash, 'echo ERROR; {GATE('b')}', name='dev').on_line('ERROR', wake)\nbg(bash, 'echo li''on')\n{BUSY['python']}"
            },
            "it is there",
        ]
    )
    s.wire.send("user", text="go")
    s.wait_for(lambda: len(s.requests) == 2)
    (s.tmp / "a").touch()
    inbox = "from lane.live import attention; str([x['text'] for x in attention.inbox])"
    s.wait_for(lambda: "ERROR" in (now := s.py(inbox)) and "zebra" in now)
    s.wire.send("stop")
    rest(s, "stopped")
    time.sleep(0.3)
    assert last(s)["status"] == "stopped" and last(s)["waiting"] == 1 and len(s.requests) == 2
    (s.tmp / "b").touch()
    s.wait_for(lambda: s.messages[-1]["content"] == "it is there")
    assert all(x in s.messages[-2]["content"] for x in ("zebra", "ERROR", "lion", "[shell dev finished]"))


def test_a_rule_that_goes_on_after_each_turn_is_stopped_with_it(lane):
    s = lane(["one", "two", BUSY, "and now"])
    s.py("from lane.api import on, wake\nr = on('turn.end', lambda e: wake('go on'))")
    s.wire.send("user", text="go")
    s.wait_for(lambda: len(s.requests) == 3)
    time.sleep(0.2)
    s.wire.send("stop")
    rest(s, "stopped")
    time.sleep(0.4)
    assert last(s)["status"] == "stopped" and len(s.requests) == 3


def test_what_ends_while_you_hold_it_back_waits_for_you(lane):
    """Until you say something. What a command of yours wakes or starts is a wish of yours, too."""
    s = lane(
        [
            {
                "python": f"bg(bash, '{GATE('a')}echo zeb''ra')\nt = loop.timer(99, lambda: wake('ding dong'))\n"
                + BUSY["python"]
            },
            {"python": f"bg(bash, '{GATE('b')}echo lion')"},
            "yes",
            "and the lion",
            "reviewed",
            "built",
        ]
    )
    s.py("""from lane.live import attention
from lane.api import bash, bg, command, wake
@command('review')
def review(args): wake('review it')
@command('build')
def build(args): bg(bash, 'sleep .2; echo tiger')""")
    answer = lambda text: s.wait_for(lambda: s.messages[-1]["content"] == text)
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.py("'t' in globals()") == "True")
    s.wire.send("stop", hold=True)
    rest(s, "stopped")
    (s.tmp / "a").touch(), s.py("t['at'] = 1")
    s.wait_for(lambda: "zebra" in (now := s.py("str(attention.inbox)")) and "ding dong" in now)
    time.sleep(0.2)
    assert last(s)["status"] == "stopped" and len(s.requests) == 1
    s.turn("so?")
    news = s.requests[1]["messages"][-1]["content"]
    assert all(x in news for x in ("zebra", "ding dong", "so?"))
    (s.tmp / "b").touch()
    answer("and the lion")
    s.wire.send("stop", hold=True), s.wire.send("command", line="/review")
    answer("reviewed")
    s.wire.send("stop", hold=True), s.wire.send("command", line="/build")
    answer("built")
    assert "tiger" in s.messages[-2]["content"]


def test_stop_right_after_a_message_counts(lane):
    s = lane()
    s.py(
        "from lane.api import turn\nimport time\noriginal = turn.turn\ndef slow():\n    time.sleep(0.5); original()\nturn.turn = slow"
    )
    s.wire.send("user", text="go")
    s.wire.send("stop")
    rest(s, "stopped")
    assert not any(m["op"] == "model" for m in s.sent) and s.messages[-1]["content"] == "go"


def test_one_stop_ends_one_turn(lane):
    """The model call that it ends can answer before the session gets to the stop, here because it still reads what you wrote before."""
    s, asked = lane(), []
    s.py(
        "from lane.api import hook\nimport time\n@hook('input')\ndef slow(text):\n    time.sleep(0.4 if 'there' in text else 0)"
    )

    def model(m):
        asked.append(m)
        if len(asked) == 1:
            s.wire.send("user", text="are you there"), s.wire.send("stop")
            return said("", "stopped")
        time.sleep(0.3)
        return said("yes")

    s.handlers["model"] = model
    s.wire.send("user", text="go")
    ends = lambda: [m["status"] for m in s.sent if m["op"] == "status" and m["status"] != "working"]
    s.wait_for(lambda: len(ends()) == 2)
    assert ends() == ["stopped", "idle"] and s.messages[-1]["content"] == "yes"


def test_a_broken_turn_function_is_reported_and_the_agent_lives(lane):
    s = lane(["fine"])
    s.py(
        "from lane.api import turn\ngood = turn.turn\ndef broken(): raise RuntimeError('mine')\nturn.turn = broken"
    )
    s.wire.send("user", text="go")
    s.wait_for(lambda: any("mine" in x for x in notices(s)))
    rest(s, "failed")
    time.sleep(0.3)
    assert len(notices(s)) == 1 and "not delivered: go" in notices(s)[0]  # once, not for ever
    s.py("turn.turn = good")
    s.turn("again")
    assert s.messages[-1]["content"] == "fine"


def test_a_stop_just_as_your_message_is_fetched(lane):
    """It ended the turn, and the message began the next one at once. Now it comes with what you say next."""
    s, here, go = lane(["both"]), threading.Event(), threading.Event()

    def read(m):
        here.set(), go.wait(20)
        return {"back": []}

    s.handlers["read"] = read
    s.wire.send("user", text="my wish")
    assert here.wait(10)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "cancel" for m in s.sent))
    go.set(), s.handlers.pop("read")
    rest(s, "stopped")
    time.sleep(0.5)
    assert last(s)["status"] == "stopped" and not any(m["op"] == "model" for m in s.sent)
    s.turn("go on")
    said = str([m["content"] for m in s.messages if m["role"] == "user"])
    assert [said.count(x) for x in ("my wish", "go on")] == [1, 1] and s.messages[-1]["content"] == "both"


def test_a_question_is_withdrawn_when_the_cell_stops(lane):
    s = lane([{"python": "from lane.api import ask; ask('Sure?')"}, "never"])
    s.handlers["ask"] = lambda m: time.sleep(30)
    s.wire.send("user", text="go")
    s.wait_for(lambda: any(m["op"] == "ask" for m in s.sent))
    s.wire.send("stop")
    rest(s, "stopped")
    rid = next(m["rid"] for m in s.sent if m["op"] == "ask")
    assert any(m["op"] == "cancel" and m["target"] == rid for m in s.sent)


def test_what_you_said_is_kept_when_it_is_stopped_before_it_is_read(lane):
    s = lane(["one", "two"])
    s.py("""import time
from lane.api import render, hold
from lane.live import display, pictures
@render('event')
def hang(b):
    open('begun', 'w').close()
    while True: time.sleep(0.1)
def named(said):
    open('reads', 'w').close()
    for i in range(99): time.sleep(0.1)
was, pictures.named = pictures.named, named
hold('a note')""")
    s.wire.send("user", text="look at @big.png")
    s.wait_for((s.tmp / "reads").exists)
    s.wire.send("stop")
    rest(s, "stopped")
    s.py("pictures.named = was; hold('another')")
    (s.tmp / "begun").unlink(missing_ok=True)
    n = len(s.sent)
    s.wire.send("user", text="my wish")
    s.wait_for((s.tmp / "begun").exists)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent[n:]))
    s.py("display.renderers.drop(lambda r: True)")
    s.turn("go on")
    said = str([m["content"] for m in s.messages if m["role"] == "user"])
    assert [said.count(x) for x in ("look at @big.png", "my wish", "go on")] == [1, 1, 1]


@pytest.mark.parametrize("where", ["compact", "answer", "module"])
def test_stop_ends_what_hangs_between_the_calls(lane, where):
    """For a hook that gets what you say, see test_queue.py."""
    s = lane(["long " * 8000, "the reply"], config={"limits": {"context": 40000}})
    s.turn("one")
    if where == "compact":
        s.py("from lane.live import turn; turn.messages[-1]['tokens'] = 90000")
    hang = "open('begun', 'w').close()\n{0}while True: pass\n".format
    if where == "module":
        (s.dir / "lib/hang.py").write_text("x = 1\n")
        s.py("import hang")
        (s.dir / "lib/hang.py").write_text("x = 2\n" + hang(""))
    else:
        s.py(f"from lane.api import hook\n@hook({where!r})\ndef f(x):\n    {hang('    ')}")
    s.wire.send("user", text="go")
    s.wait_for((s.tmp / "begun").exists)
    s.wire.send("stop")
    rest(s, "stopped")
    assert valid(s.messages) and (where != "answer" or s.messages[-1]["content"] == "the reply")
    s.py("from lane.live import hooks; hooks.hooks.clear()")
    (s.dir / "lib/hang.py").write_text("x = 3\n")
    s.script[:] = ["Goal", "again", "again"]
    s.turn("go on")
    assert last(s)["status"] == "idle"


def test_skills_that_cannot_be_read_do_not_stop_the_agent(lane):
    s = lane(["one", "two", "three"])
    s.py(
        "from lane.live import skills\nwas = skills.refresh\ndef refresh(): raise OSError('the folder is gone')\nskills.refresh = refresh"
    )
    s.turn("a"), s.turn("b"), s.turn("c")
    assert (
        last(s)["report"] == "three" and notices(s) == [] and str(s.messages).count("the folder is gone") == 1
    )


# -- shortening ------------------------------------------------------------------------------------------------------


def test_what_the_user_said_survives_shortening(lane):
    s = lane(
        [
            {"python": "import time; time.sleep(.5); 'slept'"},
            "fine",
            *[x for i in range(6) for x in ({"python": f"print('y' * 3000); {i}/0"}, f"answer {i}")],
            *("a file", {"python": "print('y' * 9000)"}, "much"),
        ]
    )
    s.py("from lane.live.compact import compact")
    s.wire.send("user", text="TASK: port it\n  rule: keep the API\n" + "z" * 4000 + " THE END")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="and never touch prod")
    rest(s)
    for n in range(3):
        s.turn(f"question {2 * n}"), s.turn(f"question {2 * n + 1}")
        assert "→" in s.py("compact(keep=300)")
        assert valid(s.messages)
        text = s.messages[1]["content"]
        for x in (
            "TASK: port it\n  rule: keep the API",
            "THE END",
            "USER: and never touch prod",
            *(f"USER: question {i}" for i in range(2 * n + 1)),
        ):
            assert text.count(x) == 1, x
    assert text.count("[The conversation so far") == 1 and "division by zero" in text
    assert (
        s.py("h = str(me.history); h.count('y' * 3000), 'slept' in h, 'The conversation so far' in h")
        == "(6, True, False)"
    )
    assert "nothing to shorten" in s.py("compact(keep=300)")
    s.py("import os\nwake('new file: ' + os.fsdecode(b'caf\\xe9.txt'))")  # a name that is not UTF-8
    s.wait_for(lambda: last(s).get("report") == "a file")
    s.turn("more")
    assert "→" in s.py("compact(keep=0)")
    assert s.py("len([m for m in me.history if 'new file: caf' in str(m)])") == "1"


def test_shortening_inside_a_call_keeps_the_call(lane):
    several = [{"python": "print('y' * 5000)"} for _ in range(4)]
    s = lane(
        [several, "one", several, {"python": "from lane.live.compact import compact; compact(keep=0)"}, "two"]
    )
    s.turn("go"), s.turn("on")
    assert "→" in s.messages[-2]["content"] and valid(s.messages)
    s.script[:] = [several, several, "three"]
    s.turn("more")
    s.py("compact(keep=1)")
    assert valid(s.messages)


def test_a_compact_hook_cannot_break_the_conversation(lane, tmp_path):
    s = lane([*({"python": f"print('ab ' * 9000); {i}"} for i in range(6)), "fine"])
    s.py(TRIM)
    windowed(s, 25000)
    s.turn("go")
    assert last(s)["report"] == "fine" and valid(s.messages)
    s.script[:] = [{"python": "compact.compact()"}, "two"]
    s.py("@hook('compact')\ndef trim(messages): return messages[3:]")  # the results of calls that are gone
    s.turn("on")
    assert valid(s.messages) and last(s)["report"] == "two"
    now = s.py("[len(m['content']) for m in me.messages[1:]]")
    s.close()
    assert lane(tmp=tmp_path).py("[len(m['content']) for m in me.messages[1:]]") == now  # the log has it, too


TRIM = "from lane.api import hook, compact\n@hook('compact')\ndef trim(messages):\n    for m in messages:\n        if m['role'] == 'tool': m['content'] = m['content'][:20]\n    return messages"


def test_nothing_said_while_it_is_shortened_gets_lost(lane):
    s = lane([{"python": "print('y' * 5000)"}, "one", {"python": "2"}, "two"])
    s.turn("go")
    s.py(
        "import time\nfrom lane.api import hook, compact\n@hook('compact')\ndef slow(messages):\n    time.sleep(0.8)\n    return [messages[0], messages[-1]]"
    )
    s.wire.send("python", text="compact.compact()", quiet=True)
    time.sleep(0.2)
    s.turn("on")
    s.wait_for(lambda: any("reset" in m.get("message", {}) for m in s.sent))
    assert valid(s.messages) and [m["content"] for m in s.messages[1:]] == ["one", "on", "", "2", "two"]


def test_the_settings_of_pi_for_compaction(lane):
    s = lane(config={"limits": {"model": "p/a/m", "context": 200000}})
    s.py("from lane.live import compact, state")

    def limits(**c):
        return s.py(f"state.config['compaction'] = {c}; x = compact.limits(); x['on'], x['at'], x['keep']")

    assert (
        limits()
        == limits(enabled=None)
        == limits(modelOverrides={"p/A/m": {"reserveTokens": 1}, "m": 5})
        == "(True, 183616, 20000)"
    )
    assert limits(enabled=False, reserveTokens=150000, keepRecentTokens=90000) == "(False, 50000, 90000)"
    assert (
        limits(reserveTokens=30000, modelOverrides={"p/a/m": {"keepRecentTokens": 7e3}})
        == "(True, 170000, 7000)"
    )  # each number by itself
    assert (
        limits(reserveTokens=30000, modelOverrides={"p/a/m": {"reserveTokens": 0}}) == "(True, 200000, 20000)"
    )
    for wrong in (
        {"reserveTokens": "many"},
        {"keepRecentTokens": -1},
        {"modelOverrides": {"p/a/m": {"reserveTokens": None}}},
        {"modelOverrides": {"p/a/m": 5}},
        {"modelOverrides": [1]},
    ):
        assert "compaction in settings.json is" in limits(**wrong)
    s = lane(id="b", config={"limits": {"model": "p/m"}, "compaction": [1]})
    s.turn("go")
    assert "compaction in settings.json is [1]" in last(s)["report"]


def test_a_long_message_reaches_the_model(lane):
    """It is not cut to what `keepRecentTokens` says: the model has not seen it yet."""
    log = " ".join(f"line{i}" for i in range(30000))
    s = lane(
        [{**reply("a" * 9000), "usage": {"input": 990_000}}, "two"],
        config={"limits": {"context": 1_000_000}, "compaction": {"keepRecentTokens": 0}},
    )
    s.turn("Rules: " + " ".join(f"rule-{i}." for i in range(700)))
    s.turn(log)
    digest, sent = (m["content"] for m in s.requests[-1]["messages"][1:] if m["role"] == "user")
    assert sent == log and all(f"rule-{i}." in digest for i in range(700))


def test_thoughts_that_only_the_provider_can_read(lane):
    """They fill the window although lane sees few words."""
    n = iter(range(40))

    def model(m):
        size = len(json.dumps(m["body"]["messages"])) // 4
        if size > 32000:
            return {"error": "x: too long: 400", "kind": "context"}
        out = reply({"python": "1"}) if next(n, None) is not None else reply("end")
        out["message"] = {**out["message"], "native": {"api": "openai-responses", "items": ["e" * 8000]}}
        return {**out, "usage": {"input": size, "output": 100}}

    s = lane(config={"limits": {"context": 32000}})
    s.handlers["model"] = model
    s.turn("go", 60)
    assert last(s)["report"] == "end" and valid(s.messages)


def test_a_small_window_is_used(lane):
    """The usual reserve is as large as all of it."""
    s = lane(config={"limits": {"context": 16000}})
    sizes = []

    def model(m):
        size = len(json.dumps(m["body"]["messages"])) // 4
        if asked := "about to be shortened" in m["body"]["messages"][-1]["content"]:
            sizes.append(size)
        out = reply(
            "Goal" if asked else {"say": "word " * 300, "python": "1"} if len(s.requests) < 40 else "end"
        )
        s.requests.append(m["body"])
        return {**out, "usage": {"input": size, "output": 400}}

    s.handlers["model"] = model
    s.turn("go", 40)
    assert last(s)["report"] == "end" and 2 <= len(sizes) <= 5 and min(sizes) > 11000


def test_the_digest_has_a_size_limit(lane):
    s = lane(config={"limits": {"context": 16000}})
    out = s.py("""from lane.api import compact, turn
turn.messages[1:] = [{"role": "user", "content": "first task"}] + [m for i in range(3000) for m in (
        {"role": "user", "content": f"[shell b{i} finished]" if i % 2 else f"wish {i} " + "w" * 300}, {"role": "assistant", "content": f"reply {i}"})]
print(compact.compact()); d = turn.messages[1]["content"]; len(d) < 9000, "USER: first task" in d, "wish 29" in d""")
    assert "(True, True, True)" in out


def windowed(s, window):
    """The model refuses what is larger than its window, whatever lane thinks. Returns the sizes it got."""
    sizes = []

    def model(m):
        sizes.append(len(json.dumps(m["body"]["messages"])) // 4)
        if sizes[-1] > window:
            return {"error": "x: too long: 400", "kind": "context"}
        return reply(
            "Goal" if "about to be shortened" in m["body"]["messages"][-1]["content"] else s.script.pop(0)
        )

    s.handlers["model"] = model
    return sizes


def test_a_pasted_text_larger_than_the_window(lane):
    """Such a conversation could never be used again."""
    s = lane(["a", "b", "c"], config={"limits": {"context": 32000}})
    windowed(s, 32000)
    s.turn("first wish"), s.turn("BEGIN " + "x y " * 60000 + "END"), s.turn("and now?")
    sent = str(s.requests or s.messages)
    assert last(s)["report"] == "c" and all(x in sent for x in ("first wish", "BEGIN", "END", "left out"))
    assert s.py("[len(m['content']) for m in me.history if 'BEGIN' in m['content']]") == "[240009]"


def test_many_large_results_at_once(lane):
    s = lane(
        [[{"python": f"print('y z ' * 12000); {i}"} for i in range(20)], "b", "c"],
        config={"limits": {"context": 128000}},
    )
    windowed(s, 128000)
    s.turn("go"), s.turn("more")
    assert (
        last(s)["report"] == "c"
        and valid(s.messages)
        and len(results(s)) == 20
        and "y z y z" in results(s)[0]
        and results(s)[7].endswith("7")
    )


def test_a_window_that_is_smaller_than_lane_knows(lane):
    s = lane([*({"python": f"print('ab ' * 9000); {i}"} for i in range(6)), "fine"])
    sizes = windowed(s, 9000)  # what is usually left is too much for it, too
    s.turn("go")
    assert last(s)["report"] == "fine" and max(sizes) > 9000 and "USER: go" in s.messages[1]["content"]
    assert any(b.get("text", "").endswith(" tokens, without new notes") for b in s.blocks.values())
    s.handlers["model"] = lambda m: {"error": "x: too long: 400", "kind": "context"}
    s.turn("more")
    assert last(s)["status"] == "failed"  # nothing helps, so it says so


def test_shortening_that_was_switched_off(lane):
    s = lane(
        [*({"python": f"print('ab ' * 9000); {i}"} for i in range(6)), "never"],
        config={"compaction": {"enabled": False}},
    )
    windowed(s, 9000)
    s.turn("go")
    assert last(s)["status"] == "failed" and not any("reset" in m.get("message", {}) for m in s.sent)
    s.script[:] = ["fine"]
    s.wire.send("command", line="/compact")  # by hand it is shortened until it fits
    s.wait_for(lambda: any("→" in b.get("text", "") for b in s.blocks.values()))
    s.turn("go on")
    assert last(s)["report"] == "fine"


def test_only_what_is_too_long_is_cut(lane):
    """A pasted log must not cost the middle of what you wrote after it."""
    wish = "".join(f"rule {i}; " for i in range(700))
    s = lane(config={"limits": {"context": 128000}})
    s.turn("look at this: " + "log " * 98000)
    for text in ("next", "next", wish):
        s.turn(text)
    assert "→" in s.py("from lane.api import compact; compact.compact()")
    texts = [m["content"] for m in s.messages[1:]]
    assert wish in texts and any("left out" in x for x in texts)


def test_the_count_of_the_provider_decides(lane):
    """Digits and hashes are more tokens than a guess from the length says, stored thoughts are fewer."""
    s = lane(
        [
            *[{"python": f"print({i}, 'x' * 40000)"} for i in range(4)],
            {
                "message": reply({"python": "1"})["message"],
                "finish": "tool_calls",
                "usage": {"input": 110000, "cached": 5000, "output": 10},
            },
            "ok",
        ]
    )
    s.turn("go")
    assert "shortened" in s.messages[1]["content"]
    s = lane(
        [
            {
                "message": {**reply({"python": "1"})["message"], "native": {"blob": "x" * 900_000}},
                "finish": "tool_calls",
                "usage": {"input": 9000},
            },
            "ok",
        ],
        id="b",
    )
    s.turn("go")
    assert s.messages[1]["content"] == "go"


def test_your_words_and_news_stay_apart_in_the_digest(lane, tmp_path):
    """Also those that came midway, after a restart."""
    s = lane([{"python": "import time; time.sleep(.5)"}])
    s.wire.send("user", text="do not go there now")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="no")  # also part of a word before it
    rest(s)
    s.py("from lane.live import attention, turn\nattention.hold('[a note]')")
    s.turn("my wish: blue " + "w" * 9000 + " and green"), s.turn("[1] is my wish")
    s.py("wake('still running?')")
    s.wait_for(lambda: "running?" in s.messages[-2]["content"])
    s.py(
        "with attention.lock:\n    attention.hold('[agent a done]\\n' + 'r ' * 15000); turn.user('never touch prod'); attention.hold('[agent b done]\\n' + 'q ' * 15000)"
    )
    s.wait_for(lambda: "never touch prod" in s.messages[-2]["content"])
    s.close()
    t = lane(tmp=tmp_path)
    digest = t.py("from lane.live import turn, compact\nprint(compact.digest(turn.messages[1:]))")
    for x in (
        "no\n",
        "my wish: blue w",
        "[1] is my wish",
        "never touch prod\n",
    ):
        assert f"\nUSER: {x}" in digest, x
    for x in ("[a note]\nUSER: my wish", "[wake()] still running?", "[agent a done]"):
        assert f"NEWS: {x}" in digest, x
    assert "w" * 9000 + " and green" in digest and digest.count("USER: ") == 5


def test_the_user_sees_what_woke_the_agent_but_not_his_own_words_again(lane):
    s = lane(
        [
            {"python": "import time\nwhile not me.folder.joinpath('go').exists(): time.sleep(.02)"},
            "one",
            "two",
        ]
    )
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="not this"), s.wire.send("unqueue")
    s.py(
        "from lane.live import attention; attention.put('[shell c1 finished] not through', wake=True, about='c1')"
    )
    s.wire.send("user", text="1"), s.wire.send("user", text="no")  # as in the news
    s.wait_for(lambda: s.py("len(attention.inbox)") == "3")
    (s.dir / "go").touch()
    rest(s)
    s.py("wake('the deploy is through')")
    s.wait_for(lambda: s.messages[-1]["content"] == "two")
    assert [b["text"] for b in s.blocks.values() if b["kind"] == "event"] == [
        "[shell c1 finished] not through",
        "[wake()] the deploy is through",
    ]
    assert [(m["content"], m.get("said")) for m in s.messages if m["role"] == "user"][:2] == [
        ("go", True),
        ("[shell c1 finished] not through\n1\nno", "1\nno"),
    ]


def test_a_line_of_yours_that_looks_like_an_old_step(lane):
    """Old steps go first when it is shortened again."""
    s = lane()
    out = s.py("""from lane.api import compact, turn
from lane.live import state
state.config['limits'] = {'context': 16000}
some = lambda: [m for i in range(300) for m in ({"role": "user", "content": f"wish {i} " + "w" * 90, "said": True}, {"role": "assistant", "content": f"reply {i}"})]
turn.messages[1:] = [{"role": "user", "content": 'Rules:\\n» never push\\nNEWS: never touch prod\\nthe rest', "said": True}, *some()]
for i in range(2):
    compact.compact(0); print([x in turn.messages[1]["content"] for x in ('never push', 'never touch prod')]); turn.messages += some()""")
    assert out == "[True, True]\n[True, True]"


def test_every_request_begins_with_the_one_before(lane, tmp_path):
    """Else the provider reads all of it again, at ten times the price. Also after a restart."""
    kw = {"turn": {"thinking": "low"}, "config": {"limits": {"levels": ["low", "high"]}}}
    s = lane([{"python": "1"}, [{"python": "2"}, {"python": "3"}], "a", "b"], **kw)
    s.turn("one"), s.turn("two")
    s.close()
    t = lane(["c", {"python": "1"}, "d"], tmp=tmp_path, restarted="x", **kw)
    t.turn("three"), t.turn("four")
    sent = [(json.dumps(r["messages"]), json.dumps(r["tools"])) for r in s.requests + t.requests]
    assert len(sent) == 7 and all(b[0].startswith(a[0][:-1]) and a[1] == b[1] for a, b in zip(sent, sent[1:]))


def test_a_damaged_log_goes_on(lane, tmp_path):
    """A line that was cut off by a full disk, or a program that wrote there: the conversation must open and be valid."""
    d = tmp_path / ".lane/s/main"
    d.mkdir(parents=True)
    good = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": None, "tool_calls": [call("q", "1")]},
        {"role": "tool", "tool_call_id": "zz", "name": "python", "content": "whose?"},
    ]
    (d / "messages.jsonl").write_text(
        '5\n[1]\nnull\n"x"\n{"reset": 1}\n{"role": "user"}\n{"a": 1}\n'
        + "".join(json.dumps(m) + "\n" for m in good)
        + '{"role": "us'
    )
    s = lane(["fine"])
    s.turn("go")
    sent = s.requests[0]["messages"]
    assert (
        valid(sent)
        and [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "user"]
        and "no result" in sent[3]["content"]
    )


def test_a_shortened_agent_knows_its_kit_of_now(lane):
    s = lane([{"python": "print('y' * 30000)"}, "a", {"python": "print('y' * 30000)"}, "b"])
    s.turn("go")
    s.py(
        "edit(me.folder / 'kit.py', 'def wake(', 'def mine_new(): pass\\n\\n\\ndef wake(')\nfrom lane.api import compact; compact.compact(0)"
    )
    assert "def mine_new" in s.messages[0]["content"]
    (s.dir / "kit.py").write_text("def x(: 1")  # broken: the last version that loaded is the one in force
    s.turn("more")
    assert "→" in s.py("compact.compact(0)") and "def mine_new" in s.messages[0]["content"]


def test_the_cost_of_an_answer_counts_the_shortening(lane):
    paid = []

    def model(m):
        asked = "about to be shortened" in str(m["body"]["messages"][-1]["content"])
        paid.append(0.5 if asked else 0.01)
        out = reply(
            "notes" if asked else {"python": f"print('ab ' * 9000); {len(paid)}"} if len(paid) < 12 else "end"
        )
        return {
            **out,
            "usage": {"input": len(json.dumps(m["body"]["messages"])) // 4, "output": 1, "cost": paid[-1]},
        }

    s = lane(config={"limits": {"context": 40_000}})
    s.handlers["model"] = model
    s.turn("go")
    took = [b["took"] for b in s.blocks.values() if b.get("took")]
    assert 0.5 in paid and took[-1]["cost"] == pytest.approx(sum(paid))


# -- ask() and show() ---------------------------------------------------------------------------------------------------


def test_ask(lane):
    s = lane(
        [{"python": "from lane.api import ask; ask('which?', ['a', 'b'])", "wait": 0.3}, "I wait", "thanks"]
    )
    gate = threading.Event()
    s.handlers["ask"] = lambda m: (gate.wait(5), {"answer": "b"})[1]
    s.turn("go")
    gate.set()  # it is answered when the turn is long over
    s.wait_for(lambda: s.messages[-1]["content"] == "thanks")
    assert "'b'" in s.messages[-2]["content"]
    s.handlers["ask"] = lambda m: {"answer": None}
    assert s.py("ask('sure?', 'yes') is None") == "True"
    assert [m["options"] for m in s.sent if m["op"] == "ask"] == [["a", "b"], ["yes"]]


def test_show_takes_a_place_or_anything_else(lane, tmp_path):
    (tmp_path / "a.py").write_text("def f(): pass\n")
    (tmp_path / "bad.py").write_text("def f(:\n")
    (tmp_path / "C#").mkdir(), (tmp_path / "C#/a.cs").write_text("class A {}\n")
    s = lane()

    def shown(code):
        before = set(s.blocks)
        out = s.py(f"show({code})")
        kinds = "file", "say", "table", "page"
        new = [b for i, b in s.blocks.items() if i not in before and b["kind"] in kinds]
        assert len(new) == out.startswith("[shown to the user]"), out
        return (new[0]["kind"], new[0].get("code") or new[0].get("md")) if new else out

    for code, want in {
        "'a.py'": ("file", "def f(): pass"),
        "'bad.py:1'": ("file", "def f(:"),
        "'a.py: is done'": ("say", "a.py: is done"),
        "''": ("say", ""),
        "'https://x.y/z'": ("page", "https://x.y/z"),
        "{'a': 1}": ("table", "|  | value |\n|---|---|\n| a | 1 |"),
        "bash('echo a.py')": ("say", "```\na.py\n```"),  # what it printed, not the file
    }.items():
        assert shown(code) == want, code
    assert "class A {}" in str(shown("'C#/a.cs'")) and "None" in str(shown("None"))
    assert "has 1 lines" in shown("'a.py:9'")
    for x in ("src/a.py", "src/a.py:3", "./a.py:x"):  # no text, but a file that is not there
        assert "Error" in shown(repr(x)), x


def test_read_now_leaves_what_runs_running(lane):
    """The user presses enter again: the cell goes on beside it, and what was to come after it waits for the message."""
    s = lane(
        [
            [
                {"python": "bash('until [ -e go ]; do sleep .05; done')\nprint('built')", "wait": 60},
                {"python": "never = 1"},
            ],
            "I have read it",
            "it is built",
        ]
    )
    s.wire.send("user", text="build")
    s.wait_for(lambda: any(b["kind"] == "tool" for b in s.blocks.values()))
    s.wire.send("now")  # nothing waits: this does nothing
    time.sleep(0.3)
    assert len(s.requests) == 1
    s.wire.send("user", text="another way")
    s.wire.send("now")
    s.wait_for(lambda: len(s.requests) == 2)  # while the cell still runs
    cell, second, said = s.requests[1]["messages"][-3:]
    assert (
        "at line 1 of 2" in cell["content"]
        and "not run" in second["content"]
        and said["content"] == "another way"
    )
    (s.tmp / "go").touch()
    s.wait_for(lambda: any("built" in str(m["content"]) and m["role"] == "user" for m in s.messages[2:]))
    assert s.py("print('never' in globals())") == "False"


def test_read_now_keeps_half_a_thought(lane):
    def thinks(body):
        s.wait_for(lambda: any(m["op"] == "cancel" for m in s.sent))
        return {
            "message": {"role": "assistant", "content": "", "reasoning_content": "first I"},
            "finish": "stopped",
            "usage": {},
        }

    s = lane([thinks, "I have read it", "and this"])
    s.wire.send("user", text="think")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="not that")
    s.wire.send("now")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "idle" for m in s.sent))
    assert [m.get("reasoning_content") or m["content"] for m in s.messages[1:]] == [
        "think",
        "first I",
        "not that",
        "I have read it",
    ]
    assert [m["status"] for m in s.sent if m["op"] == "status"][:1] == ["working"] and "stopped" not in [
        m.get("status") for m in s.sent
    ]
    s.turn("next")  # nothing is left of it
    assert s.messages[-1]["content"] == "and this"


def test_a_flood_of_wake_is_cut_as_all_long_output_is(lane, tmp_path):
    s = lane([{"ipython": "for i in range(700): wake(f'epoch {i} ' + 'x' * 90)"}, "ok"])
    s.turn("go")
    said = s.requests[1]["messages"][-1]["content"]
    assert len(said) < 60_000 and "epoch 0 " in said and "epoch 699 " in said
    [whole] = (tmp_path / ".lane/s/main/out").glob("w*.txt")
    assert str(whole.relative_to(tmp_path)) in said and "epoch 350 " in whole.read_text()
