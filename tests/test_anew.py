"""A conversation goes on in a new process: nothing is run again by itself, the agent is told, and me.code brings back what it asks for."""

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
    assert s.py("{'load', 'Run', 'double', 'runs', 'json', 'ROOT'} & {*globals()}") == "set()"
    s.turn("go on")
    told = next(m["content"] for m in s.messages if m["role"] == "user")
    assert "lane was ended and started again" in told and told.endswith("go on")
    assert told.split("Functions and classes in them:\n")[1].split("]")[0].split("\n") == [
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
        "# dropped columns are not in runs\nruns['a'] = 1; runs['b'] = 0",
        "drop()  # runs",
        "# a new process of runs\nx = runs",
    )
    assert (
        s.py("for c in me.cells:\n    if 'runs' in c: c.run()\nx, 'other' in globals()")
        == "({'a': 1}, False)"
    )
    n = s.py("len(me.cells)")
    s.py("[c.run() for c in me.cells if 'runs' in c]")
    assert s.py("len(me.cells)") == n == "6"  # each once, and none that uses me.cells


def test_it_runs_like_a_cell(lane, tmp_path):
    s, _ = again(
        lane,
        tmp_path,
        "def f(x):\n    return 1 / x",
        "import asyncio\nw = await asyncio.sleep(0, 5)",
        "def g(): return nope\nprint('one')\nnope\nprint('two')",
        "%%bash\necho -n 'bash ' >> ran.txt",
        "def turn(n):\n    open('m.py', 'w').write(f'def num(): return {n}\\n')\nturn(7)\nfrom m import num\nseen = num()",
        "import math",
        "y = math.pi",
    )
    assert s.py("def back():\n    me.cells[1].run()\n    return w\nback()") == "5"  # from within a function
    out = s.py("me.cells[0].run(); f(0)")
    assert "in f: return 1 / x" in out and out.count("ZeroDivisionError") == 1
    assert s.py("me.cells[2].run()") == "one"  # that the rest had failed is known: it is not in the list
    s.py("me.cells[3].run()")
    assert (tmp_path / "ran.txt").read_text() == "bash "
    s.py("import m; w = write('m.py', 'def num(): return 1\\n')")
    assert s.py("me.cells[4].run()\nseen, num()").endswith("(7, 7)")
    assert s.py("me.cells[6].run()").count("NameError") == 1  # it needs the one before it
    assert s.py("try: me.cells[6].run()\nexcept NameError: print('caught')") == "caught"


def test_the_latest_version_is_listed_after_several_processes(lane, tmp_path):
    """Or where it stands, if it has moved to a file."""
    s, _ = again(
        lane, tmp_path, "def f(): return 1", "def g(): return 1", "def h(): return 1", "def f(a): return 2"
    )
    s.py("def g(b): return 3")
    (
        s.py("write(me.folder / 'lib/tools.py', 'def h() -> int:\\n    return 2\\n')"),
        s.py("from tools import h"),
    )
    s.proc.kill(), s.proc.wait()
    s = lane(tmp=tmp_path, restarted="test")
    told = s.py(INBOX).split("in them:\n")[1]
    assert told.startswith("  f(a)\n  g(b)\nIn your files") and "tools.h() -> int" in told


def test_a_fork_has_what_its_mother_has_now(lane, tmp_path):
    """Not what an earlier process had, nor a hook that she has taken back. In another folder, as in a worktree, its shell begins there."""
    s, _ = again(lane, tmp_path, "def old(): return 1", "def kept(): return 1")
    s.py("[c.run() for c in me.cells if 'kept' in c]")
    s.py(
        "from lane.live import hooks\n@hooks.hook('shell')\ndef guard(script): raise hooks.Block('not today')"
    )
    assert "not today" in s.py("print(bash('echo push'))")
    s.py("hooks.hooks.drop(lambda h: h['do'] is guard)")
    s.run("bash", "cd /; export RUN=7")
    (tmp_path / "tree").mkdir()
    s.handlers["spawn"] = lambda m: {"name": "kid", "status": "working"}
    s.py("agent('x', fork=True)")
    snap = next((s.dir / "fork").iterdir())
    kid = lane(
        ["ok"], tmp=tmp_path, id="kid", fork=str(snap), parent="main", task="x", root=tmp_path / "tree"
    )
    assert kid.py("kept(), 'old' in globals(), any('def old' in c for c in me.cells)") == "(1, False, True)"
    assert kid.py("guard.__name__, bash('echo push')") == "('guard', 'push')"
    assert kid.run("bash", "basename $PWD; echo $RUN") == "tree\n7"


def test_a_cell_is_shown_as_code(lane):
    s = lane()
    s.py("def f(x): return x")
    s.py("show(me.cells[0])")
    assert [b["md"] for b in s.blocks.values() if b["kind"] == "say"] == [
        "```python\ndef f(x): return x\n```"
    ]
