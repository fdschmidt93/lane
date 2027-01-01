"""The event loop, what wakes the agent, and hooks."""

import gc
import os
import sys
import threading
import time
import weakref

import pytest
from conftest import linux, pythons
from test_supervisor import Ui, start, texts  # noqa: F401
from test_supervisor import until as until_

from lane.core.live import Live
from lane.core.loop import Loop

ALL = "import time\nfrom lane.api import *\n"


made = []


@pytest.fixture(autouse=True)
def nothing_goes_on():
    """Its thread stays, but a timer that fires for ever would make the tests after it slow, which wait until the process is idle."""
    yield
    while made:
        made.pop().timers.drop(lambda t: True)


def bare():
    """A loop without a session: (the loop, what it reported)."""
    loop, told = Loop(Live({})), []
    made.append(loop)
    loop.report = lambda text, wake=False: told.append((text, wake))
    loop.start()
    return loop, told


def until(test, timeout=5):
    end = time.time() + timeout
    while not test():
        assert time.time() < end, "timeout"
        time.sleep(0.01)


def told(s, text, timeout=6):
    s.wait_for(
        lambda: any(text in m["content"] for m in s.messages if m["role"] in ("user", "tool")), timeout
    )


# -- timers --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seconds", [0, -5])
def test_a_repeated_timer_without_a_pause_neither_ends_nor_holds_up_the_rest(seconds):
    loop, _ = bare()
    n, got = [], []
    loop.timer(seconds, lambda: n.append(1), repeat=True)
    loop.timer(0.05, lambda: got.append(1))
    until(lambda: len(n) > 5 and got)
    t = time.process_time()
    time.sleep(0.5)
    assert time.process_time() - t < 0.4


def test_an_impossible_time_does_not_hold_up_other_timers():
    loop, _ = bare()
    got = []
    loop.timer(float("nan"), print)
    loop.timer(1e300, lambda: got.append("huge"))
    loop.timer(float("inf"), lambda: got.append("inf"), repeat=True)
    loop.timer(0.05, lambda: got.append("due"))
    until(lambda: got)
    assert got == ["due"]


def test_a_timer_of_a_loop_keeps_its_value():
    loop, _ = bare()
    got = []
    for n in range(3):
        loop.timer(0.01, lambda n=n: got.append(n))
    loop.timer(0.02, lambda e=None: got.append(e.on))
    until(lambda: len(got) == 4)
    assert sorted(map(str, got)) == ["0", "1", "2", "timer"]


def test_a_timer_and_a_rule_are_stopped_like_a_job():
    loop, _ = bare()
    n, got = [], []
    t, r = loop.timer(0.01, lambda: n.append(1), repeat=True), loop.on("x", lambda e: got.append(e))
    until(lambda: len(n) > 2)
    t.stop(), r.stop(), r.stop()
    time.sleep(0.05)
    before = len(n)
    loop.emit("x")
    time.sleep(0.2)
    assert len(n) == before and not got and t not in loop.timers


def test_the_lists_may_be_changed_by_hand():
    loop, _ = bare()
    got = []
    t = loop.timer(0.1, lambda: got.append("timer"))
    t["off"] = True
    time.sleep(0.15)
    assert not got
    t["off"] = False  # nobody tells the loop
    until(lambda: got)
    this = loop.timer(0.05, lambda: got.append("never"))
    loop.timers[:] = [t for t in loop.timers if t is not this]
    loop.timer(0.1, lambda: got.append("last"))
    until(lambda: "last" in got)
    assert got == ["timer", "last"]
    with pytest.raises(AttributeError):
        loop.timers = []


# -- rules ---------------------------------------------------------------------------------------------------------------------


def test_a_wrong_entry_does_not_stop_events_for_the_others():
    loop, told = bare()
    got, after = [], []
    loop.after = lambda e: after.append(e.on)
    loop.rules.append({"on": ["a", "b"], "do": print}), loop.rules.append({})
    loop.timers.append({"do": print})
    loop.rules.append({"on": "a", "do": lambda e: got.append("by hand")})  # this one is all right
    loop.on("a", lambda e: got.append(e.n))
    loop.timer(0.05, lambda: got.append("timer"))
    loop.emit("a", n=1), loop.emit("a", n=2)
    until(lambda: len(got) == 5 and len(after) == 2)
    assert len(told) == 4 and "with the rule {'on': ['a', 'b']" in told[0][0]
    for wrong in (["a", "b"], print), ("a", None):
        with pytest.raises(TypeError):
            loop.on(*wrong)
    with pytest.raises(TypeError):
        loop.timer(5, print("called too early"))


def test_functions_that_only_share_a_name_are_different_rules():
    loop, _ = bare()
    got = []

    class Box:
        def __init__(self, n):
            self.n = n

        def note(self, e):
            got.append(self.n)

    def make(n):
        def f(e):
            got.append(n)

        return f

    a = Box(1)
    loop.on("x", a.note), loop.on("x", Box(2).note), loop.on("x", make(3)), loop.on("x", make(4))
    loop.on("x", a.note)  # again
    loop.emit("x")
    until(lambda: len(got) >= 4)
    time.sleep(0.05)
    assert sorted(got) == [1, 2, 3, 4]


def test_one_function_for_two_matches(lane):
    s = lane()
    s.py(
        ALL
        + "got = []\n@on('x', job='a')\n@on('x', job='b')\ndef f(e): got.append(e.job)\nfor j in 'abc': emit('x', job=j)"
    )
    s.wait_for(lambda: s.py("sorted(got)") == "['a', 'b']", 3)
    s.py("@on('x', job='a')\ndef f(e): got.append(e.job)\nemit('x', job='a')")
    s.wait_for(lambda: s.py("sorted(got)") == "['a', 'a', 'b']", 3)


def test_a_rule_that_was_dropped_does_not_run_any_more():
    loop, _ = bare()
    got = []
    rule = {}

    def where(e):
        loop.rules.drop(lambda r: r is rule)
        return True

    rule = loop.on("x", lambda e: got.append(1), where=where)
    loop.emit("x")
    time.sleep(0.2)
    assert got == []


def test_events_wait_while_a_file_with_rules_is_loaded(lane):
    s = lane()
    lib = s.dir / "lib/mine.py"
    text = "from lane.api import on\nimport time\npause = 0\ntime.sleep(pause)\ngot = globals().get('got', [])\n@on('x')\ndef f(e, pause=pause): got.append(e.n)\n"
    lib.write_text(text)
    s.py(
        ALL
        + "import mine, threading\nstop = False\ndef send():\n    n = 0\n    while not stop: n += 1; emit('x', n=n); time.sleep(0.005)\n    return n\nj = bg(send)"
    )
    lib.write_text(text.replace("pause = 0", "pause = 0.5"))
    s.py("time.sleep(0.2); stop = True; n = j.wait()")
    s.wait_for(lambda: s.py("mine.got[-1] == n") == "True", 3)
    assert s.py("mine.got == list(range(1, n + 1))") == "True"


def test_a_new_version_of_a_handler_gets_the_events_that_wait(lane):
    s = lane(["seen"])
    lib = s.dir / "lib/mine.py"
    lib.write_text(
        "from lane.api import on\nimport time\ngot = globals().get('got', [])\n@on('x')\ndef f(e):\n    if e.n == 1:\n        while OLD: time.sleep(0.01)\n    got.append(e.n)\nOLD = 1\n"
    )
    s.py(ALL + "import mine\nfor n in range(4): emit('x', n=n)")
    s.wait_for(lambda: s.py("mine.got") == "[0]")
    lib.write_text(lib.read_text().replace("while OLD", "while 0"))
    s.wait_for(lambda: s.py("mine.got").endswith("[0, 2, 3]"))
    told(s, "handler f for 'x' failed: stopped, as it was defined again. loop.retry() runs it again")
    assert s.py("loop.retry(), mine.got") == "('1 retried, 0 failed again', [0, 2, 3, 1])"


def test_events_come_in_order_and_none_is_lost():
    loop, _ = bare()
    got = []
    loop.on("x", lambda e: got.append((e.t, e.n)))

    def send(t):
        for n in range(2000):
            loop.emit("x", t=t, n=n)

    ts = [threading.Thread(target=send, args=(i,)) for i in range(5)]
    [t.start() for t in ts]
    until(lambda: len(got) == 10_000, 20)
    assert all([n for t, n in got if t == i] == list(range(2000)) for i in range(5))
    assert len(loop.log) == 2000


def test_retry_asks_where_again():
    loop, _ = bare()
    got, ready = [], []

    def where(e):
        return ready[0] == e.n

    loop.on("x", lambda e: got.append(e.n), where=where)
    loop.emit("x", n=1), loop.emit("x", n=2)
    until(lambda: len(loop.failed) == 2)
    ready.append(2)
    assert loop.retry() == "2 retried, 0 failed again"
    until(lambda: got)
    assert got == [2]


# -- what wakes the agent -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["policy", "describe"])
@pytest.mark.parametrize("how", ["1/0", "\n    while True: pass", "raise SystemExit"])
def test_a_broken_policy_still_lets_it_wake(lane, name, how):
    s = lane(["start", "awake", "again"])
    s.turn("go")
    s.py(ALL + f"loop.limit = 0.3\ndef bad(e): {how}\nattention.{name} = bad")
    s.py("j = bg(bash, 'echo first')")
    told(s, "job.exit")
    s.wait_for(lambda: any(m["content"] == "awake" for m in s.messages))
    s.wire.send("message", id="m", sender="other", text="are you there?")
    told(s, "are you there?")
    assert "describe(e) of attention.py failed" in str(s.messages)


@pytest.mark.parametrize("value", ["None", "['a', 'list']"])
def test_a_describe_that_returns_no_text_loses_nothing(lane, value):
    s = lane([{"python": "j = bg(bash, 'echo first'); import time; time.sleep(1)"}, "two", "three"])
    s.py(ALL + f"attention.describe = lambda e: {value}")
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="not the old API")
    told(s, "not the old API"), told(s, "job.exit"), told(s, "describe(e) returned a")


def test_an_endless_policy_in_its_own_copy_is_stopped(lane):
    s = lane(["awake"])
    s.py(
        """loop.limit = 0.3\nedit(me.copy_of("attention"), '        job = _job(e)\\n        known', '        while True: pass\\n        known')"""
    )
    s.py("j = bg(bash, 'echo first')")
    told(s, "job.exit")


def test_a_timer_that_fails_wakes_the_agent(lane):
    s = lane(["I will look later", "I see"])
    s.turn("go")
    s.py("loop.timer(0.1, lambda: wakeup('is it through?'))")
    told(s, "NameError")
    s.wait_for(lambda: s.messages[-1]["content"] == "I see")


def test_a_broken_handler_is_told_once_and_wakes_once(lane):
    s = lane()
    s.py(
        ALL
        + "loop.on('tick', lambda e: 1 / 0, where=lambda e: e.n > 0)\nloop.on('*', lambda e: e.n)\nloop.timer(0.05, lambda: emit('tick', n=1), repeat=True)"
    )
    s.wait_for(lambda: s.requests)
    time.sleep(1)
    assert len(s.requests) <= 3


def test_a_failure_does_not_keep_the_values_of_its_function():
    class Big:
        pass

    loop, told = bare()
    held = weakref.WeakSet()

    def fail():
        big = Big()
        held.add(big)
        raise ValueError(1)

    loop.on("x", fail)
    loop.emit("x")
    until(lambda: loop.failed and told)
    until(lambda: gc.collect() is not None and not held)
    assert "fail" in repr(loop.failed) and "test_loop.py:" in told[0][0]


def test_an_agent_at_rest_hears_of_a_handler_that_failed_in_its_turn(lane):
    s = lane(
        [
            {
                "python": "loop.on('*', lambda e: wakeup(e.on)); loop.timer(0.7, lambda: loop.emit('users.ready')); 1"
            },
            "I wait",
            "I see",
        ]
    )
    s.turn("go")
    s.wait_for(lambda: s.messages[-1]["content"] == "I see", 4)


PLUGIN = {
    "timer": """from lane.live import state
def beat(): state.loop.timer(0.5, beat)
beat()
""",
    "rule": """from lane.api import loop, on
def beat(): loop.timer(0.5, beat)
@on("turn.start")
def f(e): beat()
""",
}


@pytest.mark.parametrize("how", PLUGIN)
def test_a_timer_of_a_file_that_sets_itself_again_is_not_waited_for(lane, tmp_path, how):
    (tmp_path / ".lane/plugins").mkdir(parents=True)
    f = tmp_path / ".lane/plugins/beat.py"
    f.write_text(PLUGIN[how])
    s = lane()
    s.turn("go")
    for _ in range(3):
        assert (
            s.py("from lane.live import turn; sum(not t.get('fired') for t in loop.timers), turn.waiting()")
            == "(1, 0)"
        )
        time.sleep(0.3)
    if how == "timer":  # saved again, there is still one of it
        f.write_text(PLUGIN[how].replace("\nbeat()", "\nx = beat()"))
        s.py("1")
        time.sleep(0.6)
        assert s.py("sum(not t.get('fired') for t in loop.timers), turn.waiting()") == "(1, 0)"
    s.py("def look(): loop.timer(0.3, look)\nlook()")  # its own promise is waited for
    time.sleep(0.5)
    assert s.py("turn.waiting()") == "1"


async def test_an_agent_whose_handler_still_works_has_not_reported_yet(start, tmp_path):  # noqa: F811
    text = "import time\nfrom lane.api import on, wake, state\nran = []\n@on('turn.end')\ndef check(e):\n    if state.parent and not ran: ran.append(1); time.sleep(1); wake('repair it')\n"
    (tmp_path / "home/plugins").mkdir(parents=True)
    (tmp_path / "home/plugins/checks.py").write_text(text)
    seen = []
    sup = await start(
        {
            "main": [
                {"python": "agent('go', name='sub')"},
                "started",
                *[lambda b: seen.append(b["messages"][-1]["content"]) or "heard"] * 2,
            ],
            "sub": ["interim", "repaired"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until_(lambda: "heard" in texts(s))
    assert seen == ["[agent sub done]\nrepaired"]


async def test_an_agent_that_says_nothing(start):  # noqa: F811
    seen = []
    sup = await start(
        {
            "main": [
                {"python": "agent('go', name='sub')"},
                "started",
                lambda b: seen.append(b["messages"][-1]["content"]) or "heard",
            ],
            "sub": [{"python": "1"}, ""],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until_(lambda: "heard" in texts(s))
    assert seen == ["[agent sub done, without an answer]"]


async def test_an_agent_that_waits_for_a_timer_has_not_reported_yet(start):  # noqa: F811
    seen = []
    sup = await start(
        {
            "main": [
                {"python": "agent('go', name='sub')"},
                "started",
                lambda b: seen.append(b["messages"][-1]["content"]) or "heard",
            ],
            "sub": [
                {"python": "loop.timer(1, lambda: wake('look now')); 1"},
                "I look later",
                "it is through",
            ],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until_(lambda: "heard" in texts(s))
    assert seen == ["[agent sub done]\nit is through"]


def test_only_timers_that_will_run_are_waited_for(lane):
    s = lane()
    s.py(
        "from lane.live import turn\nt = loop.timer(60, lambda: 1); u = loop.timer(60, lambda: 1, repeat=True)"
    )
    assert s.py("a = turn.waiting(); t['off'] = True; a, turn.waiting()") == "(1, 0)"


def test_a_handler_of_its_own_turns_that_fails_starts_none(lane):
    s = lane(["one", "two"])
    s.py("loop.on('turn.end', lambda e: e.nope)")
    s.turn("go")
    time.sleep(0.5)
    assert s.messages[-1]["content"] == "one"
    s.turn("go on")
    assert "no 'nope'" in s.messages[-2]["content"]


# -- hooks ---------------------------------------------------------------------------------------------------------------------

WRONG = [
    ("tool.call", "5"),
    ("tool.call", "'text'"),
    ("shell", "5"),
    ("shell", "False"),
    ("context", "5"),
    ("request", "'x'"),
    ("input", "5"),
    ("answer", "5"),
    ("compact", "5"),
    ("tool.result", "5"),
    ("prompt", "5"),
]


def test_a_broken_hook_or_renderer_is_told_once(lane):
    s = lane([{"python": "1"}, {"python": "2"}, {"python": "3"}, "ok"])
    s.py(ALL + "@hook('tool.result')\ndef h(text, call): 1/0\n@render('tool')\ndef r(b): 1/0")
    s.turn("go")
    assert [str(s.messages).count(x) for x in ("[hook h for", "[renderer r failed")] == [1, 1]


@pytest.mark.parametrize("name,value", WRONG)
def test_a_hook_that_returns_the_wrong_kind_is_skipped_and_told(lane, name, value):
    s = lane([{"python": "bash('echo hi')"}, "fine", "ok"])
    s.py(ALL + f"@hook({name!r})\ndef wrong(x, *more): return {value}")
    s.turn("go")
    s.py("compact.compact(); prompt.build(); None")
    s.turn("and then")
    assert any(m["content"].startswith("hi") for m in s.messages if m["role"] == "tool") and "fine" in [
        b.get("md") for b in s.blocks.values()
    ]
    assert f"[hook wrong for {name!r} failed and was skipped: TypeError: it returned " in str(
        s.messages
    ).replace("\\'", "'")
    assert s.messages[-1]["content"] == "ok" and isinstance(s.messages[0]["content"], str)


@pytest.mark.parametrize(
    "name,value",
    [
        ("tool.call", "{'args': x['args']}"),
        ("tool.call", "{**x, 'args': 'text'}"),
        ("tool.call", "x.clear()"),
        ("request", "{}"),
        ("request", "x.clear()"),
    ],
)
def test_half_a_call_or_request_is_skipped(lane, name, value):
    s = lane([{"python": "hooks.drop(lambda h: True); 6*7"}, "ok"])
    s.py(ALL + f"hooks.append({{'name': 'shell', 'do': print}})\n@hook({name!r})\ndef h(x): return {value}")
    s.turn("go", 5)
    assert "42" in [
        m["content"] for m in s.messages if m["role"] == "tool"
    ] and "failed and was skipped: TypeError: it left" in str(s.messages)


def test_a_hook_that_works_with_threads_is_not_asked_again(lane):
    s = lane()
    s.py(
        ALL
        + """from concurrent.futures import ThreadPoolExecutor
n, p = [], ThreadPoolExecutor(2)
@hook('shell')
def f(script):
    n.append(script)
    if len(n) < 20: list(p.map(bash, ['true', 'true'])); bg(lambda: bash('true')).wait()"""
    )
    s.py("bash('echo hi'); None")
    assert s.py("n") == "['echo hi']"
    s.py("p.submit(bash, 'echo later').result()")  # by a thread that the hook has started
    assert s.py("n") == "['echo hi', 'echo later']"


@pytest.mark.parametrize("name", ["input", "answer", "compact"])
def test_stop_ends_a_hook_that_hangs(lane, name):
    s = lane([{"python": "1"}, "fine", "later"])
    s.py(
        ALL
        + f"stuck = True\n@hook({name!r})\ndef hang(x):\n    open('begun', 'w').close()\n    {'time.sleep(60 * stuck)' if name == 'input' else 'while stuck: pass'}"
    )
    if name == "compact":
        s.py("compact.limits = lambda: {'on': True, 'at': 1, 'keep': 1}")
    s.wire.send("user", text="go")
    s.wait_for((s.tmp / "begun").exists)
    s.wire.send("stop")
    s.wait_for(
        lambda: (
            any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent)
            or any(m["op"] == "kept" for m in s.sent)
        ),
        8,
    )
    s.py("stuck = False")
    s.script[:] = ["later"]
    s.turn("again")
    assert s.messages[-1]["content"] == "later"


def test_a_hook_may_ask_the_user_about_a_message(lane):
    s = lane(["fine", "ok"])
    answer = threading.Event()
    s.handlers["ask"] = lambda m: answer.wait(20) and {"answer": "no"}
    s.py(ALL + "@hook('input')\ndef f(text): return f'{text} {ask(text)}'")
    s.wire.send("user", text="one"), s.wire.send("user", text="two"), s.wire.send("ping")
    s.wait_for(lambda: any(m["op"] == "ask" for m in s.sent) and any(m["op"] == "pong" for m in s.sent))
    answer.set()
    told(s, "two no")
    assert [t for m in s.messages for t in ("one no", "two no") if t in m["content"]] == ["one no", "two no"]


@pytest.mark.parametrize("name", ["answer", "compact", "prompt"])
def test_a_block_where_nothing_can_be_stopped_loses_nothing(lane, name):
    s = lane(["the reply", "ok"])
    s.py(
        ALL
        + f"@hook({name!r})\ndef no(x): raise Block('why')\ncompact.limits = lambda: {{'on': True, 'at': 1, 'keep': 1}}"
    )
    s.turn("go"), s.turn("go")
    assert [m["content"] for m in s.messages if m["role"] == "assistant"] == ["the reply", "ok"]
    assert (
        "[not shown: why]" in str(s.blocks)
        if name == "answer"
        else "was skipped: Block: why" in str(s.requests)
    )


def test_async_commands_run(lane):
    s = lane()
    s.py(
        ALL
        + "@command('deploy')\nasync def deploy(args): return 'did ' + args\n@command('plain', 'no args')\ndef plain(): return 'plain'"
    )
    s.wire.send("command", line="/deploy it"), s.wire.send("command", line="/plain it")
    s.wait_for(lambda: {"did it", "plain"} <= {b.get("text") for b in s.blocks.values()}, 4)


def test_a_broken_guard_in_a_library_of_the_project_does_not_lock_the_agent_out(lane, tmp_path):
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/guard.py").write_text(
        "from lane.api import hook\n@hook('tool.call')\ndef g(call): return call.nope\n"
    )
    s = lane([{"python": "1 + 1"}, "ok"])
    s.py("import guard")
    s.turn("go")
    assert s.messages[-2]["content"] == "2" or s.messages[-3]["content"] == "2"


# -- things that go on for ever ---------------------------------------------------------------------------------------------------


def test_the_user_can_stop_an_agent_that_starts_turn_after_turn(lane):
    s = lane(["one", {"bash": "sleep 30"}, "never"])
    s.py("loop.on('turn.end', lambda e: wake('go on'))")
    s.wire.send("user", text="go")
    s.wait_for(lambda: any("sleep 30" in str(b.get("args")) for b in s.blocks.values()))
    time.sleep(0.2)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 6)
    time.sleep(0.5)
    assert len(s.requests) == 2
    s.wire.send("user", text="and now")
    told(s, "and now")


def test_events_that_make_events_for_ever_leave_the_agent_usable(lane):
    s = lane([{"python": "1+1"}, "fine"])
    s.py(
        ALL
        + "@on('a')\ndef a(e): emit('b')\n@on('b')\ndef b(e): emit('a')\n@on('c')\ndef c(e): emit('c')\nemit('a'); emit('c')"
    )
    s.turn("go")
    assert s.messages[-1]["content"] == "fine"
    assert (
        s.py(
            "loop.rules.drop(lambda r: True); time.sleep(0.2); n = loop.log[-1].id; time.sleep(0.1); loop.log[-1].id - n"
        )
        == "0"
    )


def test_a_handler_for_everything_does_not_hear_of_itself():
    loop, _ = bare()
    loop.on("*", lambda e: loop.emit("seen", what=e.on))
    loop.on("step", lambda e: loop.emit("step", n=e.n + 1) if e.n < 5 else None)
    loop.emit("step", n=1)
    time.sleep(0.3)
    assert [e.n for e in loop.log if e.on == "step"] == [1, 2, 3, 4, 5]
    assert sorted(e.what for e in loop.log if e.on == "seen") == ["step"] * 5


# -- under load, and at odd moments ------------------------------------------------------------------------------------------------


def test_stopping_functions_that_use_the_loop_never_blocks_it(lane):
    s = lane()
    s.py(
        ALL
        + """got = []\non("mark", lambda e: got.append(1))\ndef spin():\n    while True: emit("x"); hold("y")\ndef spin2():\n    while True:\n        emit("x")\n        hold("y")"""
    )
    s.py(
        """for i in range(25):
    j = bg(spin2 if i % 5 else spin); time.sleep(0.005); j.stop()
    assert not j.running
loop.pending.clear()
emit("mark"); hold("z")""",
        60,
    )
    s.wait_for(lambda: s.py("got") == "[1]", 30)


def test_timers_added_while_others_fire_are_not_lost():
    loop, _ = bare()
    was = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(400):
            loop.timer(0, lambda: None)
        for _ in range(3000):
            loop.timer(3600, lambda: None)
        until(lambda: not any(t["at"] < time.time() for t in list(loop.timers)), 20)
    finally:
        sys.setswitchinterval(was)
    assert len(loop.timers) == 3000


def test_a_handler_that_always_fails_is_told_once():
    loop, told = bare()

    def tick():
        raise ValueError(time.time())

    loop.timer(0.02, tick, repeat=True)
    until(lambda: len(loop.failed) > 5)
    assert len(told) == 1 and "ValueError" in told[0][0] and told[0][1]
    assert loop.retry() == "1 retried, 1 failed again"


def test_the_same_text_waits_only_once(lane):
    s = lane(
        [
            {
                "python": "t = loop.timer(0.05, lambda: wake('check it'), repeat=True); import time; time.sleep(0.6); loop.timers.drop(lambda x: True); 1"
            },
            "ok",
        ]
    )
    s.turn("go")
    assert str([m["content"] for m in s.messages if m["role"] == "user"]).count("check it") == 1


def test_equal_messages_all_arrive(lane):
    s = lane([{"python": "import time; time.sleep(0.6)"}, "ok"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    for n in range(3):
        s.wire.send("message", id=f"m{n}", sender="sub", text="+1")
    s.wait_for(lambda: s.messages[-1]["content"] == "ok")
    assert str(s.messages).count("+1") == 3


SLOW = """usual = attention.policy
def slow(e):
    if e["on"] == "busy": time.sleep(0.6)
    out = usual(e)
    if e["on"] == "job.exit": time.sleep(0.2)
    return out
attention.policy = slow
"""


def test_the_end_of_a_replaced_job_is_not_told_as_the_end_of_the_new_one(lane):
    s = lane(["x"])
    s.py(
        ALL
        + SLOW
        + 'a = bg(bash, "echo first; sleep 0.2", name="t")\nemit("busy"); a.done.wait(); time.sleep(0.1)\nb = bg(bash, "sleep 3", name="t")'
    )
    assert s.py("a.running, b.name, b.running") == "(False, 't', True)"
    told(s, "[shell t finished]")
    assert [m["content"] for m in s.messages if m["role"] == "user"] == ["[shell t finished]\nfirst"]


def test_what_you_waited_for_is_not_told_again(lane):
    s = lane()
    s.py(ALL + SLOW + "j = bg(bash, 'true')\nj.done.wait(); time.sleep(0.1); j.wait()")
    time.sleep(0.5)
    assert s.py("attention.inbox") == "[]" and not any(m["op"] == "model" for m in s.sent)


@pytest.mark.parametrize("python", pythons())
def test_dropping_a_rule_or_timer_stops_what_it_does(lane, python):
    s = lane(python=python)
    s.py(
        ALL
        + """def stuck(e):
    while True:
        try:
            while True: pass
        except BaseException: pass
loop.on("a", stuck); emit("a"); loop.timer(0, lambda: time.sleep(60), repeat=True)"""
    )
    s.wait_for(lambda: s.py("[bool(x.get('guard')) for x in (*loop.rules, *loop.timers)]") == "[True, True]")
    s.py("loop.rules.drop(lambda r: r['on'] == 'a'), loop.timers.drop(lambda t: True)")
    s.wait_for(
        lambda: (
            s.py("import threading; sum(t.name == 'lane-handler' for t in threading.enumerate())")
            in ("0", "1")
        ),
        8,
    )  # sleep() itself cannot be hit
    s.wait_for(lambda: s.py("loop.failed, attention.inbox") == "([], [])", 2)


# -- restart -----------------------------------------------------------------------------------------------------------------------


def test_a_process_that_replaces_another_knows_that_timers_are_gone(lane, tmp_path):
    s = lane(["set again"], restarted="it ended", timers=2)
    told(s, "timers or rules are there")
    s.wait_for(lambda: s.messages[-1]["content"] == "set again")


def test_handlers_from_cells_come_back_when_asked_for(lane, tmp_path):
    s = lane()
    (
        s.py("!true\ndef f(): return 1"),
        s.py(ALL + "@on('a')\ndef _(e): notify('A')"),
        s.py("@on('b')\ndef _(e): notify('B')"),
        s.py("@on('b', n=1)\ndef _(e): notify('C')"),
    )
    s.proc.kill(), s.proc.wait()
    t = lane(tmp=tmp_path, restarted="test")
    t.py("for c in me.cells: c.run()")
    assert t.py("f()") == "1"
    t.py("emit('a'); emit('b', n=1)")
    t.wait_for(lambda: sorted(m["text"] for m in t.sent if m["op"] == "notify") == ["A", "B", "C"], 4)


# -- hooks and commands, wherever they are ------------------------------------------------------------------------------------------


def test_a_hook_that_would_never_work_is_an_error(lane, tmp_path):
    s = lane()
    (s.dir / "plugins").mkdir(exist_ok=True)
    assert "there is no hook 'bash'; there are input, prompt, context" in s.py(
        ALL + "@hook('bash')\ndef f(script): raise Block('no')"
    )
    s.py(ALL + "@hook('write')\nasync def guard(path): raise Block('no')\nopen('a.txt', 'w').close()")
    s.wait_for(
        lambda: (
            "hook guard for 'write' failed and was skipped: TypeError: it returned coroutine"
            in s.py("from lane.live import attention; attention.inbox")
        )
    )


def test_the_interface_knows_the_commands_there_are(lane):
    s = lane()
    names = lambda: {
        k: v
        for k, v in [m["value"] for m in s.sent if m["op"] == "ui.set" and m["name"].startswith("commands:")][
            -1
        ].items()
        if k != "compact" and not k.startswith("skill")
    }
    lib = s.dir / "lib/mine.py"
    lib.write_text(
        "from lane.api import command\n@command('/one')\ndef one(args):\n    'first'\n    return 'ran ' + args\n@command('two')\ndef two(args): 'second'\n"
    )
    s.py("import mine")
    s.wait_for(lambda: names() == {"one": "first", "two": "second"})
    s.wire.send("command", line="/one x")
    s.wait_for(lambda: any(b.get("text") == "ran x" for b in s.blocks.values()))
    lib.write_text(lib.read_text().partition("@command('two')")[0])
    s.py("1")
    s.wait_for(lambda: names() == {"one": "first"})


def test_a_failing_command_tells_the_user(lane):
    s = lane()
    s.py(ALL + "@command('deploy')\ndef deploy(args): return 1/0")
    s.wire.send("command", line="/deploy now")
    s.wait_for(lambda: any("ZeroDivisionError" in str(b.get("text")) for b in s.blocks.values()), 4)


HOOKS = """from lane.api import Block, hook, on
seen = []
def note(x): seen.append(x)
@hook("input")
def a(text): note("input"); return text + " +input"
@hook("prompt")
def b(text): note("prompt"); return text + " +prompt"
@hook("context")
def c(messages): note("context"); return [*messages, {"role": "user", "content": "+context"}]
@hook("request")
def d(body): note("request"); body["thinking"] = "high"
@hook("tool.call")
def e(call): note("tool.call"); call["args"]["code"] += "\\nprint('+call')"
@hook("shell")
def f(script): note("shell"); return script + "; echo +shell"
@hook("write")
def g(path):
    if path.endswith("no.txt"): raise Block("not this one")
@hook("tool.result")
def h(text, call): return f"{text} +result of {call['name']}"
@hook("answer")
def i(text): note("answer"); return text + " +answer"
@on("turn.end")
def k(e): note("turn.end")
"""


@pytest.mark.parametrize("where", ["session", "project", "kit", "lib", "cell"])
def test_all_hooks_from_everywhere(lane, where, tmp_path):
    plugins = {"session": tmp_path / ".lane/s/main/plugins", "project": tmp_path / ".lane/plugins"}
    if where in plugins:
        plugins[where].mkdir(parents=True)
        (plugins[where] / "myhooks.py").write_text(HOOKS)
    s = lane(
        [
            {
                "python": "print(bash('echo hi'))\ntry: open('no.txt', 'w')\nexcept Exception as e: print(e)\nopen('yes.txt', 'w').close()"
            },
            "final",
        ]
    )
    if where == "kit":
        with open(s.dir / "kit.py", "a") as f:
            f.write(HOOKS)
    if where == "lib":
        (s.dir / "lib/myhooks.py").write_text(HOOKS)
    s.py(HOOKS if where == "cell" else "import kit as myhooks" if where == "kit" else "import myhooks")
    s.turn("go")
    assert [m["content"] for m in s.messages[1:]] == [
        "go +input",
        "",
        "hi\n+shell\nnot this one\n+call +result of ipython",
        "final",
    ]
    assert s.requests[-1]["messages"][-1]["content"] == "+context" and s.requests[-1]["thinking"] == "high"
    assert [b["md"] for b in s.blocks.values() if b["kind"] == "text"][-1] == "final +answer" and (
        tmp_path / "yes.txt"
    ).exists()
    said = s.py("print(seen)" if where == "cell" else "print(myhooks.seen)")
    first = "['prompt', 'tool.call', 'input'" if where in plugins else "['input'"
    assert said.startswith(
        first + ", 'context', 'request', 'tool.call', 'shell', 'context', 'request', 'answer', 'turn.end'"
    )


def test_a_hook_that_does_what_it_is_asked_about_is_not_asked_again(lane):
    s = lane()
    s.py(
        ALL
        + "@hook('shell')\ndef f(script): bash('echo inner >> n')\n@hook('write')\ndef w(path): open('writes.log', 'a').write('x')"
    )
    assert s.py("bash('echo hi')") == "hi" and s.py("bash('cat n').lines") == "['inner', 'inner']"
    s.py("open('x.txt', 'w').close()")
    assert s.py("open('writes.log').read(), attention.inbox") == "('x', [])"


def test_a_saved_file_never_doubles_its_hooks_rules_and_timers(lane):
    s = lane()
    kit = s.dir / "kit.py"
    more = "\nfrom lane.api import hook\ndef check(): return 0\nloop.timer(60, check, repeat=True)\n@hook('shell')\ndef g(script): return script + '0'\nloop.on('x', lambda e: check())\n"
    kit.write_text(kit.read_text() + more)
    count = "from lane.live import hooks\nlen(loop.rules), len(loop.timers), len(hooks.hooks)"
    assert s.py(count).endswith("(1, 1, 1)")
    for i in range(1, 4):
        kit.write_text(
            kit.read_text().replace(f"return {i - 1}", f"return {i}").replace(f"'{i - 1}'", f"'{i}'")
        )
        assert s.py(count).endswith("(1, 1, 1)")
    assert s.py("print(bash('echo n'))") == "n3"
    kit.write_text(kit.read_text() + "\ndef broken(:\n")
    assert s.py(count).endswith("(1, 1, 1)")
    kit.write_text(kit.read_text().partition("\nfrom lane.api import hook\n")[0])
    assert s.py(count).endswith("(0, 0, 0)")


@pytest.mark.parametrize("name", ["fetch", "put", "after"])
def test_a_broken_function_of_attention_can_be_repaired(lane, name):
    s = lane(["one", "two", "three"])
    s.py(ALL + f"was = attention.{name}\ndef bad(*a, **k): 1/0\nattention.{name} = bad")
    s.wire.send("user", text="first"), time.sleep(0.4)
    s.py("bg(bash, 'echo x')"), time.sleep(0.3)
    assert sum(b["kind"] == "notice" for b in s.blocks.values()) < 4  # it does not try for ever
    s.py(f"attention.{name} = was")
    s.wire.send("user", text="second")
    told(s, "second")


def test_a_failing_function_for_lines_of_a_job_is_told_once(lane):
    s = lane(["I see"] * 5)
    s.py(
        "def f(line): loop.timer(0, lambda: 1 / 0) if line == 'a' else line.nope\nj = bg(bash, 'echo a; sleep 0.3; echo b; sleep 0.3; echo c').on_line('.', f)"
    )
    told(s, "has no attribute 'nope'"), told(s, "ZeroDivisionError")
    time.sleep(0.5)
    assert str(s.messages).count("'nope'") == 1


def test_retry_runs_the_very_function_that_failed():
    loop, told = bare()
    got, ready = [], []
    loop.on("x", lambda e: got.append("other"))
    loop.on("x", lambda e: got.append("mine") if ready else 1 / 0)
    loop.emit("x")
    until(lambda: told and got)
    ready.append(1)
    assert loop.retry() == "1 retried, 0 failed again" and got == ["other", "mine"]


def test_the_job_of_an_event_is_the_job(lane):
    """All agents write e.job.out and `e.job is j`; as a mere name the first failed, and the second was never true, without a word."""
    s = lane()
    s.py("""got = []
def ended(e):
    if e.job is j: got.append((e.job.out, e.job.returncode, f'{e.job} failed', e['job']))
loop.on('job.exit', ended)
j = bg(bash, 'echo a; exit 3', name='x')""")
    until(lambda: s.py("got") == "[('a\\n', 3, 'x failed', 'x')]")
    assert (
        s.py("j == 'x', j in ('w', 'x'), {'x': 1}[j], j == 'y', j != bg(bash, 'true', name='x')")
        == "(True, True, 1, False, True)"
    )  # as a name


def test_a_stop_never_leaves_a_lock_taken():
    """Whatever line it hits: Python comes to that of the `with` again at its end."""
    from lane.core.loop import Guard, force

    locks = [threading.Lock(), threading.Lock()]

    def work():
        with locks[0], locks[1]:
            done.append(1)
        done.append(2)

    for n in range(1, 9):
        guard, done, seen = Guard(), [], iter([False] * n)  # n: at which line it comes
        force.once(
            threading.get_ident(), lambda first=iter([True]), seen=seen: next(first, None) or next(seen, True)
        )
        guard.run(work)
        assert not any(lock.locked() for lock in locks), n
    assert done == [1, 2]


def test_a_job_that_ends_during_the_cell_that_started_it_is_told_next(lane):
    """The cell might have waited for it, so its end is held back until the cell is over, and no longer."""
    seen = []
    s = lane(
        [
            {"python": "import time\nj = bg(lambda: 'found it', name='quick')\ntime.sleep(.5)"},
            lambda b: seen.append(b["messages"][-1]["content"]) or "ok",
        ]
    )
    s.turn("go")
    assert seen == ["[function quick finished]\n'found it'"]


def test_a_stopped_cell_does_not_go_on_in_the_next(lane):
    s = lane()
    s.py("import asyncio; seen = []\nasync def work():\n    await asyncio.sleep(2); seen.append(1)")
    s.wire.send("python", text="await work()", quiet=True)
    s.wait_for(
        lambda: any(
            (b.get("args") or {}).get("code") == "await work()" and b.get("state") == "running"
            for b in s.blocks.values()
        )
    )
    time.sleep(0.3)
    s.wire.send("stop")
    s.wait_for(
        lambda: any(
            (b.get("args") or {}).get("code") == "await work()" and b.get("state") != "running"
            for b in s.blocks.values()
        ),
        1.5,
    )
    assert s.py("await asyncio.sleep(2.2); seen") == "[]"


def test_a_job_that_has_ended_lets_go_of_what_it_worked_on(lane):
    s = lane()
    s.py(
        "import gc, weakref\nclass Table: pass\nt = Table(); seen = weakref.ref(t)\nj = bg(lambda x: None, t); j.wait(5); del t"
    )
    assert s.py("gc.collect(); seen() is None, j.running") == "(True, False)"


def test_a_guard_sees_what_a_script_is_given(lane):
    s = lane()
    s.py(
        "from lane.api import Block, hook\n@hook('shell')\ndef guard(script, args):\n    if 'prod' in args: raise Block('not there')"
    )
    assert "not there" in s.py("bash('echo \"$1\"', 'prod')") and "test" in s.py(
        "print(bash('echo \"$1\"', 'test'))"
    )


@linux
@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_what_cannot_be_written_down_does_not_run_and_says_so_in_a_line(lane):
    s = lane([{"python": "open('ran', 'w')"}, "end"])
    out = s.dir / "out"
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o500)
    try:
        s.turn("go")
        [result] = [m["content"] for m in s.messages if m["role"] == "tool"]
        assert result == "[not run: the folder of this conversation cannot be written (Permission denied)]"
        s.wire.send("command", line="/compact")
        s.wait_for(lambda: any(str(b.get("text")).startswith("not run:") for b in s.blocks.values()))
        assert not (s.tmp / "ran").exists()
    finally:
        out.chmod(0o700)
