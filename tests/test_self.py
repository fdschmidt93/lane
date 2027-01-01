"""What an agent can know and change about itself: its interpreter, its log, its event loop, its modules."""

import time


def test_the_prompt_has_all_functions(lane):
    s = lane(["hello"])
    s.turn("hi")
    prompt = s.messages[0]["content"]
    assert (
        all(f"def {x}(" in prompt for x in ("bash", "bg", "edit", "write", "agent", "show", "wake"))
        and "me: Agent = Me()" in prompt
        and "loop = state.loop" in prompt
    )
    assert "{" + "kit}" not in prompt and "{{" not in prompt


def test_ipython_helps(lane):
    s = lane()
    assert "place.save()" in s.py("edit??") and all(
        "Examples:" in s.py(f"{x}?") for x in ("edit", "me", "loop", "Agent")
    )
    assert "class Loop" in s.py("import inspect\nprint(inspect.getsource(type(loop))[:80])")
    assert "loop" in s.py("%timeit -n1 -r1 1+1") and s.py("6 * 7") == "42" and s.py("_") == "42"
    assert s.py("import asyncio\nawait asyncio.sleep(0, 'x')") == "'x'"


def test_it_reads_its_own_log(lane):
    s = lane(
        [
            {"python": "[m['content'] for m in me.messages if m['role'] == 'user']"},
            {"python": "len([m for m in me.history if 'the blue one' in str(m)])"},
            "ok",
        ]
    )
    s.turn("Take the blue one.")
    out = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "Take the blue one." in out[0] and int(out[1]) >= 1
    assert "turn.end" in s.py("[e.on for e in loop.log]")


def test_timers_and_events(lane):
    s = lane(["I am awake", "again"])
    s.py("seen = []\ndef check(): seen.append(1)\nt = loop.timer(0.05, check, repeat=True)")
    s.wait_for(lambda: int(s.py("len(seen)")) > 2, 5)
    assert "check" in s.py("print(loop)")
    s.py("loop.timers.drop(lambda t: t['do'] is check); n = len(seen)")
    time.sleep(0.3)
    assert s.py("len(seen) - n") in "01"
    s.py("loop.on('build.ready', lambda e: wake(f'built {e.path}'))\nloop.emit('build.ready', path='dist')")
    s.wait_for(lambda: s.messages and s.messages[-1]["content"] == "I am awake", 6)
    assert "built dist" in s.messages[-2]["content"]


def test_a_failed_handler_is_told_and_can_be_repaired(lane):
    s = lane(["I see"])
    s.py("got = []\ndef f(e): got.append(e.nothing)\nloop.on('x', f)\nloop.emit('x', a=1)")
    s.wait_for(lambda: s.py("len(loop.failed)") == "1", 5)
    s.py("def f(e): got.append(e.a)")
    s.py("loop.on('x', f)")
    assert s.py("loop.retry(), got") == "('1 retried, 0 failed again', [1])"


def test_it_changes_what_wakes_it(lane):
    s = lane(["awake"])
    out = s.py(
        """edit(me.copy_of("attention"), 'if kind == "message":', 'if kind in ("message", "tick"):')"""
    )
    assert "tick" in out
    s.py("loop.emit('tick', n=1)")
    s.wait_for(lambda: s.messages and s.messages[-1]["content"] == "awake", 6)
    assert "tick" in s.messages[-2]["content"]
    assert "lane has no module 'nope'" in s.py("me.copy_of('nope')")
    s.py("me.copy_of('attention').unlink()")
    assert "tick" not in s.py("import inspect, lane.live.attention as a\ninspect.getsource(a.policy)")


def test_a_whole_file_in_one_go(lane, tmp_path):
    text = "".join(f"line {i:04} {'x' * 35}\n" for i in range(1000))
    (tmp_path / "long.py").write_text(text)
    s = lane([{"python": "print(open('long.py').read())"}, {"bash": "cat long.py long.py"}, "ok"])
    s.turn("read it")
    one, two = (m["content"] for m in s.messages if m["role"] == "tool")
    assert one == text.rstrip("\n") and "left out" in two and len(two) < 51_000


def test_guesses_that_simply_work(lane):
    s = lane()
    assert s.py("bash('echo hi').out") == "'hi'"
    assert "stopped after" in s.py("j = bg(bash, 'sleep 30', timeout=0.3); j.done.wait(5); j.how")


def test_later_agents_hear_of_notes(lane, tmp_path):
    (tmp_path / ".lane/notes").mkdir(parents=True)
    (tmp_path / ".lane/notes/data.md").write_text("the third column is wrong")
    assert "data.md" in lane().messages[0]["content"]


def test_plugins_in_the_prompt(lane, tmp_path):
    (tmp_path / ".lane/plugins").mkdir(parents=True)
    (tmp_path / ".lane/plugins/things.py").write_text(
        "__all__ = ['Box', 'go']\nclass Box:\n    'Holds a thing.'\ndef go(x): 'Go there.'\ndef hidden(): pass\n"
    )
    text = lane().messages[0]["content"]
    for x in ("things.Box  # Holds a thing.", "things.go(x)  # Go there."):
        assert x in text, x
    assert "hidden" not in text


def test_unreadable_files_do_not_keep_an_agent_from_starting(lane, tmp_path):
    (tmp_path / "AGENTS.md").write_text("our rules")
    (tmp_path / "AGENTS.md").chmod(0)
    assert "# AGENTS.md\n\n(could not be read: Permission denied)" in lane().messages[0]["content"]


def test_a_library_that_cannot_be_read_is_named(lane, tmp_path):
    d = tmp_path / ".lane/s/main/lib"
    d.mkdir(parents=True)
    (d / "old.py").write_bytes(b"x = '\xfc'\n")
    (d / "half.py").write_text("def f(:\n")
    text = lane().messages[0]["content"]
    assert "old: (does not parse)" in text and "half: (does not parse)" in text
