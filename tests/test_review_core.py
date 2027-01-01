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


def test_attributes_of_a_function_used_in_a_class_stay(lib):  # noqa: F811
    m = lib.new("def f(): pass\nf.seen = [1]\nclass K:\n    run = f\n    n = 1\n")
    lib.edit(m, "def f(): pass\nf.seen = [1]\nclass K:\n    run = f\n    n = 2\n")
    assert m.f.seen == [1] and m.K.n == 2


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
    lib.edit(
        m,
        "from posixpath import join as path\nimport json, re\nmade = [path('a', 'c')]\nd = json.loads('[]')\n",
    )
    assert m.made == ["a/c"]
    lib.edit(
        m,
        "from posixpath import join as path\nfrom posixpath import basename as path\nimport json, re\nmade = [path('a/c')]\nd = json.loads('[]')\n",
    )
    lib.edit(
        m,
        "from posixpath import join as path\nfrom posixpath import dirname as path\nimport json, re\nmade = [path('a/c')]\nd = json.loads('[]')\n",
    )
    assert m.made == ["a"]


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


def test_a_failed_first_import_leaves_no_registrations(lib, project):  # noqa: F811
    project.write("proj2", "import liverules\nliverules.add('half')\n1/0\n")
    with pytest.raises(ZeroDivisionError):
        import proj2  # noqa: F401
    assert list(project.rules) == []


def test_a_failed_edit_keeps_what_others_registered_meanwhile(lib):  # noqa: F811
    m = lib.new("import liverules\nliverules.add('mine')\nx = 1\n")
    helper = lib.write("import liverules\nliverules.add('helper')\n")
    __import__("importlib").invalidate_caches()
    with pytest.raises(ZeroDivisionError):
        lib.edit(
            m,
            f"import liverules\nliverules.add('mine')\nx = 1\nimport {helper}\nliverules.add('half')\n1/0\n",
        )
    assert [r["what"] for r in lib.rules] == ["mine", "helper"]


def test_names_never_vanish_while_an_edit_fails(lib):  # noqa: F811
    m = lib.new("x = 1\ndef f(): return x\n" + "".join(f"n{i} = {i}\n" for i in range(3000)))
    bad, stop = [], threading.Event()

    def reader():
        while not stop.is_set():
            try:
                m.f()
            except NameError as e:
                bad.append(e)

    was = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(30):
            with pytest.raises(ZeroDivisionError):
                lib.live.load(
                    m.__name__,
                    "x = 1\ndef f(): return x\n" + "".join(f"n{i} = {i}\n" for i in range(3000)) + "1/0\n",
                )
    finally:
        stop.set(), t.join(), sys.setswitchinterval(was)
    assert not bad


def test_two_threads_import_modules_that_need_each_others_lock(lib):  # noqa: F811
    b = lib.write("import time\ntime.sleep(0.3)\nx = 1\n")
    a = lib.write(f"import time\ntime.sleep(0.1)\nimport {b}\n")
    __import__("importlib").invalidate_caches()
    ts = [threading.Thread(target=__import__, args=(n,), daemon=True) for n in (b, a)]
    ts[1].start(), time.sleep(0.05), ts[0].start()
    [t.join(5) for t in ts]
    assert not any(t.is_alive() for t in ts)


def test_registrations_belong_to_the_thread_that_makes_them(lib):  # noqa: F811
    m = lib.new("import liverules\nx = 1\n")
    t = threading.Timer(0.1, lambda: lib.rules.add({"what": "theirs"}))
    t.start()
    lib.edit(m, "import liverules, time\ntime.sleep(0.3)\nx = 1\n")
    t.join()
    lib.edit(m, "import liverules, time\ntime.sleep(0.01)\nx = 1\n")
    assert [r["what"] for r in lib.rules] == ["theirs"]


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
    assert not failed and a.x == 2 and not lib.live.errors


def test_a_failed_file_is_tried_again_when_what_it_needs_arrives(lib):  # noqa: F811
    a, b = lib.new("x = 1\n"), lib.new("y = 1\n")
    with pytest.raises(ImportError):
        lib.edit(a, f"from {b.__name__} import new\nx = 2\n")
    lib.edit(b, "y = 1\ndef new(): return 1\n")
    assert a.x == 2 and not lib.live.errors


def test_the_standard_library_and_installed_packages_are_not_followed(project):
    live = Live({})
    top = os.path.dirname(
        os.path.dirname(os.path.realpath(os.__file__))
    )  # lane in a home folder that holds uv's Pythons
    live.add_root(top)
    assert live._root(os.__file__) is None and live._root(json.__file__) is None and live._root(f"{top}/x.py")


def test_loaded_files_cost_little_memory(project):
    import tracemalloc

    project.write(
        "proj3",
        "\n".join(
            f"def f{i}(a, b=1):\n    x = [a, b, {i}]\n    return {{'x': x, 'y': a + b * {i}}}\n"
            for i in range(3000)
        ),
    )
    tracemalloc.start()
    try:
        import proj3

        size = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert proj3.f1(1)["y"] == 2 and size < 8_000_000, size


# -- a real session -----------------------------------------------------------------------------------------


def stopped(s, timeout=8):
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), timeout)


def test_two_cells_can_await_at_once_and_stop_reaches_them(lane):
    s = lane(
        [
            {"python": "import asyncio\nawait asyncio.sleep(1.5); 'slow'", "wait": 0.2},
            {"python": "await asyncio.sleep(0.01); 'quick'"},
            "ok",
            "late",
            {"python": "import asyncio\nwhile True:\n    left = 1\n    await asyncio.sleep(30)"},
            "never",
        ]
    )
    s.turn("go")
    assert [m["content"] for m in s.messages if m["role"] == "tool"][1] == "'quick'"
    s.wait_for(lambda: s.messages[-1]["content"] == "late")
    assert "'slow'" in s.messages[-2]["content"]
    s.wire.send("user", text="go")
    s.wait_for(
        lambda: any("left = 1" in b["args"].get("code", "") for b in s.blocks.values() if b["kind"] == "tool")
    )
    time.sleep(0.4)
    t = time.time()
    s.wire.send("stop")
    stopped(s)
    assert (
        time.time() - t < 1.5
        and s.messages[-1]["content"] == "[stopped by the user]"
        and s.py("await asyncio.sleep(0); 5") == "5"
    )


def test_a_cell_always_ends(lane):
    s = lane()
    out = s.py(
        "class Bad(Exception):\n    def __str__(self): raise RuntimeError('no')\ntry: raise Bad()\nexcept Bad as e: raise ValueError('x') from e"
    )
    assert "ValueError: x" in out
    s.py("""def f():\n    try: raise Bad()\n    except Bad as e: raise ValueError('y') from e\nj = bg(f)""")
    time.sleep(0.3)
    assert s.py("j.running") == "False"


def test_a_plugin_that_exits_does_not_end_the_session(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    d.mkdir(parents=True)
    (d / "quits.py").write_text("import sys\nsys.exit(0)\n")
    s = lane(["x"])
    s.turn("go")
    assert "quits.py not loaded" in s.messages[1]["content"]


def test_the_supervisor_connection_is_not_inherited(lane):
    s = lane()
    n = s.py(
        "import os; n = [f for f in os.listdir('/proc/self/fd')]; len([1 for f in n if os.path.exists(f'/proc/self/fd/{f}') and int(f) > 2 and os.get_inheritable(int(f))])"
    )
    assert n == "0"


# -- shell ------------------------------------------------------------------------------------------------------


def test_the_folder_given_to_bash_is_used(lane, tmp_path):
    s = lane()
    s.run("bash", "cd /usr")
    assert s.py("print(bash('pwd', cwd='/tmp'), bash('pwd'))") == f"/tmp {tmp_path}"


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
    assert os.stat(s.dir / "env.sh").st_mode & 0o077 == 0


def test_environment_changes_in_python_and_unset_in_bash_both_count(lane, tmp_path):
    s = lane()
    s.py("import os; os.environ.update(A='1', B='1')")
    assert s.run("bash", "echo $A$B; unset B; export D=9") == "11"
    assert s.run("bash", "echo $A$B$D") == "19"
    s.py("os.environ['A'] = '2'; del os.environ['B']")
    assert s.run("bash", "echo $A$B$D; export A=3") == "29"
    assert s.run("bash", "echo $A$B$D") == "39"


def test_a_script_that_cannot_start_leaves_no_job(lane):
    s = lane()
    assert (
        "FileNotFoundError" in s.py("bash('true', cwd='/nope')")
        and s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]"
    )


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
    s = lane()
    peak = "import resource, os; resource.getrusage(resource.RUSAGE_SELF).ru_maxrss"
    s.py("import os; from lane.api import turn")
    before = int(s.py(peak))
    # a file with a hole: it is large to read, but takes no space on the disk
    out = s.py(
        "from lane.live import turn; j = bg(bash, 'echo first'); j.wait(); os.truncate(j.path, 200_000_000); open(j.path, 'a').write('\\nlast'); t = j.fresh(); print(len(t), turn.view(t.replace('\\0', '.'), j))",
        60,
    )
    assert (
        out.startswith("2000001 first") and out.endswith("last") and len(out) < 51_000 and "left out" in out
    )
    assert int(s.py(peak)) - before < 60_000


def test_output_split_in_the_middle_of_a_character(lane):
    s = lane()
    out = s.py(
        "import os\nopen('t', 'wb').write('é'.encode()[:1])\nj = bg(bash, 'true'); j.wait(); j.path = __import__('pathlib').Path('t'); j.done.clear()\na = j.fresh(); open('t', 'ab').write('é'.encode()[1:]); a, j.fresh()"
    )
    assert out == "('', 'é')"
    s.py(
        "import subprocess\nr = subprocess.run(['python3', '-c', 'import sys; sys.stdout.write(\"x\" + \"é\" * 200000)'])"
    )
    assert (
        s.py(
            "j = [x for x in me.jobs if x.name.startswith('c')][-2]; j.out.count('\\ufffd'), j.out.count('é')"
        )
        == "(0, 200000)"
    )


def test_writelines(lane):
    assert lane().py("import sys, difflib; sys.stdout.writelines(['a\\n', 'b\\n'])") == "a\nb"


def test_shown_values_are_not_kept_for_ever(lane):
    s = lane()
    s.py("import weakref, gc\nclass Big(list): pass\nb = Big(); w = weakref.ref(b)")
    s.py("b"), s.py("del b")
    assert s.py("_") == "[]"
    for i in range(4):
        s.py(f"{i + 10}")
    assert s.py("gc.collect(); w() is None") == "True"
    for i in range(6):
        s.py("'x' * 1000000")
    assert (
        int(s.py("sum(len(str(o)) for v in get_ipython().history_manager.outputs.values() for o in v)"))
        < 1000
    )


@pytest.mark.parametrize("python", pythons())
def test_stop_on_each_python(lane, python, tmp_path):
    """Also of a cell that catches everything; for a handler that does, see test_cancel_stops_a_running_handler."""
    body = "import time\ny = 5\nopen('begun', 'w').close()\nwhile True:\n    try:\n        time.sleep(0.01)\n        x = 1\n    except BaseException: pass"
    s = lane([{"python": body}, "never"], python=python)
    s.wire.send("user", text="go")
    s.wait_for((tmp_path / "begun").exists, 20)
    s.wire.send("stop")
    stopped(s)
    assert s.messages[-1]["content"] == "[stopped by the user]" and s.py("y") == "5"
    s.wait_for(lambda: s.py("me.jobs['c1'].running") == "False")  # it has really ended
