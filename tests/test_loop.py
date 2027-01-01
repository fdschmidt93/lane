"""The event loop, what wakes the agent, and hooks."""

import gc
import json
import os
import re
import subprocess
import sys
import threading
import time
import weakref

import pytest
from conftest import linux
from test_supervisor import Ui, start, texts  # noqa: F401
from test_supervisor import until as until_

from lane.core import loop as loops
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


def test_odd_times_neither_end_nor_hold_up_the_other_timers():
    loop, told = bare()
    n, got = [], []
    loop.timer(float("nan"), lambda: None)
    loop.timer(1e300, lambda: got.append("huge"))
    loop.timer(float("inf"), lambda: got.append("inf"), repeat=True)
    loop.timer(0.05, lambda: got.append("due"))
    until(lambda: got)
    began = time.monotonic()
    loop.timer(0, lambda: n.append(1), repeat=True)
    loop.timer(0.2, lambda: got.append("later"))
    until(lambda: len(n) > 5 and len(got) > 1)
    assert got == ["due", "later"] and not told
    assert len(n) < 150 * (time.monotonic() - began) + 5  # it does not use up a processor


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
    n, got, later = [], [], []
    t, r = loop.timer(0.01, lambda: n.append(1), repeat=True), loop.on("x", lambda e: got.append(e))
    until(lambda: len(n) > 2)
    t.stop(), r.stop(), r.stop()
    before = len(n)
    loop.emit("x")
    loop.timer(0.2, lambda: later.append(1))
    until(lambda: later)
    assert len(n) <= before + 1 and not got and t not in loop.timers


# -- rules ---------------------------------------------------------------------------------------------------------------------


def test_what_is_no_function_is_told_at_once():
    loop, _ = bare()
    for wrong in (["a", "b"], print), ("a", None):
        with pytest.raises(TypeError):
            loop.on(*wrong)
    with pytest.raises(TypeError):
        loop.timer(5, print("called too early"))


def test_what_counts_as_the_same_rule():
    loop, _ = bare()
    got, end = [], []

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
    both = Box("job")
    loop.on("x", both.note, job="a"), loop.on("x", both.note, job="b")  # one function for two matches
    loop.on("end", end.append)
    (
        loop.emit("x"),
        loop.emit("x", job="a"),
        loop.emit("x", job="b"),
        loop.emit("x", job="c"),
        loop.emit("end"),
    )
    until(lambda: end and len(got) >= 18)
    assert sorted(map(str, got)) == sorted([*"1234"] * 4 + ["job"] * 2)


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
        for n in range(500):
            loop.emit("x", t=t, n=n)

    ts = [threading.Thread(target=send, args=(i,)) for i in range(5)]
    [t.start() for t in ts]
    until(lambda: len(got) == 2500, 20)
    assert all([n for t, n in got if t == i] == list(range(500)) for i in range(5))


# -- what wakes the agent -------------------------------------------------------------------------------------------------------


def test_a_broken_policy_still_lets_it_wake(lane):
    s = lane(["start", "awake", "again", "and again"])
    s.turn("go")
    s.py(ALL + "was = attention.policy\ndef bad(e): 1/0\nattention.policy = bad")
    s.py("j = bg(bash, 'echo first')")
    told(s, "job.exit")
    s.wait_for(lambda: any(m["content"] == "awake" for m in s.messages))
    s.py("attention.policy = was\nattention.describe = lambda e: None")
    s.wire.send("message", id="m", sender="other", text="are you there?")
    told(s, "are you there?")
    assert "describe(e) of attention.py failed" in str(s.messages)


def test_an_endless_policy_in_its_own_copy_is_stopped(lane):
    s = lane(["awake"])
    s.py(
        """loop.limit = 0.3\nedit(me.copy_of("attention"), '        job = _job(e)\\n        known', '        while True: pass\\n        known')"""
    )
    s.py("j = bg(bash, 'echo first')")
    told(s, "job.exit")


def test_what_fails_again_and_again_is_told_once(lane):
    s = lane()
    s.py("loop.on('turn.end', lambda e: e.nope)")
    s.turn("go")
    time.sleep(0.4)
    assert len(s.requests) == 1  # a failure at its own turns causes no new ones
    s.py(
        ALL
        + "loop.on('tick', lambda e: 1 / 0, where=lambda e: e.n > 0)\ndef look(line): line.lost\n"
        + "bg(bash, 'echo a; echo b; echo c').on_line('.', look)\nloop.timer(0.02, lambda: emit('tick', n=1), repeat=True)"
    )
    told(s, "for 'tick' failed"), told(s, "'lost'")
    s.wait_for(lambda: int(s.py("len(loop.failed)")) > 20)
    s.turn("go on")
    once = "for 'tick' failed", "no attribute 'lost'", "no 'nope'"
    assert [str(s.messages).count(x) for x in once] == [1, 1, 1]
    # those of "go", "go on", the job that ended, and one for each of the two that it has to know of
    assert len(s.requests) <= 5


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


BEAT = {
    "timer": "from lane.live import state\ndef beat(): state.loop.timer(0.2, beat)\nbeat()\n",
    "rule": "from lane.api import loop, on\ndef beat(): loop.timer(0.2, beat)\n@on('turn.start')\ndef f(e): beat()\n",
}


def test_only_the_timers_of_an_agent_itself_are_waited_for(lane, tmp_path):
    """A report would never come if it waited for a timer of a plugin that sets itself again."""
    (tmp_path / ".lane/plugins").mkdir(parents=True)
    for name, text in BEAT.items():
        (tmp_path / f".lane/plugins/{name}.py").write_text(text)
    s = lane()
    s.turn("go")
    s.py("from lane.live import turn\nnow = lambda: (len(loop.timers), turn.waiting())")
    s.wait_for(lambda: s.py("len(loop.rang) > 5") == "True")
    assert s.py("now()") == "(2, 0)"
    # it takes a while to load, and the old one comes meanwhile
    again = "import time\ntime.sleep(0.5)\n" + BEAT["timer"].replace("\nbeat()", "\nx = beat()")
    (tmp_path / ".lane/plugins/timer.py").write_text(again)
    s.py("loop.rang.clear()")
    s.wait_for(lambda: s.py("len(loop.rang) > 3") == "True")
    assert s.py("now()") == "(2, 0)"  # saved again, there is still one of it
    s.py(
        "def look(): loop.timer(0.1, look)\nlook(); loop.timer(60, print, repeat=True); t = loop.timer(60, print)"
    )
    s.wait_for(lambda: s.py("sum('look' in x[2] for x in loop.rang) > 1") == "True")
    assert s.py("turn.waiting()") == "2"  # its own promises are
    assert s.py("t['off'] = True; turn.waiting()") == "1"


async def test_when_an_agent_reports_and_what(start, tmp_path):  # noqa: F811
    """Not before its handlers and timers are through, and also if it says nothing."""
    text = "import time\nfrom lane.api import on, wake, state\nran = []\n@on('turn.end')\ndef check(e):\n    if state.id == 'checked' and not ran: ran.append(1); time.sleep(0.5); wake('repair it')\n"
    (tmp_path / "home/plugins").mkdir(parents=True)
    (tmp_path / "home/plugins/checks.py").write_text(text)
    seen = []
    sup = await start(
        {
            "main": [
                {"python": "for n in ('checked', 'later', 'quiet'): agent('go', name=n)"},
                "started",
                lambda b: seen.append(b["messages"][-1]["content"]) or "heard",
            ],
            "checked": ["interim", "repaired"],
            "later": [
                {"python": "loop.timer(0.5, lambda: wake('look now')); 1"},
                "I look later",
                "it is through",
            ],
            "quiet": [{"python": "1"}, ""],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until_(lambda: "heard" in texts(s))
    assert sorted(re.split(r"\n(?=\[agent)", seen[0])) == [
        "[agent checked done]\ninterim\n\nrepaired",
        "[agent later done]\nI look later\n\nit is through",
        "[agent quiet done, without an answer]",
    ]


# -- hooks ---------------------------------------------------------------------------------------------------------------------

WRONG = """import sys
from lane.api import hook, render
def wrong(name, value):
    def f(x, *more): return value(x) if callable(value) else value
    f.__qualname__ = name.replace('.', '_') + '_' + str(len(done)); done.append(f.__qualname__)
    hook(name, f)
done = []
for name, value in [('tool.call', 5), ('tool.call', {}), ('tool.call', lambda x: x.clear()), ('shell', False), ('request', 'x'), ('request', {}),
                    ('input', 5), ('answer', 5), ('tool.result', 5), ('prompt', 5), ('context', 5), ('context', [{'role': 'user'}]), ('compact', 5),
                    ('compact', ['x']), ('tool.call', lambda x: x.nope), ('tool.call', lambda x: sys.exit(3))]: wrong(name, value)
@hook('write')
async def later(path): pass
@render('tool')
def drawn(b): 1/0
"""


def test_hooks_that_return_nonsense_are_skipped_and_told(lane, tmp_path):
    """In a library of the project: else the agent could not go on and repair it."""
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/wrong.py").write_text(WRONG)
    call = {"python": "open('a.txt', 'w').close(); bash('echo hi')"}
    s = lane([call, call, "fine", "ok"])
    s.py("import wrong")
    s.turn("go")
    assert s.messages[-1]["content"] == "fine" and "fine" in [b.get("md") for b in s.blocks.values()]
    assert all("hi" in m["content"].split("\n") for m in s.messages if m["role"] == "tool")
    s.py("from lane.api import *; compact.compact(0); prompt.build(); None")
    s.turn("and then")
    assert s.messages[-1]["content"] == "ok" and isinstance(s.messages[0]["content"], str)
    names = [*json.loads(s.py("import json; print(json.dumps(wrong.done))")), "later"]
    said = str(s.requests[-1]) + str(s.py("me.history"))
    assert [n for n in names if f"[hook wrong.<locals>.{n} " not in said and f"[hook {n} " not in said] == []
    assert str(s.messages).count("[renderer drawn failed") == 1
    assert "there is no hook 'bash'; there are input" in s.py("hook('bash', print)")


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


def test_a_block_where_nothing_can_be_stopped_loses_nothing(lane):
    s = lane(["the reply", "ok"])
    s.py(
        ALL
        + "def no(x): raise Block('why')\nhook('answer', no), hook('compact', no)\ncompact.limits = lambda: {'on': True, 'at': 1, 'keep': 1}"
    )
    s.turn("go"), s.turn("go")
    assert [m["content"] for m in s.messages if m["role"] == "assistant"] == ["the reply", "ok"]
    assert "[not shown: why]" in str(s.blocks) and "was skipped: Block: why" in str(s.requests)


def test_commands_of_all_kinds(lane):
    s = lane()
    s.py(
        ALL
        + "@command('deploy')\nasync def deploy(args): return 'did ' + args\n@command('plain', 'no args')\ndef plain(): return 'plain'\n@command('bad')\ndef bad(args): return 1/0"
    )
    for line in ("/deploy it", "/plain it", "/bad"):
        s.wire.send("command", line=line)
    said = lambda: [str(b.get("text")) for b in s.blocks.values()]
    s.wait_for(lambda: {"did it", "plain"} <= {*said()} and "ZeroDivisionError" in str(said()))


# -- things that go on for ever ---------------------------------------------------------------------------------------------------


def test_a_handler_for_everything_does_not_hear_of_itself():
    loop, _ = bare()
    later = []
    loop.on("*", lambda e: loop.emit("seen", what=e.on))
    loop.on("step", lambda e: loop.emit("step", n=e.n + 1) if e.n < 5 else None)
    loop.emit("step", n=1)
    until(lambda: sum(e.on == "seen" for e in loop.log) >= 5)
    loop.timer(0.1, lambda: later.append(1))
    until(lambda: later)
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
        """for i in range(10):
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
        for _ in range(100):
            loop.timer(0, lambda: None)
        for _ in range(500):
            loop.timer(3600, lambda: None)
        until(lambda: not any(t["at"] < time.time() for t in list(loop.timers)), 20)
    finally:
        sys.setswitchinterval(was)
    assert len(loop.timers) == 500


def test_the_same_text_waits_only_once_but_each_message_counts(lane, tmp_path):
    s = lane(
        [
            {
                "python": "import time\nt = loop.timer(0.01, lambda: wake('check it'), repeat=True)\nwhile len(loop.log) < 99 and not me.folder.joinpath('go').exists(): time.sleep(0.05)\nloop.timers.drop(lambda x: True); 1"
            },
            "ok",
        ]
    )
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    for n in range(3):
        s.wire.send("message", id=f"m{n}", sender="sub", text="+1")
    waits = "from lane.live import attention; str(attention.inbox)"
    s.wait_for(lambda: (now := s.py(waits)).count("+1") >= 3 and "check it" in now)
    time.sleep(0.1)  # it comes ten times more
    (s.dir / "go").touch()
    s.wait_for(lambda: s.messages[-1]["content"] == "ok")
    assert [str(s.messages).count(x) for x in ("[wake()] check it", "+1")] == [1, 3]


SLOW = """usual = attention.policy
def slow(e):
    if e["on"] == "busy": time.sleep(0.6)
    out = usual(e)
    if e["on"] == "job.exit": time.sleep(0.2)
    return out
attention.policy = slow
"""


def test_the_end_of_a_replaced_job_is_not_told_as_the_end_of_the_new_one(lane):
    s = lane(["x", "y"])
    s.py(
        ALL
        + SLOW
        + 'a = bg(bash, "echo first; sleep 0.2", name="t")\nemit("busy"); a.done.wait(); time.sleep(0.1)\nb = bg(bash, "until [ -e go ]; do sleep .05; done; echo second", name="t")'
    )
    assert s.py("a.running, b.name, b.running") == "(False, 't', True)"
    told(s, "[shell t finished]\nfirst")
    assert str(s.messages).count("[shell t ") == 1
    (s.tmp / "go").touch()
    told(s, "[shell t finished]\nsecond")


# -- restart -----------------------------------------------------------------------------------------------------------------------


# -- hooks and commands, wherever they are ------------------------------------------------------------------------------------------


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


@pytest.mark.parametrize("where", ["project", "lib", "cell"])
def test_all_hooks_from_everywhere(lane, where, tmp_path):
    if where == "project":
        (tmp_path / ".lane/plugins").mkdir(parents=True)
        (tmp_path / ".lane/plugins/myhooks.py").write_text(HOOKS)
    s = lane(
        [
            {
                "python": "print(bash('echo hi'))\ntry: open('no.txt', 'w')\nexcept Exception as e: print(e)\nopen('yes.txt', 'w').close()"
            },
            "final",
        ]
    )
    if where == "lib":
        (s.dir / "lib/myhooks.py").write_text(HOOKS)
    s.py(HOOKS if where == "cell" else "import myhooks")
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
    first = "['prompt', 'tool.call', 'input'" if where == "project" else "['input'"
    assert said.startswith(
        first + ", 'context', 'request', 'tool.call', 'shell', 'context', 'request', 'answer', 'turn.end'"
    )


def test_a_hook_that_does_what_it_is_asked_about_is_not_asked_again(lane):
    """Nor in the threads and jobs that it starts."""
    s = lane()
    s.py(
        ALL
        + """from concurrent.futures import ThreadPoolExecutor
n, p = [], ThreadPoolExecutor(2)
@hook('shell')
def f(script):
    n.append(script)
    if len(n) < 20: bash('true'); list(p.map(bash, ['true', 'true'])); bg(lambda: bash('true')).wait()
@hook('write')
def w(path): open('writes.log', 'a').write('x')"""
    )
    assert s.py("bash('echo hi')") == "hi" and s.py("n") == "['echo hi']"
    s.py("p.submit(bash, 'echo later').result()")  # by a thread that the hook has started
    assert s.py("n") == "['echo hi', 'echo later']"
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


def test_a_broken_function_of_attention_can_be_repaired(lane):
    s = lane(["one", "two", "three"])
    s.py(ALL + "was = attention.fetch\ndef bad(*a, **k): 1/0\nattention.fetch = bad")
    s.wire.send("user", text="first")
    s.wait_for(lambda: any(b["kind"] == "notice" for b in s.blocks.values()))
    s.py("bg(bash, 'echo x')"), time.sleep(0.5)
    assert sum(b["kind"] == "notice" for b in s.blocks.values()) < 4  # it does not try for ever
    s.py("attention.fetch = was")
    s.wire.send("user", text="second")
    told(s, "second")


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


@linux
def test_a_stop_just_as_a_process_begins_ends_that_too(monkeypatch):
    """subprocess.run() does not know of it yet, and the thread that began it ends at once."""
    pids, late, begin, interrupt = [], threading.Event(), subprocess.Popen.__init__, loops.force.interrupt

    def slowly(self, *a, **k):
        begin(self, *a, **k)
        pids.append(self.pid), late.set()
        for _ in range(100):
            time.sleep(0.01)

    monkeypatch.setattr(subprocess.Popen, "__init__", slowly)
    monkeypatch.setattr(loops.force, "interrupt", lambda *a: (interrupt(*a), time.sleep(0.3)))
    with pytest.raises(TimeoutError):
        loops.aside(lambda: subprocess.run("exec sleep 60", shell=True), late)
    end = time.time() + 5
    while "\nState:\tZ" not in open(f"/proc/{pids[0]}/status").read():
        assert time.time() < end
        time.sleep(0.05)
