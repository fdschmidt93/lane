"""Defects found in review of the live loader, the loop, the session and its tools; each of these failed before."""

import importlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import traceback
from pathlib import Path

import pytest
from conftest import pythons
from test_live import lib  # noqa: F401

from lane.core.live import Live, Registry


def src(text, **kw):
    text = textwrap.dedent(text).lstrip("\n")
    for k, v in kw.items():
        text = text.replace("{" + k + "}", v)
    return text


@pytest.fixture
def project(tmp_path):
    """A live loader whose folder is a project: modules are loaded by Python itself, not statement by statement."""
    live = Live({"__name__": "__main__"})
    live.add_root(tmp_path)
    live.rules = Registry(live)
    sys.modules["liverules"] = rules = type(sys)("liverules")
    rules.add = lambda what, do=None, close=None: live.rules.add({"what": what, "do": do, "close": close})
    sys.path.insert(0, str(tmp_path))
    before = set(sys.modules)

    def write(name, text):
        (tmp_path / f"{name}.py").write_text(src(text))
        live.stamps[name] = None
        __import__("importlib").invalidate_caches()

    live.write = write
    yield live
    sys.path.remove(str(tmp_path))
    for m in set(sys.modules) - before:
        if (getattr(sys.modules[m], "__file__", None) or "").startswith(str(tmp_path)):
            del sys.modules[m]


# -- live modules -------------------------------------------------------------------------------------------


def test_a_name_that_moves_to_another_function_does_not_rewrite_the_first(lib):  # noqa: F811
    text = "def f(): return 'f'\ndef g(): return 'g'\ncb = {x}\nclass K:\n    run = {x}\n    other = {n}\n"
    m = lib.new(src(text, x="f", n="1"))
    lib.edit(m, src(text, x="g", n="2"))
    assert (m.f(), m.g(), m.cb(), m.K.run()) == ("f", "g", "g", "g")
    ns = lib.main
    exec("def f(): return 'f'\ndef g(): return 'g'\ncb = f", ns)
    for new, want in (("cb = g", "g"), ("cb = lambda: 'l'", "l")):
        before = dict(ns)
        exec(new, ns)
        lib.live.cell(before)
        assert (ns["f"](), ns["g"](), ns["cb"]()) == ("f", "g", want)


def test_a_cell_can_wrap_the_function_it_replaces(lib):  # noqa: F811
    ns = lib.main
    exec("def f(): return 1", ns)
    before = dict(ns)
    exec("orig = f\ndef f(): return orig() + 1", ns)
    lib.live.cell(before)
    assert ns["f"]() == 2 and ns["orig"]() == 1


def test_objects_keep_their_state_when_a_method_changes(lib):  # noqa: F811
    text = """
    import json
    class Store:
        def __init__(self): self.items = []
        def show(self): return "v{n}"
    store = Store()
    """
    m = lib.new(src(text, n="1"))
    m.store.items.append("x")
    lib.edit(m, src(text, n="2"))
    assert (m.store.items, m.store.show()) == (["x"], "v2")
    lib.edit(m, src(text, n="2").replace("self.items = []", "self.items, self.more = [], 1"))
    assert m.store.more == 1  # made differently now, so it is made again


def test_a_longer_import_line_runs_nothing_else(lib):  # noqa: F811
    m = lib.new("from os import path\nimport json\nmade = [path.join('a', 'b')]\nd = json.loads('[]')\n")
    m.made.append(1), m.d.append(1)
    lib.edit(
        m, "from os import path, sep\nimport json, re\nmade = [path.join('a', 'b')]\nd = json.loads('[]')\n"
    )
    assert m.made == ["a/b", 1] and m.d == [1] and m.sep == "/" and m.re.escape("a") == "a"


def test_registrations_of_a_project_module_survive_an_edit_elsewhere_in_it(project):
    text = "import liverules  # as lane.api\n\ndef a(): return 1\nliverules.add('a', a)\ndef b(): return {n}\nliverules.add('b', b)\n"
    project.write("proj1", src(text, n="1"))
    project.main["proj1"] = importlib.import_module("proj1")
    project.write("proj1", src(text, n="2"))
    done, failed = project.sync()
    assert (
        not failed
        and sorted((r["what"], r["do"]()) for r in project.rules) == [("a", 1), ("b", 2)]
        and project.main["proj1"].b() == 2
    )
    project.write("proj1", src(text, n="2").replace("liverules.add('a', a)\n", ""))
    project.sync()
    assert [r["what"] for r in project.rules] == ["b"]


def test_what_others_register_during_an_edit_stays(lib):  # noqa: F811
    """Another file that it imports, also if it fails then, or another thread."""
    m = lib.new("import liverules\nliverules.add('mine')\nx = 1\n")
    helper = lib.write("import liverules\nliverules.add('helper')\n")
    importlib.invalidate_caches()
    with pytest.raises(ZeroDivisionError):
        lib.edit(
            m,
            f"import liverules\nliverules.add('mine')\nx = 1\nimport {helper}\nliverules.add('half')\n1/0\n",
        )
    assert [r["what"] for r in lib.rules] == ["mine", "helper"]
    m = lib.new("import liverules\nx = 1\n")
    t = threading.Timer(0.1, lambda: lib.rules.add({"what": "theirs"}))
    t.start()
    lib.edit(m, "import liverules, time\ntime.sleep(0.3)\nx = 1\n")
    t.join()
    lib.edit(m, "import liverules, time\ntime.sleep(0.01)\nx = 1\n")
    assert [r["what"] for r in lib.rules] == ["mine", "helper", "theirs"]


def test_two_threads_import_modules_that_need_each_others_lock(lib):  # noqa: F811
    b = lib.write("import time\ntime.sleep(0.3)\nx = 1\n")
    a = lib.write(f"import time\ntime.sleep(0.1)\nimport {b}\n")
    __import__("importlib").invalidate_caches()
    ts = [threading.Thread(target=__import__, args=(n,), daemon=True) for n in (b, a)]
    ts[1].start(), time.sleep(0.05), ts[0].start()
    [t.join(5) for t in ts]
    assert not any(t.is_alive() for t in ts)


def test_super_works_in_decorated_methods_after_an_edit(lib):  # noqa: F811
    text = """
    import functools
    def deco(f):
        @functools.wraps(f)
        def w(*a): return f(*a)
        return w
    class A:
        def f(self): return "a"
    class B(A):
        @deco
        def f(self): return super().f() + "{v}"
        class Inner:
            def g(self): return "{v}"
    """
    m = lib.new(src(text, v="1"))
    b, inner = m.B(), m.B.Inner()
    lib.edit(m, src(text, v="2"))
    assert b.f() == "a2" and m.B().f() == "a2" and inner.g() == "2"


def test_subclasses_keep_the_one_class_they_come_from(lib):  # noqa: F811
    names = [f"C{i}" for i in range(12)]
    text = "class C0:\n    def f(self): return {n}\n" + "".join(
        f"class {b}({a}): pass\n" for a, b in zip(names, names[1:])
    )
    m = lib.new(src(text, n="1"))
    first = [getattr(m, n) for n in names]
    lib.edit(m, src(text, n="2"))
    assert (
        [getattr(m, n) for n in names] == first
        and m.C11.__mro__[:-1] == tuple(reversed(first))
        and m.C11().f() == 2
    )


def test_enum_members_held_elsewhere_stay_members(lib):  # noqa: F811
    m = lib.new("import enum\nclass E(enum.Enum):\n    A = 1\n    B = 2\nclass N(enum.IntEnum):\n    A = 1\n")
    held = [m.E.A, m.E.B, m.N.A]
    lib.edit(
        m,
        "import enum\nclass E(enum.Enum):\n    A = 1\n    B = 3\n    C = 4\nclass N(enum.IntEnum):\n    A = 1\n    D = 2\n",
    )
    assert (
        held[0] is m.E.A is m.E(1) is m.E["A"]
        and list(m.E)[0] is held[0]
        and m.E.B.value == 3
        and held[2] is m.N.A
    )
    assert isinstance(held[0], m.E) and held[0].name == "A" and [e.name for e in m.E] == ["A", "B", "C"]


def test_line_numbers_of_decorated_functions(lib):  # noqa: F811
    helper = lib.new(
        "import functools\ndef deco(f):\n    @functools.wraps(f)\n    def w(*a):\n        return f(*a)\n    return w\n"
    )
    text = f"from {helper.__name__} import deco\n@deco\ndef f():\n    return 1/0\n"
    m = lib.new(text)
    lib.edit(m, "# a\n# b\n" + text)
    with pytest.raises(ZeroDivisionError) as e:
        m.f()
    assert [
        (os.path.basename(x.filename), x.lineno, x.line)
        for x in traceback.extract_tb(e.value.__traceback__)[1:]
    ] == [(f"{helper.__name__}.py", 5, "return f(*a)"), (f"{m.__name__}.py", 6, "return 1/0")]


def test_edits_that_need_each_other_load_in_one_pass(lib):  # noqa: F811
    a = lib.new("x = 1\n")
    b = lib.new("y = 1\n")
    lib.write(f"from {b.__name__} import new\nx = 2\n", a.__name__)
    lib.write("y = 1\ndef new(): return 1\n", b.__name__)
    lib.live.stamps[a.__name__] = lib.live.stamps[b.__name__] = None
    done, failed = lib.live.sync()
    assert not failed and a.x == 2


def test_installed_packages_inside_of_a_project_are_not_followed(project, tmp_path, monkeypatch):
    for folder, name in (("env/site-packages", "pxinst"), (".venv/lib", "pxvenv"), ("src", "pxmine")):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / f"{name}.py").write_text("x = 1\n")
        monkeypatch.syspath_prepend(str(tmp_path / folder))
    mods = [importlib.import_module(x) for x in ("pxinst", "pxvenv", "pxmine")]
    for m in mods:
        Path(m.__file__).write_text("x = 2  # changed\n")
    project.sync()
    assert [sys.modules[m.__name__].x for m in mods] == [1, 1, 2]


# -- a real session -----------------------------------------------------------------------------------------


def stopped(s, timeout=8):
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), timeout)


def test_cells_can_await_at_once_and_a_stop_ends_them(lane):
    s = lane(
        [
            {
                "python": "import asyncio\nquick = False\nwhile not quick: await asyncio.sleep(0.02)\n'slow'",
                "wait": 0.1,
            },
            {"python": "await asyncio.sleep(0.01); quick = True; 'quick'"},
            "ok",
            "late",
            {
                "python": "seen = []\nasync def work():\n    await asyncio.sleep(1); seen.append(1)\nopen('begun', 'w').close()\nawait work()"
            },
            "never",
        ]
    )
    s.turn("go")
    s.wait_for(lambda: "'slow'" in str(s.messages) and s.messages[-1]["role"] == "assistant")
    tools = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "'quick'" in tools[1]
    s.script[:] = s.script[-2:]
    s.wire.send("user", text="go")
    s.wait_for((s.tmp / "begun").exists)
    time.sleep(0.2)
    s.wire.send("stop")
    stopped(s)
    assert s.messages[-1]["content"] == "[stopped by the user]"
    assert s.py("await asyncio.sleep(1.1); seen") == "[]"  # nor does it go on in the next


def test_the_supervisor_connection_is_not_inherited(lane):
    s = lane()
    n = s.py(
        "import os; n = [f for f in os.listdir('/proc/self/fd')]; len([1 for f in n if os.path.exists(f'/proc/self/fd/{f}') and int(f) > 2 and os.get_inheritable(int(f))])"
    )
    assert n == "0"


# -- shell ------------------------------------------------------------------------------------------------------


def test_shell_state_with_own_traps_and_a_vanished_folder(lane, tmp_path):
    s = lane()
    assert s.run("bash", "trap 'echo bye' EXIT\nexport A='x\ny'; mkdir sub; cd sub; true").strip() == "bye"
    assert s.run("bash", 'echo "$A"; basename "$PWD"') == "x\ny\nsub"
    s.run("bash", "rmdir ../sub")
    assert "is gone" in s.run("bash", "pwd") and s.run("bash", 'echo "$A"; pwd') == f"x\ny\n{tmp_path}"
    assert s.run("bash", "set -eu; export B=2; false") == "[exit 1]" and s.run("bash", "echo $B") == "2"
    assert s.run("bash", "export PATH=/nowhere C=3") == "[ok, no output]" and "C=3" in s.run(
        "bash", "echo C=$C"
    )


def test_variables_of_any_kind_reach_the_next_script(lane):
    """Whatever the script has set for itself, and however it ends."""
    s = lane()
    s.run(
        "bash",
        "export LINES_='a\n b=c ' EMPTY= UMLAUT=für IFS=:; declare -x NEVER_SET; set -euf; PATH=/nowhere; exit 3",
    )
    assert s.run("bash", 'printf "<%s>" "$LINES_" "${EMPTY-unset}" "$UMLAUT"') == "<a\n b=c ><><für>"


def test_what_is_in_your_environment_is_not_written_down(lane, tmp_path, monkeypatch):
    """Keys and tokens are there. Of it all only what a script has changed is kept, for the next one and for who goes on."""
    monkeypatch.setenv("SOME_TOKEN", "hunter2")
    s = lane()
    assert s.run("bash", "export A=1; echo $SOME_TOKEN") == "hunter2"
    assert s.run("bash", "echo $A$SOME_TOKEN") == "1hunter2"
    kept = [f for f in s.dir.iterdir() if f.is_file() and f.suffix != ".jsonl"] + [*s.dir.glob("out/*.vars")]
    assert "shell.json" in [f.name for f in kept] and not any(b"hunter2" in f.read_bytes() for f in kept)
    assert os.stat(s.dir / "shell.json").st_mode & 0o077 == 0


def test_environment_changes_in_python_and_unset_in_bash_both_count(lane, tmp_path):
    s = lane()
    s.py("import os; os.environ.update(A='1', B='1')")
    assert s.run("bash", "echo $A$B; unset B; export D=9") == "11"
    assert s.run("bash", "echo $A$B$D") == "19"
    s.py("os.environ['A'] = '2'; del os.environ['B']")
    assert s.run("bash", "echo $A$B$D; export A=3") == "29"
    assert s.run("bash", "echo $A$B$D") == "39"


def test_only_own_jobs_are_adopted(lane, tmp_path):
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        d = tmp_path / ".lane/s/main"
        (d / "out").mkdir(parents=True)
        rec = {
            "name": "old",
            "pid": other.pid,
            "path": str(d / "out/b1.txt"),
            "code": str(d / "out/b1.code"),
            "script": "x",
        }
        (d / "jobs.jsonl").write_text('{"torn\n' + json.dumps(rec) + "\n")
        s = lane(restarted="test")
        assert s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]"
    finally:
        os.killpg(other.pid, signal.SIGKILL)
        other.wait()


# -- output -------------------------------------------------------------------------------------------------------


def test_escape_codes_binary_and_progress_lines(lane):
    s = lane()
    assert (
        s.run(
            "bash",
            r"printf 'a \033]8;;http://x\033\\link\033]8;;\033\\ b\n'; echo keep; printf '\033]0;t\007c\033(B\n'",
        )
        == "a link b\nkeep\nc"
    )
    assert (
        s.run("bash", r"printf '10%%\r100%%\r\n'; printf 'x\000\001y\n'; printf '50%%\r'") == "100%\nxy\n50%"
    )


def test_a_flood_of_output_does_not_fill_the_memory(lane):
    s = lane(["seen"])
    peak = "import resource, os; resource.getrusage(resource.RUSAGE_SELF).ru_maxrss"
    before = int(s.py(peak))
    # a file with a hole: it is large to read, but takes no space on the disk
    s.py(
        "j = bg(bash, 'echo first; until [ -e go ]; do sleep .05; done; echo last', name='big')\nwhile not j.out: pass\nos.truncate(j.path, 200_000_000); open('go', 'w').close()"
    )
    s.wait_for(lambda: s.messages and s.messages[-1]["content"] == "seen", 30)
    said = s.messages[-2]["content"]
    assert "]\nfirst" in said and said.endswith("last") and len(said) < 51_000
    assert int(s.py(peak)) - before < 60_000


def test_output_split_in_the_middle_of_a_character(lane):
    s = lane()
    code = r"""import os, time
for i in range(3): os.write(1, b'\xc3'); time.sleep(.1); os.write(1, b'\xa9')
os.write(1, ('x' + 'é' * 20000).encode())"""
    out = s.py(f"import subprocess, sys; r = subprocess.run([sys.executable, '-c', {code!r}])")
    assert (out.count("\ufffd"), out.count("é")) == (0, 20003)


def test_shown_values_are_not_kept_for_ever(lane):
    s = lane()
    s.py("import weakref, gc\nclass Big(list): pass\nb = Big(); w = weakref.ref(b)")
    s.py("b"), s.py("del b")
    assert s.py("_") == "[]"
    for i in range(4):
        s.py(f"{i + 10}")
    assert s.py("gc.collect(); w() is None") == "True"


@pytest.mark.parametrize("python", pythons()[:2])
def test_stop_on_each_python(lane, python, tmp_path):
    """Also of a cell that catches everything; for a handler that does, see test_cancel_stops_a_running_handler."""
    body = "open('begun', 'w').close()\nwhile True:\n    try:\n        time.sleep(0.01)\n        x = 1\n    except BaseException: pass"
    s = lane([{"python": "import time\ny = 5"}, {"python": body}, "never"], python=python)
    s.wire.send("user", text="go")
    s.wait_for((tmp_path / "begun").exists, 20)
    s.wire.send("stop")
    stopped(s)
    assert s.messages[-1]["content"] == "[stopped by the user]" and s.py("y") == "5"
    s.wait_for(lambda: s.py("me.jobs['c1'].running") == "False")  # it has really ended
