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


def test_a_change_is_there_after_a_restart(lane):
    s = lane()
    s.py(CHANGE)
    assert s.py(LOOK) == "('MARK', 1)"
    s.close()
    assert lane().py(LOOK) == "('MARK', 1)"


@pytest.mark.parametrize("name", ["cells", "me", "state", "turn"])
def test_a_broken_copy_does_not_keep_the_session_from_starting(lane, tmp_path, name):
    """The copies come along to subagents and are there after a restart."""
    d = tmp_path / ".lane/s/main/live"
    d.mkdir(parents=True)
    (d / f"{name}.py").write_text("def broken(:\n")
    (d / "hooks.py").write_text((SRC / "live/hooks.py").read_text() + "\nMINE = 1\n")
    s = lane(["one"])
    s.turn("hi")
    assert f"s version of lane.live.{name} stays active" in str(s.requests[0]["messages"])
    assert (
        s.py(
            "import sys, lane.live as x; x.turn.attention is sys.modules['lane.live.attention'], x.hooks.MINE, bash('echo hi')"
        )
        == "(True, 1, 'hi')"
    )


def test_a_copy_of_the_kit_is_the_kit(lane):
    assert lane().py("me.copy_of('kit') == me.folder / 'kit.py'") == "True"


def test_a_library_hides_no_package_and_no_module_of_the_project(lane, tmp_path):
    for f in (".lane/lib/difflib.py", ".lane/lib/utils.py", ".lane/lib/fine.py", "src/utils.py"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text(f"FILE = {f!r}\ndef one(): pass\n")
    s = lane()
    assert (
        s.py("import difflib, utils, fine\nhasattr(difflib, 'FILE'), utils.FILE, fine.FILE")
        == "(False, 'src/utils.py', '.lane/lib/fine.py')"
    )
    out = s.py("from lane.live import libs; print(libs.index())")
    assert (
        "`import utils` gives" in out
        and out.count("cannot be imported") == 2
        and "fine:\n  fine.one()" in out
    )


def test_a_library_of_the_user_is_there_in_all_projects(lane, tmp_path):
    user = tmp_path / "user"
    for f, n in (("user/lib/everywhere.py", 1), ("user/lib/both.py", 1), ("p/.lane/lib/both.py", 2)):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text(f'"""What it does."""\nN = {n}\ndef one(x: int) -> int: return N\n')
    s = lane(tmp=tmp_path / "p", config={"userDir": str(user)})
    assert (
        s.py("import everywhere, both\neverywhere.one(0), both.one(0)") == "(1, 2)"
    )  # that of the project comes first
    assert "everywhere: What it does.\n  everywhere.one(x: int) -> int" in s.py(
        "from lane.live import libs; print(libs.index())"
    )
    (user / "lib/everywhere.py").write_text("def one(x): return 5\n")
    s.py("0")
    assert s.py("everywhere.one(0)") == "5"


def test_a_plugin_ends_with_its_file_and_clashes_are_told(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    d.mkdir(parents=True)
    guard = "from lane.api import hook, Block\n@hook('shell')\ndef guard(s):\n    if 'rm' in s: raise Block('no')\n"
    (d / "guard.py").write_text(guard)
    (d / "json.py").write_text("X = 1\n")
    s = lane()
    assert "Block: no" in s.py("bash('echo rm')")
    assert "there is a module json already" in s.py(
        "from lane.live import attention; [m['text'] for m in attention.inbox]"
    )
    (d / "guard.py").unlink()
    s.py("1"), s.py("1")
    assert s.py("bash('echo rm')") == "rm"
    (d / "guard.py").write_text(guard)
    s.py("1")
    assert "Block: no" in s.py("bash('echo rm')")


def test_what_is_gone_is_named_as_gone(lane):
    s = lane()
    s.py("write(me.folder / 'lib/one.py', 'def f(): pass\\ndef g(): pass\\n')\nimport one")
    assert "[live: one now has the new h and no longer has f]" in s.py(
        "write(me.folder / 'lib/one.py', 'def g(): pass\\ndef h(): pass\\n')"
    )
    s.py("(me.folder / 'lib/one.py').unlink()")
    said = s.py("1") + s.py("one.g()") + s.py("2")
    assert (
        said.count("[live: the file of one is gone; what was loaded from it stays]") == 1
        and "Error" not in said
    )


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
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/slow.py").write_text("import time\nX = 1\n")
    s = lane(
        [
            {
                "python": "import slow; edit('.lane/lib/slow.py', 'X = 1', 'X = 2\\nwhile True: time.sleep(0.02)')",
                "wait": 0.3,
            },
            "goes on",
        ]
    )  # it is never there
    s.turn("go")
    assert "goes on" == s.messages[-1]["content"] and s.py("6 * 7") == "42"


def test_events_go_on_beside_a_library_that_takes_long(lane, tmp_path):
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/slow.py").write_text(
        "import time\nfrom kit import loop\nX, old, new = 1, [], []\ndef seen(e): old.append(e.n)\nloop.on('tick', seen)\n"
    )
    s = lane()
    s.py(
        "import slow, time, threading\ndef save(): edit('.lane/lib/slow.py', [('X,', 'loop.on(\"up\", lambda e: new.append(e.n)); loop.emit(\"up\", n=1)\\ntime.sleep(1.5)\\nX,')])"
    )
    out = s.py("""def later(): time.sleep(0.2); save()  # a cell that has just begun would load the file itself
t = threading.Thread(target=later); t.start(); time.sleep(0.6); begun = time.time()
loop.on('tick', lambda e: got.append(e.n)); got = []; loop.emit('tick', n=1); time.sleep(0.2)
print(got, slow.old, t.is_alive(), time.time() - begun < 0.6)""")
    assert out == "[1] [1] True True"
    assert (
        s.py(
            "t.join(); loop.emit('tick', n=2); loop.emit('up', n=2); time.sleep(0.2); print(got, slow.old, slow.new)"
        )
        == "[1, 2] [1, 2] [1, 2]"
    )


def test_an_import_and_an_edit_that_need_each_other(lane, tmp_path):
    (tmp_path / ".lane/lib").mkdir(parents=True)
    (tmp_path / ".lane/lib/a.py").write_text("X = 1\n")
    (tmp_path / ".lane/lib/watcher.py").write_text(
        "import time\nfrom kit import loop, write, me\ntime.sleep(0.6)\ndef seen(e): pass\nloop.on('tick', seen)\nwrite(me.folder / 'lib/b.py', 'Y = 1\\n')\n"
    )
    s = lane()
    s.py("import a, time\ndef first():\n    import watcher\nj = bg(first); time.sleep(0.2)")
    s.py(
        "got = []; loop.timer(0.05, lambda: got.append(1)); k = bg(lambda: edit('.lane/lib/a.py', 'X = 1', 'import watcher\\nX = 2')); time.sleep(0.1)"
    )
    out = s.py("j.wait(); k.wait(); time.sleep(0.1); print(len(got), j.running, a.X)")
    assert out == "1 False 2"


def test_messages_arrive_with_a_copy_of_attention_from_an_older_lane(lane, tmp_path):
    """What turn.py calls there must keep its name and parameters; what the copy lacks stays lane's."""
    text = (SRC / "live/attention.py").read_text()
    text = (
        text[: text.index("def waking(")]
        + text[text.index("def wake(") : text.index("def fetch(")]
        + text[text.index("def release(") :]
    )
    (tmp_path / ".lane/s/main/live").mkdir(parents=True)
    (tmp_path / ".lane/s/main/live/attention.py").write_text(text)
    s = lane(["hi"])
    s.turn("go")
    assert s.messages[-1]["content"] == "hi" and s.messages[1]["said"] is True


def test_a_value_follows_its_file_wherever_it_was_imported(lane, tmp_path):
    (tmp_path / "conf.py").write_text("LIMIT, NAMES = 5, ['a']\n")
    (tmp_path / "work.py").write_text("from conf import LIMIT, NAMES\ndef get(): return LIMIT, NAMES\n")
    s = lane()
    s.py("import work\nfrom conf import LIMIT")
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
    assert s.py(f"import lane_kit, {name} as k; lane_kit.bash is k.bash is bash") == "True"


def test_a_library_has_one_place_to_import_from(lane):
    s = lane()
    s.py("with open(me.folder / 'kit.py', 'a') as f: f.write('\\ndef mine(): return 7\\n')")
    s.py(
        "write(me.folder / 'lib/own.py', 'from lane.api import Output, agent, bash, edit, me, mine, on\\n"
        'def f(): return me.name, mine(), bash("echo hi")\\n\')'
    )
    assert s.py("import own; own.f()") == "('main', 7, 'hi')"
    assert "lane.api has no 'nothing'" in s.py("import lane.api; lane.api.nothing")


def test_reload_of_the_kit(lane):
    s = lane()
    s.py("import importlib, kit; held = bash; (me.folder / 'kit.py').open('a').write('MINE = 1\\n')")
    assert (
        s.py("importlib.reload(kit); kit.MINE, bash is held is kit.bash, bash('echo hi')")
        == "(1, True, 'hi')"
    )


def test_a_function_moves_from_the_kit_to_a_library(lane, tmp_path):
    s = lane()
    s.py(
        "p = me.folder / 'kit.py'; write(me.folder / 'lib/sums.py', 'LIMIT = 1\\ndef add(*x): return sum(x)\\n')"
    )
    s.py("with open(p, 'a') as f: f.write('\\ndef add(*x): return sum(x)\\n')")
    assert s.py("add(1, 2)") == "3"
    s.py(
        "_ = edit(p, [('\\ndef add(*x): return sum(x)\\n', ''), ('import Me\\n', 'import Me\\nfrom sums import LIMIT, add\\n')])"
    )
    assert s.py("print(add.__module__, add(1, 2), LIMIT, 'jobs' in globals())") == "sums 3 1 False"
    assert s.py("_ = edit(me.folder / 'lib/sums.py', 'LIMIT = 1', 'LIMIT = 5'); print(LIMIT)").endswith("\n5")


def test_a_copy_counts_from_the_first_error_on(lane, tmp_path):
    (tmp_path / ".lane/s/main/live").mkdir(parents=True)
    (tmp_path / ".lane/s/main/live/hints.py").write_text("def hint(e): return 'my hint'\n")
    assert "[my hint]" in lane().py("1 / 0")


@pytest.mark.parametrize(
    "name, old, new, out",
    [
        ("turn", "    before = sync()\n", "    before = synk()\n", "[tool failed]"),  # the only tool
        (
            "libs",
            "state.live.sync()",
            "state.live.sync({}, 1)",
            "[tool failed]",
        ),  # what loads a repaired file; calls core as another version has it
        ("turn", "    reply = ask_model()\n", "    reply = ask()\n", None),
    ],
)  # the turn itself
def test_a_mistake_in_lane_s_own_code_can_be_repaired(lane, tmp_path, monkeypatch, name, old, new, out):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    file = f"lane/live/{name}.py"
    s = lane(
        [
            {"python": f"_ = edit({file!r}, {old!r}, {new!r})"},
            *[{"python": "6 * 7"}] * (2 if out else 1),
            {"python": f"_ = edit({file!r}, {new!r}, {old!r})"},
            {"python": "6 * 8"},
            "ok",
        ]
    )
    s.turn("go")
    s.wait_for(lambda: s.messages[-1]["content"] == "ok")
    seen = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "the last version that worked counts again" in str(s.messages) and (
        not out or any(x.startswith(out) for x in seen)
    )
    assert "42" in seen and seen[-1] == "48"


def test_a_mistake_that_was_taken_back_does_not_come_again(lane, tmp_path, monkeypatch):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    s, file = lane(), tmp_path / "lane/live/turn.py"
    file.write_text(file.read_text().replace("    before = sync()\n", "    before = synk()\n"))
    s.py("0")  # it loads the mistake
    assert "the last version that worked counts again" in s.py("6 * 7")
    file.touch()  # the same text is no new try
    assert [s.py("6 * 7"), s.py("6 * 8")] == ["42", "48"]


def test_a_copy_that_does_not_fit_this_lane_gives_way_to_lane_s_own(lane, tmp_path):
    """A conversation goes on in a newer lane, with copies that were made from the older one."""
    (tmp_path / ".lane/s/main/live").mkdir(parents=True)
    text = (SRC / "live/cells.py").read_text()
    (tmp_path / ".lane/s/main/live/cells.py").write_text(
        text.replace("        versions.settle()\n", "        versions.settle(), versions.look()\n")
    )
    s = lane()
    assert "[lane's own code failed after a change" in s.py("6 * 7")
    assert s.py("6 * 7") == "42"


def test_the_turn_goes_on_when_its_state_was_edited(lane, tmp_path, monkeypatch):
    shutil.copytree(SRC, tmp_path / "lane", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr("conftest.SRC", tmp_path / "lane")
    old = '    "ended": None,'
    s = lane(
        [
            {"python": f"_ = edit('lane/live/turn.py', {old!r}, '    \"extra\": 1,' + {old!r})"},
            {"python": "import time; from lane.live import turn; turn.engine['extra']"},
            {"python": "time.sleep(30)", "wait": 40},
        ]
    )
    s.wire.send("user", text="go")
    s.wait_for(lambda: len(s.requests) == 3)
    time.sleep(0.3), s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 5)
    assert [m["content"] for m in s.messages if m["role"] == "tool"][1] == "1"


def test_a_class_moves_from_a_cell_to_a_library(lane, tmp_path):
    code = "class Task:\n    def show(self): return 1\n"
    s = lane()
    s.py(code + "old = Task()")
    s.py(f"write(me.folder / 'lib/board.py', {code!r})\nfrom board import Task")
    assert s.py(
        "_ = edit(me.folder / 'lib/board.py', 'return 1', 'return 2'); print(old.show(), type(old) is Task, Task.__module__)"
    ).endswith("2 True board")
    (s.dir / "lib/board.py").write_text(code.replace("return 1", "return 3"))
    s.wait_for(lambda: s.wire.send("ping") or s.py("old.show()") == "3")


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
    time.sleep(0.5), s.turn("go on"), s.wire.send("ping")
    s.wait_for(lambda: any(m["op"] == "pong" for m in s.sent), 5)
    assert (
        any(m["role"] == "user" and "go on" in m["content"] for m in s.messages)
        and s.messages[-1]["role"] == "assistant"
    )


def test_a_deleted_copy_is_not_named_any_more(lane):
    s = lane()
    s.py("import lane.live.attention as a; p = me.copy_of('attention')")
    assert s.py("p.parent.name in a.__file__") == "True"
    s.py("p.unlink()")
    assert s.py("a.__file__.endswith('src/lane/live/attention.py') and '/.lane/' not in a.__file__") == "True"


@pytest.mark.parametrize("bad", ["def add(*x:", "nothing\ndef add(*x):", None])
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
    out = s.py(
        "p = me.folder / 'lib/sums.py'; "
        + (
            f"_ = edit(p, {bad!r}, {good!r})"
            if bad
            else "from pathlib import Path; _ = Path('x').rename(p); 1"
        )
        + "\nmine()"
    )
    assert (out if bad else s.py("mine()")).endswith("3")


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


def test_a_library_of_the_session_counts_before_that_of_the_project(lane):
    s = lane()
    s.py("""def put(folder, who):
    for x in ('logs.py', 'more/sub.py'): write(f'{folder}/lib/{x}', f'def one(): return "{who}"\\n')
    write(f'{folder}/lib/more/__init__.py', 'from .sub import one\\n')
put('.lane', 'project')
import logs, more""")
    s.py("put(me.folder, 'mine')")
    assert s.py("logs.one(), more.one(), more.sub.one()") == "('mine', 'mine', 'mine')"


def test_a_deleted_library_comes_back_as_a_package(lane):
    s = lane()
    s.py("write('.lane/lib/helpers.py', 'def one(): return 1\\n')\nimport helpers")
    s.py("import os; os.remove('.lane/lib/helpers.py')")
    s.py("1"), s.py("1")
    s.py("write('.lane/lib/helpers/__init__.py', 'def one(): return 2\\n')")
    assert s.py("helpers.one()") == "2"


def test_a_library_with_a_name_that_cannot_be_imported(lane):
    out = lane().py(
        "write('.lane/lib/eval-utils.py', 'def score(): return 1\\n')\nfrom lane.live import libs; print(libs.index())"
    )
    assert (
        "eval-utils: cannot be imported by this name; give it another name" in out
        and "eval-utils.score" not in out
    )
    out = lane().py(
        "write('.lane/lib/my.utils.py', 'def score(): return 1\\n')\nfrom lane.live import libs; print(libs.index())"
    )
    assert "my.utils: cannot be imported by this name" in out  # it is no module `utils` of a package `my`


def test_what_a_library_gets_later_comes_to_the_cells_that_import_all_of_it(lane):
    s = lane()
    s.py(
        "lib = me.folder / 'lib/grow.py'; w = write(lib, 'def one(): return 1\\n'); from grow import *; mine = 'my own'"
    )
    s.py(
        "w = write(lib, lib.read_text() + 'def two(): return 2\\ndef mine(): return 0\\ndef _hidden(): return 0\\n')"
    )
    assert s.py("one(), two(), mine, '_hidden' in globals()") == "(1, 2, 'my own', False)"
    s.py("w = edit(lib, 'def two(): return 2\\n', 'def two(): return 22\\n')")
    assert s.py("two()") == "22"
    s.py("w = edit(lib, 'def two(): return 22\\n', '')")
    assert s.py("'two' in globals()") == "False"
    s.py("two = 5")
    s.py("w = write(lib, lib.read_text() + 'def two(): return 2\\n')")
    assert s.py("two") == "5"
    s.py("from grow import one as eins; w = write(lib, lib.read_text() + 'def three(): return one() + 2\\n')")
    assert s.py("three()") == "3"
    assert "No module" in s.py("from nothing import *") and s.py("1 + 1") == "2"
    s.close()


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


def test_what_loads_between_the_lines_is_not_seen(lane):
    s = lane()
    assert s.py("x = 0\nfor i in range(3):\n    x += len(str(i))\nx") == "3"
    assert s.py("[k for k in globals() if 'follow' in k]") == "[]"
    assert "cell:2 in <module>: 1/0" in s.py("a = len('x')\n1/0\n")


def test_an_earlier_cell_that_runs_again_follows_its_files_too(lane):
    s = lane()
    s.py("w = write('m.py', 'def f(): return 1\\n')\nfrom m import f")
    s.py("def turn(n):\n    open('m.py', 'w').write(f'def f(): return {n}\\n')\nturn(7)\nseen = f()")
    s.py("seen = 0; w = write('m.py', 'def f(): return 1\\n')")
    assert s.py("[c.run() for c in me.cells if 'seen = f' in c]\nseen, f()").endswith("(7, 7)")
