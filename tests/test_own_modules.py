"""Whom a change to lane's own modules reaches: the session that made it, and the agents that it starts from then on."""

import re
import shutil
import time

import pytest
from conftest import SRC
from test_review_supervisor import log, texts
from test_supervisor import Ui, start, until  # noqa: F401

CHANGE = "with open(me.copy_of('attention'), 'a') as f: n = f.write('\\nMINE = 1\\n')"
LOOK = "import sys; 'MARK', getattr(sys.modules['lane.live.attention'], 'MINE', None)"


async def test_who_gets_a_change(start):  # noqa: F811
    look = {"python": LOOK}
    sup = await start(
        {
            "main": [
                {"python": "a = agent('wait', name='before')"},
                "s1",
                {"python": CHANGE},
                look,
                {"python": "b = agent('look', name='after')"},
                *["s2"] * 6,
            ],
            "before": ["r1", look, "r2"],
            "after": [look, "r1"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    seen = lambda n: re.findall(r"\('MARK', (\w+)\)", log(sup.sessions[n]))
    ui.send("user", text="go")
    await until(lambda: "s1" in texts(s) and "r1" in texts(sup.sessions["before"]))
    ui.send("user", text="change")
    await until(lambda: "after" in sup.sessions and "r1" in texts(sup.sessions["after"]))
    ui.send("user", text="look", session="before")
    await until(lambda: "r2" in texts(sup.sessions["before"]))
    assert (seen("main"), seen("before"), seen("after")) == (["1"], ["None"], ["1"])


@pytest.mark.parametrize("name", ["cells", "turn"])
def test_a_broken_copy_does_not_keep_the_session_from_starting(lane, tmp_path, name):
    """The copies come along to subagents and are there after a restart."""
    d = tmp_path / ".lane/s/main/live"
    d.mkdir(parents=True)
    (d / f"{name}.py").write_text("def broken(:\n")
    (d / "hooks.py").write_text((SRC / "live/hooks.py").read_text() + "\nMINE = 1\n")
    s = lane(["one"])
    s.turn("hi")
    assert f"lane.live.{name}" in str(s.requests[0]["messages"])
    assert s.py("import lane.live as x; x.hooks.MINE, bash('echo hi')") == "(1, 'hi')"


def test_a_library_hides_no_package_and_no_module_of_the_project(lane, tmp_path):
    """The agent is not offered those that it cannot import by their name."""
    for f in ("difflib", "utils", "fine", "eval-utils", "my.utils"):
        (tmp_path / f".lane/lib/{f}.py").parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f".lane/lib/{f}.py").write_text("FILE = 'mine'\ndef one(): pass\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/utils.py").write_text("FILE = 'theirs'\n")
    s = lane()
    assert (
        s.py("import difflib, utils, fine\nhasattr(difflib, 'FILE'), utils.FILE, fine.FILE")
        == "(False, 'theirs', 'mine')"
    )
    out = s.py("from lane.live import libs; print(libs.index())")
    assert out.count("cannot be imported") == 4 and out.count(".one()") == 1 and "fine.one()" in out


def test_which_library_counts(lane, tmp_path):
    """One of the session before one of the project, and that before one of the user, which is there in all projects."""

    def put(folder, who, *files):
        for f in files:
            (tmp_path / folder / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / folder / f).write_text(
                "from .sub import one\n"
                if "__init__" in f
                else f"'''What it does.'''\ndef one(x: int = 0) -> str: return {who!r}\n"
            )

    put("user/lib", "user", "everywhere.py", "logs.py")
    put("p/.lane/lib", "project", "logs.py", "more/sub.py", "more/__init__.py")
    s = lane(tmp=tmp_path / "p", config={"userDir": str(tmp_path / "user")})
    s.py(
        "import everywhere, logs, more.sub\nlook = lambda: [x.one() for x in (everywhere, logs, more, more.sub)]"
    )
    assert s.py("look()") == "['user', 'project', 'project', 'project']"
    assert "everywhere: What it does.\n  everywhere.one(x: int=0) -> str" in s.py(
        "from lane.live import libs; print(libs.index())"
    )
    put("user/lib", "user 2", "everywhere.py")  # while they are in use
    put("p/.lane/s/main/lib", "session", "logs.py", "more/sub.py", "more/__init__.py")
    s.py("0")
    assert s.py("look()") == "['user 2', 'session', 'session', 'session']"


def test_a_copy_counts_also_when_lane_is_installed(lane, tmp_path, monkeypatch):
    there = tmp_path / "x/site-packages/lane"
    shutil.copytree(SRC, there, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", there)
    s = lane(tmp=tmp_path)
    assert "site-packages" in s.py("import lane; lane.__file__")
    s.py(CHANGE), s.py("from lane.live import attention as a")
    assert s.py("a.MINE") == "1"
    with (there / "live/attention.py").open("a") as f:  # an update is installed
        f.write("\nNEWER = 1\n")
    s.py("me.copy_of('attention').unlink()"), (there / "live/turn.py").write_text("")
    assert s.py("import lane.live.turn as t; 6 * 7") == "42" and s.py("callable(t.sync)") == "True"


def test_a_library_that_takes_long_holds_up_nobody(lane, tmp_path):
    """Until it has loaded, its last version hears the events."""
    f = tmp_path / ".lane/lib/slow.py"
    f.parent.mkdir(parents=True)
    f.write_text(
        "import os, time\nfrom kit import loop\nold, new = [], []\ndef seen(e): old.append(e.n)\nloop.on('tick', seen)\nX = 1\n"
    )
    more = "loop.on('up', lambda e: new.append(e.n)); loop.emit('up', n=1)\nwhile not os.path.exists('go'): time.sleep(0.02)\nX = 2"
    hear = "import time; got = []; loop.on('tick', lambda e: got.append(e.n)); loop.emit('tick', n=1)\nwhile not (got and slow.old): time.sleep(0.02)\ngot, slow.old, slow.X"
    s = lane(
        [
            {"python": f"import slow; edit('.lane/lib/slow.py', 'X = 1', {more!r})", "wait": 0.3},
            {"python": hear},
            "goes on",
        ]
    )
    s.turn("go")
    assert [m["content"] for m in s.messages[-2:]] == ["([1], [1], 1)", "goes on"]
    (tmp_path / "go").touch()
    s.wait_for(lambda: s.py("slow.X") == "2")
    s.py("loop.emit('tick', n=2); loop.emit('up', n=2)")
    s.wait_for(lambda: s.py("got, slow.old, slow.new") == "([1, 2], [1, 2], [1, 2])")


def test_an_import_and_an_edit_that_need_each_other(lane, tmp_path):
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/a.py").write_text("X = 1\n")
    (tmp_path / ".lane/lib/watcher.py").write_text(
        "import os, time\nfrom kit import loop, write, me\nopen('began', 'w').close()\nwhile not os.path.exists('go'): time.sleep(0.02)\ndef seen(e): pass\nloop.on('tick', seen)\nwrite(me.folder / 'lib/b.py', 'Y = 1\\n')\n"
    )
    s = lane()
    s.py("import a\ndef first():\n    import watcher\nj = bg(first)")
    s.wait_for((tmp_path / "began").exists)
    # the edit waits for the import, which then waits for it
    out = s.py("""bg(bash, 'sleep 0.4; touch go')
k = bg(lambda: edit('.lane/lib/a.py', 'X = 1', 'import watcher\\nX = 2')); j.wait(); k.wait(); print(j.running, a.X)""")
    assert out.endswith("False 2")


def test_a_value_follows_its_file_wherever_it_was_imported(lane, tmp_path):
    (tmp_path / "conf.py").write_text("LIMIT, NAMES = 5, ['a']\n")
    (tmp_path / "work.py").write_text("from conf import LIMIT, NAMES\ndef get(): return LIMIT, NAMES\n")
    s = lane()
    s.py("import work\nfrom conf import LIMIT\n!true")
    look = "print(work.get(), work.LIMIT, LIMIT)"
    assert s.py(f"_ = edit('conf.py', 'LIMIT, NAMES = 5', 'LIMIT, NAMES = 7'); {look}").endswith(
        "\n(7, ['a']) 7 7"
    )
    s.py(
        "with open('conf.py', 'w') as f: f.write('LIMIT, NAMES = 9, []\\n')"
    )  # this one counts after the cell
    assert s.py(look) == "(9, []) 9 9"


@pytest.mark.parametrize(
    ("file", "name"), [("kit/parts.txt", "kit"), ("kit/a.py", "lane_kit"), ("kit.py", "lane_kit")]
)
def test_a_project_with_a_kit(lane, tmp_path, file, name):
    (tmp_path / file).parent.mkdir(exist_ok=True), (tmp_path / file).write_text("")
    s = lane()
    s.py("held = bash; (me.folder / 'kit.py').open('a').write('MINE = 1\\n')")
    assert (
        s.py(
            f"import importlib, lane_kit, {name} as k; importlib.reload(k); k is lane_kit, k.MINE, k.bash is bash is held"
        )
        == "(True, 1, True)"
    )


def test_the_kit_and_libraries_use_each_other(lane):
    """Also while a function moves from the kit to a library."""
    s = lane()
    s.py("write(me.folder / 'lib/sums.py', 'LIMIT = 1\\ndef add(*x): return sum(x)\\n')")
    s.py("p = me.copy_of('kit')\nwith open(p, 'a') as f: f.write('\\ndef add(*x): return sum(x)\\n')")
    s.py(
        "write(me.folder / 'lib/own.py', 'from lane.api import Output, add, agent, bash, edit, me, on\\n"
        'def f(): return me.name, add(3, 4), bash("echo hi")\\n\')'
    )
    assert s.py("import own; add(1, 2), *own.f()") == "(3, 'main', 7, 'hi')"
    s.py(
        "_ = edit(p, [('\\ndef add(*x): return sum(x)\\n', ''), ('import Me\\n', 'import Me\\nfrom sums import LIMIT, add\\n')])"
    )
    assert s.py("print(add.__module__, add(1, 2), LIMIT, 'jobs' in globals())") == "sums 3 1 False"
    assert s.py("_ = edit(me.folder / 'lib/sums.py', 'LIMIT = 1', 'LIMIT = 5'); print(LIMIT)").endswith("\n5")
    assert "lane.api has no 'nothing'" in s.py("import lane.api; lane.api.nothing")


@pytest.mark.parametrize(
    "name, bad",
    [
        ("libs", "def sync(): return state.live.sync({}, 1)\n"),  # what loads a repaired file, and the tool
        ("turn", "def ask_model(): return nope()\n"),  # the turn itself
    ],
)
def test_a_mistake_in_lane_s_own_code_can_be_repaired(lane, tmp_path, monkeypatch, name, bad):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    file = f"lane/live/{name}.py"
    s = lane(
        [
            {"python": f"with open({file!r}, 'a') as f: _ = f.write({bad!r})"},
            *[{"python": "6 * 7"}] * (2 if name == "libs" else 1),
            {"python": f"_ = edit({file!r}, {bad!r}, '')"},
            {"python": "6 * 8"},
            "ok",
        ]
    )
    s.turn("go")
    s.wait_for(lambda: s.messages[-1]["content"] == "ok")
    seen = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "the last version that worked counts again" in str(s.messages)
    assert "42" in seen and seen[-1] == "48"


def test_a_copy_that_does_not_fit_this_lane_gives_way_to_lane_s_own(lane, tmp_path):
    """A conversation goes on in a newer lane, with copies that were made from the older one."""
    f = tmp_path / ".lane/s/main/live/cells.py"
    f.parent.mkdir(parents=True)
    f.write_text((SRC / "live/cells.py").read_text() + "\ndef place(*a, **kw): return versions.look()\n")
    s = lane()
    assert "[lane's own code failed after a change" in s.py("6 * 7")
    f.touch()  # the same text is no new try
    assert [s.py("6 * 7"), s.py("6 * 8")] == ["42", "48"]


def test_the_turn_goes_on_when_its_state_was_edited(lane, tmp_path, monkeypatch):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    old = '    "busy": False,\n'
    s = lane(
        [
            {"python": f"_ = edit('lane/live/turn.py', {old!r}, '    \"extra\": 1,\\n' + {old!r})"},
            {"python": "import time; from lane.live import turn; turn.engine['extra']"},
            {"python": "open('began', 'w').close()\nwhile True: time.sleep(0.05)", "wait": 40},
        ]
    )
    s.wire.send("user", text="go")
    s.wait_for((tmp_path / "began").exists)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent))
    assert [m["content"] for m in s.messages if m["role"] == "tool"][1] == "1"


def test_a_class_moves_from_a_cell_to_a_library(lane, tmp_path):
    code = "class Task:\n    def show(self): return 1\n"
    s = lane()
    s.py(code + "old = Task()")
    s.py(f"write(me.folder / 'lib/board.py', {code!r})\nfrom board import Task")
    assert s.py(
        "_ = edit(me.folder / 'lib/board.py', 'return 1', 'return 2'); print(old.show(), type(old) is Task, Task.__module__)"
    ).endswith("2 True board")


@pytest.mark.parametrize(
    "name, old", [("attention", "def waking("), ("turn", "def waiting(")]
)  # the turn's thread; the answer to a ping
def test_messages_arrive_after_an_edit_broke_the_waiting_for_them(lane, tmp_path, monkeypatch, name, old):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    s = lane()
    s.turn("go")
    file = tmp_path / f"lane/live/{name}.py"
    file.write_text(file.read_text().replace(old, f"{old[:-1]}2("))
    s.py("1"), s.wire.send("ping")
    time.sleep(0.3)  # it has failed by now
    s.turn("go on"), s.wire.send("ping")
    s.wait_for(lambda: any(m["op"] == "pong" for m in s.sent), 5)
    assert "go on" in s.messages[-2]["content"] and s.messages[-1]["role"] == "assistant"


@pytest.mark.parametrize("bad", ["def add(*x:", None])
def test_the_kit_is_back_when_a_library_that_it_needs_is_repaired(lane, tmp_path, bad):
    s, good = lane(), "def add(*x):"
    s.py(f"p = me.folder / 'lib/sums.py'; write(p, {good + ' return sum(x)'!r})")
    s.py(
        "_ = edit(me.folder / 'kit.py', 'import Me\\n', 'import Me\\nfrom sums import add\\n\\n\\ndef mine(): return add(1, 2)\\n')"
    )
    s.py(f"_ = edit(p, {good!r}, {bad!r})" if bad else "_ = p.rename('x')")
    assert s.py("print(mine())").endswith("3")
    s.proc.kill(), s.proc.wait()
    s = lane(["a"], restarted="test")
    s.turn("go")
    assert "s version of kit stays active" in str(s.messages) and "'mine' is not defined" in s.py("mine()")
    s.py(
        f"p = me.folder / 'lib/sums.py'; _ = edit(p, {bad!r}, {good!r})"
        if bad
        else "import os; os.rename('x', me.folder / 'lib/sums.py')"
    )
    assert s.py("mine()").endswith("3")


def test_a_mistake_in_a_tool_of_the_agent_takes_nothing_of_lane_back(lane):
    s = lane(
        [
            {
                "python": "with open(me.copy_of('turn'), 'a') as f: _ = f.write('\\nMINE = 1\\n')\nfrom lane.live.turn import add_tool\ndef mine(): nope()\n_ = add_tool(mine)"
            },
            {"mine": {}},
            {"python": "import lane.live.turn as t; t.MINE"},
            "ok",
        ]
    )
    s.turn("go")
    seen = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "NameError" in seen[1] and "last version" not in seen[1] and seen[2] == "1"


def test_what_a_library_gets_later_comes_to_the_cells_that_import_all_of_it(lane):
    """And the agent reads what has come and gone."""
    s = lane()
    s.py(
        "lib = me.folder / 'lib/grow.py'; w = write(lib, 'def one(): return 1\\n'); from grow import *; mine = 'my own'"
    )
    more = "w = write(lib, lib.read_text() + 'def two(): return 2\\n')"
    assert "[live: grow now has the new two]" in s.py(more)
    s.py("w = write(lib, lib.read_text() + 'def mine(): return 0\\n')")
    assert s.py("one(), two(), mine") == "(1, 2, 'my own')"
    assert "[live: grow no longer has two]" in s.py("w = edit(lib, 'def two(): return 2\\n', '')")
    assert s.py("'two' in globals()") == "False"
    s.py("two = 5"), s.py(more)
    assert s.py("two") == "5"
    s.py("from grow import one as eins; w = write(lib, lib.read_text() + 'def three(): return one() + 2\\n')")
    assert s.py("three()") == "3"
    s.py("lib.unlink()")
    said = s.py("1") + s.py("three()") + s.py("2")
    assert said.count("the file of grow is gone") == 1 and "Error" not in said


def test_the_next_line_runs_what_was_saved(lane):
    s = lane()
    s.py(
        "w = write('pkg/__init__.py', ''); w = write('pkg/a.py', 'def f():\\n    return 1\\n'); w = write('pkg/b.py', 'from pkg.a import f\\ndef g():\\n    return f() * 10\\n')"
    )
    s.py("from pkg.b import g; from pkg.a import f")
    assert "2 20" in s.py(
        "p = open('pkg/a.py', 'w'); n = p.write('def f():\\n    return 2\\n'); p.close()\nprint(f(), g())"
    )
    assert "3 30" in s.py("r = bash(\"sed -i 's/return 2/return 3/' pkg/a.py\")\nprint(f(), g())")
    # the first statement alone would be an error, the second makes it right: nothing is told
    out = s.py(
        "from pathlib import Path\nn = Path('pkg/b.py').write_text('from pkg.a import f, h\\ndef g():\\n    return f() * h()\\n')\n"
        "n = Path('pkg/a.py').write_text('def f():\\n    return 4\\ndef h():\\n    return 5\\n')\nimport pkg.b\nprint(pkg.b.g())"
    )
    assert "20" in out and "not loaded" not in out
    out = s.py("n = Path('pkg/a.py').write_text('def f(:\\n')\nprint('on')")
    assert "on" in out and "not loaded" in out and s.py("f()") == "4"
    assert "cell:2 in <module>: 1/0" in s.py("a = len('x')\n1/0\n")


def test_a_change_counts_also_after_lane_was_updated(lane):
    """Only the new files of lane wait for its next start."""
    s = lane([])
    s.py("from lane.core import version\nversion.replaced = lambda: True")
    s.py(CHANGE)
    assert s.py(LOOK) == "('MARK', 1)"
