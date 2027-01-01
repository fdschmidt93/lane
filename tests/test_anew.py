"""A conversation goes on in a new process: nothing is run again by itself, the agent is told, and me.code brings back what it asks for."""

import pytest

CELLS = [
    "import json, math\nROOT = 'src'",
    "def mark(x):\n    with open('ran.txt', 'a') as f: f.write(x + ' ')\n    return x",
    "mark('call')\nruns = {}\nfor k in 'ab': runs[k] = 1",
    "def load(name: str, best=mark('default')) -> dict:\n    '''Each log.\n\n    More.'''\n    return json.loads('{}') | {'root': ROOT, 'n': name}",
    "class Run:\n    '''One run.'''\n    first = mark('class')",
    "double = lambda x: 2 * x",
    "%%bash\necho -n 'bash ' >> ran.txt",
]
INBOX = "from lane.live import attention; print(*(m['text'] for m in attention.inbox))"


def again(lane, tmp_path, *cells, **kw):
    """A new process after these cells, and what the old one had run."""
    s = lane(tmp=tmp_path)
    for c in cells:
        s.py(c)
    ran = tmp_path / "ran.txt"
    before = ran.read_text() if ran.exists() else ""
    s.proc.kill(), s.proc.wait()
    ran.write_text("")
    return lane(["ok"] * 5, tmp=tmp_path, restarted="lane was ended and started again", **kw), before


def test_nothing_runs_again_and_the_agent_is_told(lane, tmp_path):
    s, before = again(lane, tmp_path, *CELLS)
    assert before == "call default class bash " and (tmp_path / "ran.txt").read_text() == ""
    assert [s.py(f"{x!r} in globals()") for x in ("load", "Run", "double", "runs", "json", "ROOT")] == [
        "False"
    ] * 6
    s.turn("go on")
    told = next(m["content"] for m in s.messages if m["role"] == "user")
    assert (
        "lane was ended and started again" in told
        and "Nothing above has been run in it" in told
        and told.endswith("go on")
    )
    assert '[c for c in me.cells if "Run" in c]' in told and 'sep="\\n\\n"' in told
    assert told.split("only the part you need.\n")[1].split("]")[0].split("\n") == [
        "Functions and classes in them:",
        "  mark(x)",
        "  load(name: str, best=mark('default')) -> dict  # Each log.",
        "  class Run  # One run.",
        "  double(x)",
    ]


def test_the_example_in_the_message_works(lane, tmp_path):
    s, _ = again(lane, tmp_path, "def best(x):\n    return max(x)", "top = best([1, 2])")
    code = "\n".join(x[2:] for x in s.py(INBOX).split("\n") if x.startswith("  ") and "best(x)" not in x)
    assert s.py(code) == "def best(x):\n    return max(x)\n\ntop = best([1, 2])"
    assert "NameError" in s.py("top")  # so far they were only looked at
    s.py("cells[0].run(); cells[1].run()")
    assert s.py("best([3, 4]), top") == "(4, 2)"


def test_all_that_mention_a_name_run_in_order(lane, tmp_path):
    s, _ = again(
        lane,
        tmp_path,
        "runs = {}",
        "other = 1",
        "def drop():\n    global runs\n    runs = {k: v for k, v in runs.items() if v}",
        "runs['a'] = 1; runs['b'] = 0",
        "drop()  # runs",
        "x = runs",
    )
    assert (
        s.py("for c in me.cells:\n    if 'runs' in c: c.run()\nruns, 'other' in globals()")
        == "({'a': 1}, False)"
    )
    n = s.py("len(me.cells)")
    s.py("[c.run() for c in me.cells if 'runs' in c]")
    assert s.py("len(me.cells)") == n == "6"  # each once, and none that uses me.cells


def test_it_runs_like_a_cell(lane, tmp_path):
    s, _ = again(lane, tmp_path, *CELLS)
    assert (
        s.py("def back():\n    [c.run() for c in me.cells if 'double =' in c]\n    return double(4)\nback()")
        == "8"
    )
    s.py("[c.run() for c in me.cells if 'def mark' in c or 'bash' in c]")
    assert (tmp_path / "ran.txt").read_text() == "bash "
    s, _ = again(
        lane,
        tmp_path,
        "def f(x):\n    return 1 / x",
        "import asyncio\nw = await asyncio.sleep(0, 5)",
        "1 + 1",
        "def g(): return nope\nprint('one')\nnope\nprint('two')",
    )
    out = s.py("me.cells[-4].run(); f(0)")
    assert "in f: return 1 / x" in out and out.count("ZeroDivisionError") == 1
    assert (
        s.py("me.cells[-3].run(); w") == "5"
        and s.py("me.cells[-2].run()") == "2"
        and s.py("me.cells[-1].run()") == "one"
    )
    s.py("c = next(c for c in me.cells if 'load(' in c)")
    assert (
        s.py("c.run()").count("NameError") == 1
        and s.py("try: c.run()\nexcept NameError: print('caught')") == "caught"
    )


def test_the_latest_version_is_listed_after_several_processes(lane, tmp_path):
    s, _ = again(lane, tmp_path, "def f(): return 1", "def g(): return 1", "def f(a): return 2")
    s.py("def g(b): return 3")
    s.proc.kill(), s.proc.wait()
    s = lane(tmp=tmp_path, restarted="test")
    assert s.py(INBOX).split("in them:\n")[1] == "  f(a)\n  g(b)]"


def test_what_moved_to_a_file_is_listed_there(lane, tmp_path):
    s, _ = again(
        lane,
        tmp_path,
        "def f(): return 1",
        "write(me.folder / 'lib/tools.py', 'def f() -> int:\\n    return 2\\n')",
        "from tools import f",
    )
    told = s.py(INBOX)
    assert "in them:" not in told and "tools.f() -> int" in told and s.py("from tools import f; f()") == "2"


def test_cells_that_begin_like_a_mark_of_lane(lane, tmp_path):
    s, _ = again(
        lane,
        tmp_path,
        "import functools\n@functools.cache\ndef columns(): return 1",
        "# dropped columns are in X\nX = 1",
        "# a new process is not needed\nY = 1",
    )
    assert s.py(
        "[c.split()[1] for c in me.cells if c[0] == '#']"
    ) == "['dropped', 'a']" and "@functools.cache" in s.py(
        "from lane.live import cells; cells.definitions(me.folder / 'cells.jsonl', every=True)"
    )


def test_a_fork_has_what_its_mother_has_now(lane, tmp_path):
    s, _ = again(lane, tmp_path, "def old(): return 1", "def kept(): return 1")
    s.py("[c.run() for c in me.cells if 'kept' in c]")
    s.handlers["spawn"] = lambda m: {"name": "kid", "status": "working"}
    s.py("agent('x', fork=True)")
    snap = next((s.dir / "fork").iterdir())
    kid = lane(["ok"], tmp=tmp_path, id="kid", fork=str(snap), parent="main", task="x")
    assert kid.py("kept(), 'old' in globals(), any('def old' in c for c in me.cells)") == "(1, False, True)"


@pytest.mark.parametrize("value", ["'see a.py and nothing.py'", "me.messages[0]['content']"])
def test_show_gives_text_as_it_is(lane, tmp_path, value):
    (tmp_path / "a.py").write_text("x = 1\n")
    s = lane()
    s.py(f"text = {value}; show(text)")
    assert [b["md"] for b in s.blocks.values() if b["kind"] == "say"] == [
        s.py("import json; print(json.dumps(text))")
        and __import__("json").loads(s.py("print(json.dumps(text))"))
    ]


def test_a_cell_is_shown_as_code(lane):
    s = lane()
    s.py("def f(x): return x")
    s.py("g = next(c for c in me.cells if 'def f' in c)")
    s.py("show(g)")
    assert [b["md"] for b in s.blocks.values() if b["kind"] == "say"] == [
        "```python\ndef f(x): return x\n```"
    ]
