"""What an agent can know and change about itself: its interpreter, its log, its event loop, its modules."""


def test_ipython_helps(lane):
    s = lane()
    assert "def edit(" in s.py("edit??") and all(
        "Examples:" in s.py(f"{x}?") for x in ("edit", "me", "loop", "Agent")
    )
    assert "class Loop" in s.py("import inspect\nprint(inspect.getsource(type(loop))[:80])")
    assert "loop" in s.py("%timeit -n1 -r1 1+1") and s.py("6 * 7") == "42" and s.py("_") == "42"
    assert s.py("import asyncio\nawait asyncio.sleep(0, 'x')") == "'x'"


def test_timers_and_events(lane):
    s = lane(["I am awake"])
    for n in 1, 2:  # the cell runs again: the older timer goes
        s.py(f"seen = []\ndef check(): seen.append({n})\nt = loop.timer(0.05, check, repeat=True)")
    s.wait_for(lambda: s.py("len(seen) > 2, {*seen}, len(loop.timers)") == "(True, {2}, 1)")
    assert "check" in s.py("print(loop)")
    s.py("loop.timers.drop(lambda t: t['do'] is check)")
    assert s.py("len(loop.timers)") == "0"
    s.py("loop.on('build.ready', lambda e: wake(f'built {e.path}'))\nloop.emit('build.ready', path='dist')")
    s.wait_for(lambda: s.messages and s.messages[-1]["content"] == "I am awake")
    assert "built dist" in s.messages[-2]["content"]


def test_a_failed_handler_is_told_and_can_be_repaired(lane):
    s = lane(["I see"])
    s.py("got = []\ndef f(e): got.append(e.nothing)\nloop.on('x', f)\nloop.emit('x', a=1)")
    s.wait_for(lambda: s.py("len(loop.failed)") == "1", 5)
    s.py("def f(e): got.append(e.a)\nloop.on('x', f)")
    assert s.py("loop.retry(), got") == "('1 retried, 0 failed again', [1])"


def test_a_whole_file_in_one_go(lane, tmp_path):
    text = "".join(f"line {i:04} {'x' * 35}\n" for i in range(1000))
    (tmp_path / "long.py").write_text(text)
    s = lane([{"python": "print(open('long.py').read())"}, {"bash": "cat long.py long.py"}, "ok"])
    s.turn("read it")
    one, two = (m["content"] for m in s.messages if m["role"] == "tool")
    assert one == text.rstrip("\n") and "left out" in two and len(two) < 51_000


def test_what_an_agent_hears_of_files_when_it_starts(lane, tmp_path):
    """Notes of earlier ones, and files that cannot be read: these keep it from nothing."""
    notes, lib = tmp_path / ".lane/notes", tmp_path / ".lane/s/main/lib"
    notes.mkdir(parents=True), lib.mkdir(parents=True)
    (notes / "data.md").write_text("the third column is wrong")
    (tmp_path / "AGENTS.md").write_text("our rules")
    (tmp_path / "AGENTS.md").chmod(0)
    (lib / "old.py").write_bytes(b"x = '\xfc'\n")
    (lib / "half.py").write_text("def f(:\n")
    text = lane().messages[0]["content"]
    assert "data.md" in text and "# AGENTS.md\n\n(could not be read: Permission denied)" in text
    assert "old: (does not parse)" in text and "half: (does not parse)" in text
