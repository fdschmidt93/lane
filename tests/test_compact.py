"""Shortening with a status that the agent writes itself, and me.history, which keeps all."""

import itertools
import re
import threading
import time
from pathlib import Path

import pytest
from conftest import reply
from test_turn import last, rest, valid

ASKED = "about to be shortened"


def talk(lane, script=(), id="main"):
    """Three turns with much output; then only a few hundred tokens stay as they are."""
    s = lane([*long(), *script], id=id)
    for x in "abc":
        s.turn(x)
    s.py(
        "from lane.live import compact, turn\ncompact.limits = lambda: {'on': True, 'at': 10**9, 'keep': 300}"
    )
    return s


def long():
    return [x for i in range(3) for x in ({"python": f"got{i} = [{i}]; print('y' * 9000)"}, f"answer {i}")]


def command(s, line="/compact"):
    n = len(s.sent)
    s.wire.send("command", line=line)
    done = lambda: [
        m["block"]
        for m in s.sent[n:]
        if m["op"] == "block" and m["block"]["kind"] == "notice" and m["block"].get("state") != "running"
    ]
    s.wait_for(done)
    return done()[-1]


def test_it_is_asked_in_the_conversation_as_it_is(lane):
    s = talk(lane, ["Goal"])
    before = list(s.messages)
    command(s, "/compact the encoding")
    asked, earlier = s.requests[-1], s.requests[-2]
    assert (
        asked["messages"][:-1] == before and before[: len(earlier["messages"])] == earlier["messages"]
    )  # the cache holds
    assert (
        all(asked[k] == earlier[k] for k in earlier if k not in ("messages", "used"))
        and asked["used"] > earlier["used"]
    )
    assert ASKED in asked["messages"][-1]["content"] and asked["messages"][-1]["content"].endswith(
        "above all: the encoding"
    )
    assert valid(s.messages) and ASKED not in str(s.messages) and ASKED not in s.py("str(me.history)")


def test_the_newest_status_stands_after_the_digest(lane):
    """All of it, however long; and of the calls their code, also of one with a line break as it is, which JSON does not allow."""
    notes = "Goal: port it.\n" + "\n".join(f"- src/file{i}.py: why it matters" for i in range(1000))
    odd = {"id": "c1", "name": "ipython", "arguments": '{"code": "a = 6 * 7\nprint(a)"}'}
    odd = {"message": {"role": "assistant", "content": "", "tool_calls": [odd]}}
    s = talk(lane, [notes, odd, "ok", *long(), "Goal: port it all."])
    b = command(s)
    assert re.fullmatch(r"conversation shortened: [\d,]+ → [\d,]+ tokens", b["text"]) and b["md"] == notes
    digest = s.messages[1]["content"]
    assert len(notes) > 30000 and digest.endswith(f"wrote down for yourself:]\n{notes}")
    assert "USER: a\n" in digest and "got0: list[int] (1), got1: list[int] (1)" in digest
    for x in "defg":
        s.turn(x)
    assert "42" in str(s.messages)
    command(s)
    digest = s.messages[1]["content"]
    assert digest.count("wrote down") == 1 and digest.endswith("]\nGoal: port it all.")
    assert "src/file1" not in digest and all(f"USER: {x}\n" in digest for x in "abcdef")
    assert "ipython: a = 6 * 7 ⏎ print(a)" in digest


def test_when_it_gets_long_you_are_asked_by_yourself(lane):
    odd = "mask = 1 << 20000\nclass Odd:\n    def __repr__(self): raise RuntimeError('closed')\ndef f(x=Odd()): pass\ndef load(p, _cache={}): pass\nload.__defaults__[0].update((i, 'row ' * 1000) for i in range(100))"
    steps = iter([{"python": odd}, *({"python": f"print('ab ' * 9000); {i}"} for i in range(6))])
    s = lane(
        [lambda body: "Goal" if ASKED in body["messages"][-1]["content"] else next(steps, "ok")] * 20,
        config={"limits": {"context": 40_000}},
    )
    s.turn("go")
    assert all(
        x in s.messages[1]["content"]
        for x in ("mask: int (20001 bits)", "f(…)", "load(p, _cache={0: 'row row ")
    )
    assert (
        any(ASKED in r["messages"][-1]["content"] for r in s.requests)
        and "USER: go" in s.messages[1]["content"]
        and valid(s.messages)
    )


def test_if_the_notes_fail_nothing_is_changed_and_you_can_ask_again(lane):
    s = talk(lane, [{"python": "1/0"}, "", {"say": "the goal is to migr", "finish": "length"}])
    before = list(s.messages)
    for _ in range(2):
        assert command(s)["text"] == "not shortened: the model wrote no notes" and s.messages == before
    s.handlers["model"] = lambda m: {"error": "(HTTP 401) bad key", "kind": "auth"}
    assert command(s)["text"] == "not shortened: (HTTP 401) bad key" and s.messages == before
    s.handlers.clear()
    assert command(s)["text"].endswith(" tokens, but its notes were cut off")
    assert s.messages[1]["content"].endswith("the goal is to migr\n[cut off at the output limit]")
    assert command(s)["text"] == "nothing to shorten: the newest part stays as it is"


def test_one_at_a_time(lane):
    """What you say meanwhile is not lost: it is asked again with that."""
    go = threading.Event()
    s = talk(lane, [lambda body: go.wait(9) and "Goal", "Goal with birds"])
    n = len(s.sent)
    s.wire.send("command", line="/compact")
    s.wait_for(lambda: ASKED in str(s.requests[-1]["messages"][-1]))
    assert command(s)["text"] == "the conversation is being shortened already"
    assert "keep the birds" in command(s, "/compact keep the birds")["text"]
    go.set()
    s.wait_for(lambda: any("→" in b.get("text", "") for b in s.blocks.values()))
    assert len({m["block"]["id"] for m in s.sent[n:] if m["op"] == "block"}) == 3  # a line for each
    assert "above all: keep the birds" in s.requests[-1]["messages"][-1]["content"] and s.messages[1][
        "content"
    ].endswith("Goal with birds")


def test_a_message_can_come_before_the_shortening(lane):
    """Enter once more while a turn shortens the conversation: the agent reads it at once, and the shortening comes after that."""
    big = {**reply({"python": "1"}), "usage": {"input": 190_000, "output": 10}}
    s = lane(
        [*long(), big, "I stop."],
        config={"limits": {"context": 200_000}, "compaction": {"keepRecentTokens": 300}},
    )

    def model(m):
        s.requests.append(m["body"])
        if ASKED not in m["body"]["messages"][-1]["content"]:
            return reply(s.script.pop(0))
        s.wait_for(lambda: any(x["op"] == "cancel" for x in s.sent))
        return {**reply(""), "finish": "stopped"}

    s.handlers["model"] = model
    for x in "abc":
        s.turn(x)
    s.wire.send("user", text="go")
    s.wait_for(lambda: ASKED in str(s.requests[-1]["messages"][-1]))
    s.wire.send("user", text="URGENT stop that")
    s.wait_for(lambda: "URGENT stop that" in [b.get("text") for b in s.blocks.values()])
    s.wire.send("now")
    rest(s)
    assert s.requests[-1]["messages"][-1]["content"] == "URGENT stop that" and last(s)["report"] == "I stop."
    assert "not shortened: your message comes first" in [b.get("text") for b in s.blocks.values()]


def test_without_new_notes_the_older_ones_say_so(lane):
    s = talk(lane, ["Goal: port it.", *long(), *long(), "Goal: port it all."])
    command(s)
    for x in "def":
        s.turn(x)
    s.handlers["model"] = lambda m: {
        "error": "too long",
        "kind": "context",
    }  # so it cannot be asked for them either
    b = command(s)
    assert b["text"].endswith(" tokens, without new notes")
    digest = s.messages[1]["content"]
    assert (
        digest.endswith("the time before; what is above goes on from there:]\nGoal: port it.")
        and digest.count("wrote down") == 1
        and valid(s.messages)
    )
    s.handlers.clear()
    for x in "ghi":
        s.turn(x)
    assert (
        "without" not in command(s)["text"]
        and s.messages[1]["content"].count("wrote down") == 1
        and "the time before" not in s.messages[1]["content"]
    )


def test_a_large_value_is_not_copied_for_a_copy(lane):
    """It is left out, and takes no memory before that."""
    s = lane()
    out = s.py(
        "import tracemalloc; from lane.live import agents\nbig, small = bytearray(80_000_000), bytearray(80)\ntracemalloc.start()\nleft = agents.save_values('v')\n"
        "print('big' in left, 'small' in left, tracemalloc.get_traced_memory()[1] < 20_000_000)"
    )
    assert out == "True False True"


def test_what_you_remember_is_yours_to_change(lane, tmp_path):
    """By asking yourself for more, and by putting something in without asking; once each time, not again and again."""
    (tmp_path / "PLAN.md").write_text("step 1")
    s = talk(lane, ["Goal: port it.", *long()])
    s.py(
        "from lane.api import hook\n@hook('compact.ask')\ndef more(text): return text + '\\nAlso: every number you measured.'\n"
        "@hook('compact.notes')\ndef plan(text): return f\"{text}\\nPLAN.md: {open('PLAN.md').read()}\""
    )
    b = command(s)
    assert s.requests[-1]["messages"][-1]["content"].endswith("Also: every number you measured.") and b[
        "md"
    ].endswith("Goal: port it.\nPLAN.md: step 1")
    assert s.messages[1]["content"].endswith(b["md"])
    for x in "def":
        s.turn(x)
    (tmp_path / "PLAN.md").write_text("step 2")
    s.py("compact.compact()")  # without asking for a status: what is put in stays all the same
    digest = s.messages[1]["content"]
    assert digest.count("PLAN.md") == 1 and digest.endswith("PLAN.md: step 2") and valid(s.messages)
    assert (
        "the time before; what is above goes on from there:]\nGoal: port it.\n" in digest
    )  # what it has noted, too


def test_a_hook_cannot_make_it_longer(lane):
    """Only what has room is put in, and the line says that something is missing."""
    s = talk(lane, ["Goal: port it."])
    s.py(
        "from lane.api import hook\n@hook('compact.notes')\ndef plan(text): return text + '\\n' + 'plan ' * 10**6"
    )
    s.py(
        "from lane.api import loop\ndone = []\nloop.on('compact.done', lambda e: done.append((e.before, e.after))); None"
    )
    b = command(s)
    assert "what a hook added was cut" in b["text"]
    window = int(s.py("compact.window()"))
    assert (
        s.messages[1]["content"].count("plan ") * 5 <= window and "Goal: port it." in s.messages[1]["content"]
    )
    s.wait_for(lambda: s.py("len(done)") == "1")
    before, after = re.search(r"([\d,]+) → ([\d,]+) tokens", b["text"]).groups()
    assert s.py("done[0]") == f"({before.replace(',', '')}, {after.replace(',', '')})"


def test_a_plan_that_stays_in_front(lane, tmp_path):
    """examples/plugins/plan.py, within one long turn: it is asked once, shortens by itself and goes on. Then lane shortens, and there is no file."""
    text = (Path(__file__).parent.parent / "examples/plugins/plan.py").read_text()
    work = [{"python": f"print('ab ' * 3000); {i}"} for i in range(5)]
    do = {
        "python": "write('PLAN.md', 'NEXT: step 7'); from lane.api import compact; print(compact.compact())"
    }
    steps, asked = itertools.chain([*work[:4], do, *work[4:], "all done"], itertools.repeat("ok")), []

    def model(body):
        asked.append("Bring PLAN.md up to date" in str(body["messages"][-1]["content"]))
        return next(steps)

    s = lane([model] * 20, config={"limits": {"context": 60_000}, "compaction": {"keepRecentTokens": 300}})
    (s.dir / "plugins").mkdir(exist_ok=True)
    (s.dir / "plugins/plan.py").write_text(text.replace("850_000", "6000"))
    s.turn("go")
    rest(s)
    assert last(s)["report"] == "all done" and asked.count(True) == 1 and valid(s.messages)
    assert s.messages[1]["content"].endswith("begin something new:]\nNEXT: step 7")
    (tmp_path / "PLAN.md").unlink()
    s.turn("more")
    command(s)
    assert "The plan is not there" in s.messages[1]["content"]


def test_what_you_have_made_is_named_so_that_you_use_it_again(lane, tmp_path):
    """And what runs; once, however often it is shortened."""
    s = talk(lane, ["Goal", *long(), "Goal 2"])
    (s.dir / "lib").mkdir(exist_ok=True)
    (s.dir / "lib/orders.py").write_text(
        '"""Reading orders."""\ndef per_region(rows: list[dict], cents=True) -> dict[str, int]:\n    "Sums by region."\nclass Ledger:\n    "A year."\n'
    )
    s.py("""from lane.api import on, hook
def check(path, strict=False):
    "Does it hold?"
@on("job.exit")
def told(e): pass
@hook("answer")
def plain(text): return text
t = loop.timer(60, check, repeat=True)
me.copy_of("attention"); bg(bash, 'sleep 30', name='ticker'); None""")
    command(s)
    for x in "def":
        s.turn(x)
    command(s)
    system, digest = s.messages[0]["content"], s.messages[1]["content"]
    for made in (
        "orders: Reading orders.",
        "orders.per_region(rows: list[dict], cents=True) -> dict[str, int]  # Sums by region.",
        "class orders.Ledger  # A year.",
    ):
        assert system.count(made) == 1, made
    for made in (
        "check(path, strict=False)  # Does it hold?",
        "got0: list[int] (1)",
        "rule told (on job.exit)",
        "hook plain (on answer)",
        ".lane/s/main/live/attention.py",
        "running now: ticker (job)",
    ):
        assert digest.count(made) == 1, (made, digest)


def test_you_see_what_you_have_defined(lane):
    s = lane()
    me = dict(name="main", context=5, window=10, usage={"cost": 0}, model="m", thinking="low", status="idle")
    s.handlers["agent.list"] = lambda m: {"agents": [me]}
    s.py(
        "def load(path: str) -> list[dict]:\n    'Reads orders.'\nrows = [{'a': 1}] * 29\nby = {'n': 1.5}\nn = 3\nempty = []\ntext = 'abc'\nboth = (1, 'a')\nclass Odd:\n    def __len__(self): raise SystemExit\nodd = Odd()"
    )
    s.py(
        "from __future__ import annotations\nfrom json import loads as parse, JSONDecoder\nfrom math import floor"
    )  # imports are not yours
    out = s.py("print(me)")
    assert "load(path: str) -> list[dict]  # Reads orders.\nclass Odd\n" in out
    assert (
        "variables: rows: list[dict] (29), by: dict[str, float] (1), n: int = 3, empty: list (0), text: str (3), both: tuple[int] (2), odd: Odd"
        in out
    )
    assert not any(x in out for x in ("annotations", "parse", "JSONDecoder", "floor"))


def test_a_text_in_chinese_is_cut_until_it_fits(lane):
    s = lane(["a", "b"], config={"limits": {"context": 128_000}})
    s.turn("hi"), s.turn("数据集训练" * 80_000)
    command(s)
    assert int(s.py("from lane.live import compact, turn; compact.tokens(turn.messages)")) < 128_000


def test_what_ends_while_it_is_shortened_wakes_it_afterwards(lane):
    def shorten(body):
        (s.tmp / "go").touch()
        s.wait_for(lambda: s.py("me.jobs['build'].running") == "False")
        time.sleep(0.2)  # the agent has heard of it
        return "Goal"

    build = "bg(bash, 'until [ -e go ]; do sleep 0.05; done', name='build')"
    s = talk(
        lane,
        [
            {"python": f"import time\n{build}\nopen('began', 'w').close()\nwhile True: time.sleep(0.05)"},
            shorten,
            "it is built",
        ],
    )
    n = len(s.requests)
    s.wire.send("user", text="go")
    s.wait_for((s.tmp / "began").exists)
    s.wire.send("stop")
    rest(s, "stopped")
    assert "→" in command(s)["text"]
    s.wait_for(lambda: s.messages[-1]["content"] == "it is built")
    assert len(s.requests) == n + 3


def test_shortened_while_the_model_writes(lane):
    """The answer counts the tokens of the long conversation, which must not be taken for the size of the short one."""
    go = threading.Event()
    slow = lambda body: go.wait(9) and {**reply({"python": "1"}), "usage": {"input": 90_000, "output": 10}}
    s = talk(lane, [slow, "two"])
    n = len(s.requests)
    s.wire.send("user", text="d")
    s.wait_for(lambda: len(s.requests) > n)
    s.py("compact.compact(300)")
    go.set()
    rest(s)
    assert s.requests[-1]["used"] < 50_000


def counted(lane, letters, script, window=64_000):
    """A lane whose provider has another idea of how long the conversation is: so many letters are a token."""

    def answer(step):
        return lambda body: (
            reply("notes" if ASKED in body["messages"][-1]["content"] else step)
            | {
                "usage": {
                    "input": sum(len(m.get("content") or "") for m in body["messages"]) // letters,
                    "output": 10,
                }
            }
        )

    return lane([answer(x) for x in script], config={"limits": {"context": window}})


def shortened(s):
    return [
        m["block"]["text"]
        for m in s.sent
        if m["op"] == "block" and "conversation shortened" in str(m["block"].get("text"))
    ]


@pytest.mark.parametrize("much", ["digits", "thoughts"])
def test_it_is_not_shortened_again_and_again(lane, much):
    """Where the provider counts twice as many tokens as lane guesses, and where the last steps are mostly thoughts."""
    if much == "digits":
        s = counted(lane, 2, [{"python": f"print({i}, '7 ' * 1500)"} for i in range(50)] + ["end"])
    else:
        think = "I weigh this and that. " * 1500
        s = lane(
            [{"python": f"print({i})", "think": think} for i in range(12)] + ["end"],
            config={"limits": {"context": 32_000}},
        )
        s.handlers["model"] = lambda m: reply(
            "Goal" if ASKED in m["body"]["messages"][-1]["content"] else s.script.pop(0)
        )
    s.turn("go")
    assert last(s)["report"] == "end" and 1 <= len(shortened(s)) <= 6


def test_the_results_of_a_reply_with_many_calls_stay(lane):
    from test_turn import call, said

    s = lane(
        [
            said("", "tool_calls", [call(f"c{i}", f"print('result {i} ' * 2000)") for i in range(10)]),
            "Read all ten.",
            "notes",
        ]
    )
    s.turn("read")
    command(s)
    assert [m["content"][:8] for m in s.messages if m["role"] == "tool"] == [
        f"result {i}" for i in range(10)
    ] and valid(s.messages)


def test_what_the_provider_has_counted_is_known_after_a_restart_and_going_back(lane):
    """Encrypted thinking may look much longer than it counts."""
    step = {**reply("ok"), "usage": {"input": 5000, "output": 10}}
    step["message"] = {**step["message"], "native": {"api": "openai-responses", "items": ["e" * 400_000]}}
    for id, script in (("one", [step, step, "notes"]), ("two", [])):
        s = lane(script, id="same")
        if script:
            s.turn("a"), s.turn("b")
            assert "5010" in s.py("from lane.live import compact, turn; print(compact.used())")
            s.py("turn.reset(turn.messages[:-2])")
        assert "5010" in s.py("from lane.live import compact, turn; print(compact.used())")
        if script:
            s.close()
    s.py("turn.reset([{'role': 'user', 'content': 'digest'}, turn.messages[-1]])")  # another conversation now
    assert "5010" not in s.py("print(compact.used())")


LONG = (
    "text = '''"
    + "\n".join(f"line {i} of a long file with some words in it" for i in range(2500))
    + "'''\nopen('big.txt', 'w').write(text)"
)


def test_one_long_call_does_not_fill_the_window_for_ever(lane):
    """A file that the agent has written stands in its call."""
    from test_turn import windowed

    s = lane(
        [{"python": LONG}, *({"python": f"print({i}, 'fill ' * 700)"} for i in range(8)), "end"],
        config={"limits": {"context": 32_000}},
    )
    windowed(s, 32_000)
    s.turn("go")
    assert (
        last(s)["report"] == "end"
        and shortened(s)
        and valid(s.messages)
        and len((s.tmp / "big.txt").read_text()) > 100_000
    )
    s.script[:] = [{"python": LONG}, "end"]
    s.turn("again")  # now it is among the last ones, which stay
    assert "characters left out" in str(s.messages[-3]["tool_calls"]) and valid(s.messages)


def test_a_provider_that_counts_too_little_and_then_refuses(lane):
    few = {"usage": {"input": 400, "output": 20}}
    refused = {"error": "x: too long: 400", "kind": "context"}
    s = lane(
        [{**reply({"python": f"print({i}, 'part ' * 9000)"}), **few} for i in range(8)]
        + ["never", "one", *({"python": f"print({i}, 'more ' * 4000)"} for i in range(3)), "two"],
        config={"limits": {"context": 200_000}},
    )
    asked = s.scripted
    s.scripted = lambda m: (
        s.script.pop(0) and refused if m["op"] == "model" and s.script[0] == "never" else asked(m)
    )
    s.turn("go")
    assert last(s)["report"] == "one" and len(shortened(s)) == 1
    s.turn("more")
    assert last(s)["report"] == "two" and len(shortened(s)) == 1


def test_a_copy_answers_from_the_conversation_as_it_is(lane):
    """The provider has it in its cache. It is shortened when no more fits, or with the next step."""
    big = {**reply("big"), "usage": {"input": 90_000, "output": 10}}
    s = lane([{"python": "print('y' * 9000)"}, "one", big], config={"limits": {"context": 100_000}})
    s.turn("a"), s.turn("b")
    snap = s.py("from lane.live import agents; print(agents._inherit(True)['fork'])").strip()
    kid = lane(
        ["quick"],
        id="kid",
        fork=snap,
        config={"limits": {"context": 100_000}, "compaction": {"keepRecentTokens": 1}},
    )
    kid.turn("which file was it?")
    assert last(kid)["report"] == "quick" and len(kid.requests) == 1 and not shortened(kid)


def test_notes_that_fail_are_asked_for_once_in_a_turn(lane):
    big = {"usage": {"input": 90_000, "output": 10}}
    s = lane(
        [{**reply({"python": f"print({i}, 'z' * 2000)"}), **big} for i in range(4)] + ["end", "end"],
        config={"limits": {"context": 100_000}, "compaction": {"keepRecentTokens": 1}},
    )
    asked = s.scripted
    s.scripted = lambda m: (
        {"error": "no", "kind": "bad"}
        if m["op"] == "model" and ASKED in str(m["body"]["messages"][-1])
        else asked(m)
    )
    failed = lambda: sum(b.get("text") == "not shortened: no" for b in s.blocks.values())
    s.turn("go")
    assert last(s)["report"] == "end" and failed() == 1
    s.turn("on")
    assert failed() == 2
