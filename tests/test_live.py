"""The live loader on real modules."""

import importlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import traceback
from pathlib import Path

import pytest

from lane.core import live as live_module
from lane.core.live import Live, Registry

N = [0]


@pytest.fixture
def lib(tmp_path):
    live = Live({"__name__": "__main__"})
    live.add_root(tmp_path, own=True)
    rules = Registry(live)
    made = []

    class Lib:
        main = live.main

        def write(self, source, name=None):
            if name is None:
                N[0] += 1
                name = f"livemod{N[0]}"
            (tmp_path / f"{name}.py").write_text(textwrap.dedent(source))
            made.append(name)
            return name

        def new(self, source, name=None):
            name = self.write(source, name)
            importlib.invalidate_caches()
            return importlib.import_module(name)

        def edit(self, module, source):
            self.write(source, module.__name__)
            live.stamps[module.__name__] = None
            done, failed = live.sync()
            if failed:
                raise failed[module.__name__]
            return done.get(module.__name__, [])

    lib = Lib()
    lib.live, lib.rules = live, rules
    sys.modules["liverules"] = type(sys)("liverules")
    sys.modules["liverules"].add = lambda what, do=None, close=None: rules.add(
        {"what": what, "do": do, "close": close}
    )
    yield lib
    sys.path.remove(str(tmp_path.resolve()))
    for m in made:
        sys.modules.pop(m, None)


def test_references_everywhere_follow(lib):
    m = lib.new("def f(x, k=1): return ('v1', k)\nclass T:\n    def m(self): return 'v1'\n")
    other = lib.new(f"from {m.__name__} import f, T\ntable = {{'f': f}}\n")
    held, table, t, bound = m.f, [m.f], m.T(), m.T().m
    lib.main["g"] = m.f
    lib.edit(
        m,
        "def f(x, k=2): return ('v2', k)\nclass T:\n    title = 'new'\n    def m(self): return 'v2'\n    def more(self): return 1\n",
    )
    for f in (held, table[0], other.f, other.table["f"], lib.main["g"], m.f):
        assert f(0) == ("v2", 2)
    assert (t.m(), t.title, t.more(), bound()) == ("v2", "new", 1, "v2")
    assert isinstance(t, m.T) and isinstance(m.T(), type(t)) and other.T is m.T


def test_data_is_kept_and_only_changes_run(lib):
    m = lib.new("log = []\ncount = 0\ndef f():\n    global count\n    count += 1\nlimit = 5\n")
    m.f(), m.log.append("x")
    assert lib.edit(m, "log = []\ncount = 0\ndef f():\n    global count\n    count += 10\nlimit = 7\n") == [
        "f",
        "limit",
    ]
    m.f()
    assert (m.log, m.count, m.limit) == (["x"], 11, 7)
    assert (
        lib.edit(
            m, "# a comment\nlog = []\ncount = 0\ndef f():\n    global count\n    count += 10\nlimit = 7\n"
        )
        == []
    )


def test_dependents_run_too(lib):
    m = lib.new("def base(): return 1\nx = base()\ny = x + 1\nparts = []\nparts.append('a')\nn = 0\nn += 1\n")
    lib.edit(m, "def base(): return 5\nx = base()\ny = x + 1\nparts = []\nparts.append('b')\nn = 0\nn += 2\n")
    assert (m.x, m.y, m.parts, m.n) == (5, 6, ["b"], 2)
    lib.edit(m, "def base(): return 5\nx = base()\ny = x + 1\nparts = []\nn = 0\nn += 2\n")
    assert m.parts == []


def test_failure_changes_nothing(lib):
    closed = []
    sys.modules["liverules"].closed = closed
    m = lib.new("import liverules\ndef f(): return 'v1'\nliverules.add('a', f)\nn = 1\nclass C:\n    k = 1\n")
    c = m.C()
    for bad in (
        "def f(: pass",
        "import liverules\ndef f(): return 'v2'\nliverules.add('b', f, lambda: liverules.closed.append('b'))\nn = 2\nclass C:\n    k = 2\n1/0\n",
    ):
        with pytest.raises((SyntaxError, ZeroDivisionError)):
            lib.edit(m, bad)
        assert (m.f(), m.n, c.k, m.C.k) == ("v1", 1, 1, 1)
        assert [r["what"] for r in lib.rules] == ["a"]
    assert closed == ["b"]
    lib.edit(m, "import liverules\ndef f(): return 'v3'\nliverules.add('a', f)\nn = 1\nclass C:\n    k = 1\n")
    assert m.f() == "v3" and len(lib.rules) == 1


def test_a_stop_while_lane_loads_is_no_mistake_of_a_file(lib, monkeypatch):
    """Esc in the wrong moment: nobody hears of an error, and the edit counts with the next step."""
    from lane.core.loop import Stop

    one, two = lib.new("def f(): return 1\n"), lib.new("def g(): return 1\n")
    for m, name in ((one, "f"), (two, "g")):
        lib.write(f"def {name}(): return 2\n", m.__name__)
        lib.live.stamps[m.__name__] = None
    parse = live_module.ast.parse

    def stopped(source, *args, **kw):
        if "def g" in str(source):
            raise Stop
        return parse(source, *args, **kw)

    monkeypatch.setattr(live_module.ast, "parse", stopped)
    with pytest.raises(Stop):
        lib.live.sync()
    monkeypatch.undo()
    assert lib.live.sync() == ({one.__name__: ["f"], two.__name__: ["g"]}, {}) and not lib.live.errors
    assert (one.f(), two.g()) == (2, 2)


def test_registrations_follow_their_statement(lib):
    closed = []
    sys.modules["liverules"].closed = closed
    src = "import liverules as r\ndef f(): return 1\nr.add('a', f, lambda: r.closed.append('a'))\nr.add('b', f, lambda: r.closed.append('b'))\n"
    m = lib.new(src)
    lib.edit(m, src.replace("return 1", "return 2"))
    assert [x["what"] for x in lib.rules] == ["a", "b"] and closed == ["a", "b"]
    lib.edit(m, src.replace("return 1", "return 2").replace("r.add('b'", "0 and r.add('b'"))
    assert [x["what"] for x in lib.rules] == ["a"]
    assert lib.rules[0]["do"]() == 2


def test_removed_names_disappear(lib):
    m = lib.new("import os\ndef gone(): pass\nleft = 1\nif True:\n    def inner(): pass\n")
    lib.edit(m, "left = 1\n")
    assert not hasattr(m, "gone") and not hasattr(m, "os") and not hasattr(m, "inner") and m.left == 1


def test_super_subclass_dataclass_property_static(lib):
    src = """
    from dataclasses import dataclass
    class A:
        def f(self): return ["a{v}"]
    class B(A):
        def f(self): return super().f() + ["b{v}"]
        @property
        def p(self): return "p{v}"
        @staticmethod
        def s(): return "s{v}"
        @classmethod
        def c(cls): return "c{v}"
    class Child(B): pass
    @dataclass
    class D:
        x: int = 1
        {field}
    """
    m = lib.new(src.replace("{v}", "1").replace("{field}", ""))
    b, child, d = m.B(), m.Child(), m.D(4)
    lib.edit(m, src.replace("{v}", "2").replace("{field}", "y: str = 'new'"))
    for o in (b, child):
        assert (o.f(), o.p, o.s(), o.c()) == (["a2", "b2"], "p2", "s2", "c2")
    assert (d.x, d.y, d == m.D(4), repr(m.D(1, "z"))) == (4, "new", True, "D(x=1, y='z')")


def test_slots_and_enum_fall_back_to_a_swap(lib):
    m = lib.new(
        "import enum\nclass S:\n    __slots__ = ('a',)\n    def f(self): return 1\nclass E(enum.Enum):\n    X = 1\n"
    )
    s = m.S()
    s.a = 3
    lib.main["E"] = m.E
    lib.edit(
        m,
        "import enum\nclass S:\n    __slots__ = ('a',)\n    def f(self): return 2\nclass E(enum.Enum):\n    X = 1\n    Y = 2\n",
    )
    assert (s.f(), s.a, lib.main["E"].Y.value) == (2, 3, 2)


def test_a_new_member_of_an_enum(lib):
    text = "import enum\nclass E(enum.Enum):\n    A = 1\nTABLE = {E.A: 1}\ndef get(e=E.A): return TABLE[e]\n"
    m = lib.new(text)
    held = m.E.A
    with pytest.raises(ZeroDivisionError):
        lib.edit(m, text.replace("A = 1\n", "A = 1\n    B = 2\n") + "1 / 0\n")
    assert held is m.E.A and type(held) is m.E and m.get(held) == 1
    lib.edit(m, text.replace("A = 1\n", "A = 1\n    B = 2\n"))
    assert held is m.E.A and type(held) is m.E and m.get(held) == m.get() == 1 and m.E.B.value == 2


def test_decorated_and_closures(lib):
    src = "import functools\ndef deco(f):\n    @functools.wraps(f)\n    def w(*a): return ('w', f(*a))\n    return w\n@deco\ndef f(): return {n}\n@functools.lru_cache\ndef g(): return {n}\n"
    m = lib.new(src.format(n=1))
    copy = lib.new(f"from {m.__name__} import f, g\n")
    assert copy.f() == ("w", 1) and copy.g() == 1
    lib.edit(m, src.format(n=2))
    assert m.f() == ("w", 2) and m.g() == 2 and copy.f() == ("w", 2) and copy.g() == 2


def test_line_numbers_after_moving(lib):
    m = lib.new("def f():\n    return 1/0\nclass C:\n    def g(self):\n        return 1/0\n")
    c = m.C()
    lib.edit(m, "x = 1\n\n\ndef f():\n    return 1/0\nclass C:\n    def g(self):\n        return 1/0\n")
    for fn, line in ((m.f, 5), (c.g, 8)):
        with pytest.raises(ZeroDivisionError) as e:
            fn()
        last = traceback.extract_tb(e.value.__traceback__)[-1]
        assert (last.lineno, last.line) == (line, "return 1/0")


def test_move_to_a_private_copy_and_back(lib, tmp_path):
    m = lib.new("def f(): return 'shared'\nkept = []\n")
    m.kept.append(1)
    (tmp_path / "own").mkdir()
    own = tmp_path / "own" / "copy.py"
    own.write_text("def f(): return 'mine'\nkept = []\n")
    lib.live.move(m.__name__, str(own))
    lib.live.sync()
    assert (m.f(), m.kept) == ("mine", [1])
    own.write_text("def f(): return 'mine 2'\nkept = []\n")
    lib.live.sync()
    assert m.f() == "mine 2"
    lib.live.move(m.__name__, None)
    lib.live.sync()
    assert (m.f(), m.kept) == ("shared", [1])
    own.write_text("def f(:")
    lib.live.move(m.__name__, str(own))
    assert m.__name__ in lib.live.sync()[1] and m.f() == "shared"


def test_cells_keep_identity(lib):
    ns = lib.main
    exec("class T:\n    def f(self): return 1\ndef h(): return 1\nt = T()\nheld = [h]", ns)
    before = dict(ns)
    exec("class T:\n    extra = 5\n    def f(self): return 2\ndef h(): return 2", ns)
    lib.live.cell(before)
    assert (ns["t"].f(), ns["t"].extra) == (2, 5)
    assert (ns["held"][0](), ns["h"]()) == (1, 2)  # a function as in any Python


def test_future_annotations_and_docstring(lib):
    m = lib.new('"""doc one"""\nfrom __future__ import annotations\ndef f(x: Nope): return 1\n')
    assert m.__doc__ == "doc one" and m.f(1) == 1
    lib.edit(m, '"""doc two"""\nfrom __future__ import annotations\ndef f(x: Nope): return 2\n')
    assert m.__doc__ == "doc two" and m.f(1) == 2


def test_packages_and_relative_imports(lib, tmp_path):
    N[0] += 1
    p = tmp_path / f"livepkg{N[0]}"
    p.mkdir()
    (p / "__init__.py").write_text("from .a import f\n")
    (p / "a.py").write_text("from . import b\ndef f(): return b.g() + 1\n")
    (p / "b.py").write_text("def g(): return 1\n")
    importlib.invalidate_caches()
    pkg = importlib.import_module(p.name)
    assert pkg.f() == 2
    (p / "a.py").write_text("from . import b\ndef f(): return b.g() + 100\n")
    (p / "b.py").write_text("def g(): return 7\n")
    done, failed = lib.live.sync()
    assert not failed and pkg.f() == 107


# -- what depends on a change ------------------------------------------------------------------------------


def test_files_that_import_from_a_changed_one_follow(lib):
    c = lib.new("LIMIT = 5\ndef f(): return 1\ndef deco(f):\n    def w(): return ('d1', f())\n    return w\n")
    n = c.__name__
    m = lib.new(
        f"import {n} as c\nfrom {n} import LIMIT, f, deco\nx, y, z, kept = LIMIT + 1, c.LIMIT, f(), []\ndef get(): return LIMIT\ntop = [get()]\n@deco\ndef g(): return 0\n"
    )
    star = lib.new(f"from {n} import *\ndef f(): return 'own'\ndef get(): return LIMIT, f()\n")
    exec(f"from {n} import LIMIT, f as g", lib.main)
    lib.live.cell({}, f"from {n} import LIMIT, f as g")
    m.kept.append(1)
    lib.edit(c, "LIMIT = 7\ndef f(): return 2\ndef deco(f):\n    def w(): return ('d2', f())\n    return w\n")
    assert (m.x, m.y, m.z, m.get(), m.top, m.g(), m.kept) == (8, 7, 2, 7, [7], ("d2", 0), [])
    assert star.get() == (7, "own") and (lib.main["LIMIT"], lib.main["g"]()) == (7, 2)


def test_an_edit_of_a_helper_leaves_the_data_of_other_files(lib):
    c = lib.new(
        "def f(): return 1\nclass Store:\n    def __init__(self): self.d = []\n    def n(self): return f()\n"
    )
    m = lib.new(f"from {c.__name__} import f, Store\nstore, table, log = Store(), {{'f': f}}, []\n")
    held = (m.store, m.table)
    lib.edit(
        c,
        "def f(): return 2\nclass Store:\n    def __init__(self): self.d = []\n    def n(self): return f() + 1\n",
    )
    assert (m.store, m.table) == held and m.store.n() == 3 and m.table["f"]() == 2


def test_what_a_decorator_of_another_file_made_follows_where_it_is_held(lib):
    d = lib.new("def deco(f):\n    def w(): return f()\n    return w\n")
    text = f"from {d.__name__} import deco\n@deco\ndef f(): return 1\n"
    m = lib.new(text)
    held = m.f
    lib.edit(m, text.replace("return 1", "return 2"))
    lib.edit(d, "def deco(f):\n    def w(): return f() * 10\n    return w\n")
    assert held() == 20


def test_a_copy_of_an_older_lane_lacks_nothing(lib, tmp_path):
    m = lib.new("def old(): return 1\ndef added(): return 2\n")
    user = lib.new(f"from {m.__name__} import added\n")
    (tmp_path / "copies").mkdir()
    own = tmp_path / "copies/x.py"
    own.write_text("def old(): return 'mine'\n")
    lib.live.move(m.__name__, str(own))
    assert not lib.live.sync()[1] and m.old() == "mine" and m.added() == user.added() == 2


def test_what_uses_a_change_through_a_function_runs_again(lib):
    m = lib.new("K = 1\ndef h(): return K\ndef f(): return h()\nx = f()\nlog = []\n")
    m.log.append(1)
    lib.edit(m, "K = 2\ndef h(): return K\ndef f(): return h()\nx = f()\nlog = []\n")
    assert m.x == 2 and m.log == [1]
    lib.edit(m, "K = 2\ndef h(): return K * 10\ndef f(): return h()\nx = f()\nlog = []\n")
    assert m.x == 20 and m.log == [1]


def test_what_is_deleted_is_missed_at_once(lib):
    c = lib.new("def f(): return 1\ndef g(): return 1\n")
    user = lib.new(f"from {c.__name__} import f\n")
    exec(f"from {c.__name__} import f", lib.main)
    lib.live.cell({}, f"from {c.__name__} import f")
    lib.write("def g(): return 1\n", c.__name__)
    done, failed = lib.live.sync()
    assert (
        done == {c.__name__: ["f"]}
        and "cannot import name 'f'" in str(failed[user.__name__])
        and "f" not in lib.main
    )
    assert user.f() == 1  # the last version that loaded stays
    m = lib.new("def f(): return 1\nx = f()\n")
    with pytest.raises(NameError):
        lib.edit(m, "x = f()\n")
    assert m.f() == m.x == 1
    lib.write("def f(): return 3\ndef g(): return 1\n", c.__name__)
    assert not lib.live.sync()[1] and user.f() == lib.main["f"]() == 3


def test_an_override_that_is_deleted_shows_the_imported_one_again(lib):
    c = lib.new("def f(): return 'theirs'\n")
    m = lib.new(f"from {c.__name__} import *\ndef f(): return 'mine'\n")
    lib.edit(m, f"from {c.__name__} import *\n")
    assert m.f() == "theirs"


def test_an_override_of_an_imported_name_stays(lib):
    c = lib.new("A, B = 1, 1\n")
    m = lib.new(f"from {c.__name__} import A, B\nA = 5\nB *= 10\n")
    lib.write("A, B, C = 2, 1, 0\n", c.__name__)
    assert not lib.live.sync()[1] and (m.A, m.B) == (5, 10)
    lib.write("A, B, C = 2, 3, 0\n", c.__name__)
    assert not lib.live.sync()[1] and (m.A, m.B) == (5, 30)


def test_order_counts(lib):
    m = lib.new("x = 1\ny = x\nx = 2\n")
    lib.edit(m, "x = 1\ny = x + 1\nx = 2\n")
    assert (m.x, m.y) == (2, 2)


def test_files_that_use_each_other_come_to_an_end(lib):
    a, b = lib.write("X = 1\n"), lib.write("Y = 1\n")
    importlib.invalidate_caches()
    a, b = importlib.import_module(a), importlib.import_module(b)
    lib.write(f"import {b.__name__} as b\nX = [b.Y]\n", a.__name__)
    lib.write(f"import {a.__name__} as a\nY = [a.X]\n", b.__name__)
    assert not lib.live.sync()[1]
    lib.edit(a, f"import {b.__name__} as b\nX = [b.Y, 1]\n")


def test_a_failed_edit_takes_back_what_it_did_to_data(lib):
    c = lib.new("table = {'a': 1}\n")
    text = f"from {c.__name__} import table\ntools = {{}}\ndef tool(f):\n    tools[f.__name__] = f\n    return f\n@tool\ndef a(): return 1\n"
    m = lib.new(text)
    with pytest.raises(ZeroDivisionError):
        lib.edit(
            m,
            text.replace("return 1", "return 2")
            + "table['b'], table['a'] = 1, 5\n@tool\ndef b(): return 1\n1/0\n",
        )
    assert c.table == {"a": 1} and list(m.tools) == ["a"] and m.tools["a"]() == 1


def test_a_table_filled_by_a_decorator_has_the_same_things_as_the_module(lib):
    text = "tools = {}\ndef tool(f):\n    tools[f.__name__] = f\n    return f\n@tool\ndef a(): return 1\n@tool\nclass C:\n    n = 0\n    def f(self): return 1\n"
    m = lib.new(text)
    m.C.n, c = 5, m.C()
    lib.edit(m, text.replace("return 1", "return 2"))
    assert m.tools["a"] is m.a and m.tools["C"] is m.C and (m.a(), c.f(), m.C.n) == (2, 2, 5)


def test_wrappers_and_frozen_things_held_elsewhere_follow(lib):
    text = "from dataclasses import dataclass\ndef deco(f):\n    def w(): return f()\n    return w\n@deco\ndef f(): return {n}\n@dataclass(frozen=True, slots=True)\nclass D:\n    def g(self): return {n}\n"
    m = lib.new(text.replace("{n}", "1"))
    sub = lib.new(f"from {m.__name__} import D\nclass E(D): pass\ne = E()\n")
    held, d = [m.f], m.D()
    lib.edit(m, text.replace("{n}", "2"))
    assert held[0]() == d.g() == sub.e.g() == 2


# -- cells --------------------------------------------------------------------------------------------------


def test_a_cell_that_picks_another_thing_leaves_the_first(lib):
    ns = lib.main
    exec(
        "def make(n):\n    class C: k = n\n    return C\nfs, cs = {'a': lambda: 1, 'b': lambda: 2}, [make(1), make(2)]\nf, C = fs['a'], cs[0]",
        ns,
    )
    before = dict(ns)
    exec("f, C = fs['b'], cs[1]", ns)
    lib.live.cell(before, "f, C = fs['b'], cs[1]")
    assert (ns["fs"]["a"](), ns["cs"][0].k, ns["f"](), ns["C"].k) == (1, 1, 2, 2)


# -- files --------------------------------------------------------------------------------------------------


def test_two_saves_within_one_tick_of_the_clock(lib, monkeypatch):
    m = lib.new("x = 1\n")
    stamp = lib.live._stamp(m.__file__)
    monkeypatch.setattr(
        lib.live, "_stamp", lambda path: stamp
    )  # a clock with ticks of 4 ms, as Linux had until 6.13
    lib.live.stamps[m.__name__] = stamp
    lib.write("x = 2\n", m.__name__)
    assert lib.live.sync()[0] and m.x == 2
    lib.write("x = (\n", m.__name__)
    assert lib.live.sync()[1] and not lib.live.sync()[1]  # told once


def test_a_file_that_is_empty_for_a_moment_loses_nothing(lib):
    m = lib.new("log = []\n")
    m.log.append(1)
    lib.write("", m.__name__)
    assert lib.live.sync() == ({}, {})
    lib.write("log = []\nx = 1\n", m.__name__)
    lib.live.sync()
    assert m.log == [1] and m.x == 1


def test_a_deleted_file_is_told_once_and_its_hooks_end_until_it_is_back(lib, tmp_path):
    text = "import liverules\nliverules.add('a')\nlog = []\ndef f(): return 1\n"
    m, hooked = lib.new("x = 1\n"), lib.new(text)
    hooked.log.append(1)
    for x in (m, hooked):
        (tmp_path / f"{x.__name__}.py").unlink()
    lib.live.sync()  # it may be just being replaced
    assert list(lib.live.sync()[1]) == [m.__name__] and not lib.rules
    assert lib.live.sync() == ({}, {}) and m.x == 1
    lib.write(text, hooked.__name__)
    assert not lib.live.sync()[1] and len(lib.rules) == 1 and hooked.log == []  # all of it runs again
    lib.edit(hooked, text.replace("return 1", "return 2"))
    assert hooked.f() == 2 and len(lib.rules) == 1


def test_libraries_come_last_on_the_path(lib, tmp_path):
    assert sys.path[-1] == str(tmp_path.resolve())


def test_reload_and_a_second_import_leave_nothing_twice(lib):
    text = "import liverules\nn = []\ndef f(): return {n}\nliverules.add('a', lambda: 1)\n"
    m = lib.new(text.replace("{n}", "1"))
    held = m.f
    m.n.append(1)
    lib.write(text.replace("{n}", "2"), m.__name__)
    importlib.reload(m)
    assert held() == 2 and held is m.f and m.n == [] and len(lib.rules) == 1 and lib.live.sync() == ({}, {})
    del sys.modules[m.__name__]
    assert importlib.import_module(m.__name__) is not m and len(lib.rules) == 1


def test_a_library_that_is_a_link_is_followed(lib, tmp_path_factory):
    there = tmp_path_factory.mktemp("else") / "shared.py"
    there.write_text("x = 1\n")
    name = lib.write("")
    path = __import__("pathlib").Path(sys.path[-1]) / f"{name}.py"
    path.unlink(), path.symlink_to(there)
    importlib.invalidate_caches()
    m = importlib.import_module(name)
    there.write_text("x = 22\n")
    assert not lib.live.sync()[1] and m.x == 22


# -- while a file is loaded ---------------------------------------------------------------------------------


def during(lib, m, text, do):
    """Save the text and call do() again and again while it is loaded in another thread; returns the errors of do()."""
    lib.write(text, m.__name__)
    t, errors = threading.Thread(target=lib.live.sync), []
    t.start()
    while t.is_alive():
        try:
            do()
        except Exception as e:
            errors.append(repr(e))
        time.sleep(0.002)
    return errors


@pytest.mark.parametrize("end", ["def f(): return 1\n", "1/0\n"])
def test_the_last_version_works_until_the_new_one_has_loaded(lib, end):
    m = lib.new(
        "import time, liverules\nliverules.add('a')\ntools = {}\ndef tool(f):\n    tools['f'] = f\n    return f\ndef g(): return 1\n@tool\ndef f(): return g()\n"
    )
    held = m.f
    text = "import time, liverules\nliverules.add('b')\ntools = {}\ntime.sleep(0.1)\n" + end
    assert not during(
        lib, m, text, lambda: (m.f(), held(), m.tools.get("f", held)(), 1 / (len(lib.rules.now()) == 1))
    )
    failed = "0" in end
    assert (
        [r["what"] for r in lib.rules] == ["a" if failed else "b"]
        and hasattr(m, "g") == failed
        and list(m.tools) == ["f"] * failed
    )


def test_a_failed_edit_leaves_what_others_did_meanwhile(lib):
    text = "import sys, time\nrows, n = [], 0\ndef add():\n    global n\n    n += 1\n    rows.append(n)\ndef total(): return len(rows)\n"
    m = lib.new(text)
    during(lib, m, text + "x = 'numpy' in sys.modules, total()\ntime.sleep(0.1)\n1/0\n", m.add)
    assert m.n > 5 and m.rows == list(range(1, m.n + 1))


# -- tables -------------------------------------------------------------------------------------------------

TABLES = """
import collections
tools, table, seen, on = [], {}, set(), collections.defaultdict(list)
def tool(f):
    tools.append(f)
    return f
def put(k, v=1): table[k] = v
def when(e):
    def deco(f):
        table.setdefault(e, []).append(f), on[e].append(f), seen.add(f)
        return f
    return deco
class App:
    def __init__(self): self.r = {}
    def route(self, p):
        def deco(f):
            assert p not in self.r, "twice"
            self.r[p] = f
            return f
        return deco
app = App()
"""


@pytest.mark.parametrize(
    "old, new",
    [
        ("@tool\ndef a(): return 1", "@tool\ndef a(): return 2"),
        ("@tool\ndef a(): return 1", "@tool\ndef a(k=1): return 2"),
        ("@tool\ndef a(): return 1\n@tool\ndef b(): return 1", "@tool\ndef b(): return 1"),
        ("put('a')", "put('b')"),
        ("put('a')\ntable['c'] = 1", "put('a')"),
        ("for x in 'ab': table[x] = 1", "for x in 'a': table[x] = 1"),
        (
            "@when('x')\ndef a(): return 1\n@when('x')\ndef b(): return 1",
            "@when('y')\ndef a(): return 1\n@when('x')\ndef b(): return 2",
        ),
        ("@app.route('/')\ndef a(): return 1", "@app.route('/')\ndef a(): return 2"),
    ],
)
def test_tables_hold_what_a_new_process_would_put_there(lib, old, new):
    def look(m):
        show = lambda x: (
            (x.__name__, x()) if callable(x) else [show(y) for y in x] if isinstance(x, list) else x
        )
        maps = [{k: show(v) for k, v in d.items() if v != []} for d in (m.table, m.on, m.app.r)]
        return maps, show(m.tools), {show(x) for x in m.seen}, [x is getattr(m, x.__name__) for x in m.tools]

    m = lib.new(TABLES + old)
    app = m.app
    lib.edit(m, TABLES + new)
    assert look(m) == look(lib.new(TABLES + new)) and m.app is app
    with pytest.raises(ZeroDivisionError):
        lib.edit(m, TABLES + old + "\nput('z')\n1/0")
    assert look(m) == look(lib.new(TABLES + new))


def test_what_was_added_while_it_ran_stays_in_the_tables(lib):
    text = "rows, on = [], {}\ndef load(): rows.extend([1, 2])\ndef hear(e, f): on.setdefault(e, []).append(f)\nload()\nhear('x', 'mine')\n"
    m = lib.new(text)
    rows = m.rows
    m.rows.append(1), m.hear("x", "theirs")
    lib.edit(m, text.replace("[1, 2]", "[3]").replace("'mine'", "'new'"))
    assert m.rows is rows and rows == [1, 3] and m.on == {"x": ["theirs", "new"]}


def test_a_new_body_does_not_need_its_decorator_again(lib):
    d = lib.new(
        "class App:\n    used = False\n    def route(self, f):\n        assert not self.used\n        f.mark, self.f = 'x', f\n        return f\n"
    )
    text = f"from {d.__name__} import App\napp = App()\n@app.route\ndef f(): return 1\n"
    m = lib.new(text)
    m.app.used = True  # such as Flask after its first request
    lib.edit(m, text.replace("return 1", "return 1/0"))
    with pytest.raises(ZeroDivisionError) as e:
        m.app.f()
    assert m.app.f is m.f and m.f.mark == "x" and traceback.extract_tb(e.value.__traceback__)[-1].lineno == 4
    with pytest.raises(AssertionError):
        lib.edit(m, text.replace("f()", "f(x)"))


# -- whose thing it is --------------------------------------------------------------------------------------


def test_objects_that_answer_every_question_with_an_error(lib):
    text = "class Cfg(dict):\n    def __getattr__(self, k): return self[k]\ncfg = Cfg(a={n})\n"
    m = lib.new(text.replace("{n}", "1"))
    lib.edit(m, text.replace("{n}", "2"))
    before = dict(lib.main, cfg=m.Cfg(a=1))
    lib.main["cfg"] = m.cfg
    lib.live.cell(before, "cfg = Cfg(a=2)")
    assert m.cfg.a == lib.main["cfg"].a == 2


def test_what_a_cell_put_into_a_module_stays_its_own(lib):
    text = "def f(): return {n}\nclass C:\n    def f(self): return {n}\n"
    m = lib.new(text.replace("{n}", "1"))
    exec(text.replace("{n}", "'mine'") + "c = C()\n", lib.main)
    m.f, m.C = lib.main["f"], lib.main["C"]
    lib.edit(m, text.replace("{n}", "2"))
    assert m.f() == m.C().f() == 2 and lib.main["f"]() == lib.main["c"].f() == "mine"


def test_a_wrapped_function_of_the_same_name_follows(lib):
    text = "def f(): return {n}\norig = f\ndef f(): return ('w', orig())\n"
    m = lib.new(text.replace("{n}", "1"))
    lib.edit(m, text.replace("{n}", "2"))
    assert m.f() == ("w", 2)


# -- files that use each other ------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["def (\n", "1/0\n"])
def test_a_change_reaches_a_file_that_was_broken_meanwhile(lib, bad):
    a = lib.new("K = 1\n")
    text = f"from {a.__name__} import K\nx = K\ndef f(): return K\n"
    b = lib.new(text)
    lib.write(bad, b.__name__), lib.live.sync()
    lib.edit(a, "K = 2\n")
    lib.edit(b, text)
    assert (b.x, b.f()) == (2, 2)


@pytest.mark.parametrize(
    "text", ["try:\n    from A import K\nexcept ImportError:\n    K = 0\n", "if True:\n    from A import K\n"]
)
def test_an_import_in_a_block_follows(lib, text):
    a = lib.new("K = 1\n")
    b = lib.new(text.replace("A", a.__name__) + "x = K\n")
    lib.edit(a, "K = 2\n")
    assert b.x == 2


def test_a_library_becomes_a_package(lib, tmp_path):
    m = lib.new("def f(): return 1\nlog = []\n")
    n, _ = m.__name__, m.log.append(1)
    (tmp_path / f"{n}.py").unlink(), (tmp_path / n).mkdir()
    (
        (tmp_path / n / "__init__.py").write_text("from .sub import f\nlog = []\n"),
        (tmp_path / n / "sub.py").write_text("def f(): return 2\n"),
    )
    lib.live.sync()
    assert not lib.live.sync()[1] and importlib.import_module(n + ".sub").f() == m.f() == 2 and m.log == [1]
    (tmp_path / n / "__init__.py").write_text("X = 1\n")
    lib.live.sync()
    assert m.sub.f() == 2 and not hasattr(m, "f")


def test_a_file_that_was_only_touched_is_not_loaded(lib, monkeypatch):
    m = lib.new("x = 1\n")
    os.utime(m.__file__)
    monkeypatch.setattr(lib.live, "load", None)
    assert lib.live.sync() == ({}, {})


OWN = """
import json, os, sys
from pathlib import Path
from lane.core import code, live as core
if sys.argv[1] == "tracked":
    core.LANE = "/nonexistent"
from lane.ui import api, app
for name in ("defaults", "agents", "history", "settings", "mcp"):
    api.live.import_file(f"lane.ui.{name}", str(Path(app.__file__).parent / f"{name}.py"))
"""


def own_files(tmp_path, how, code):
    """Run `code` in a process that has loaded a copy of lane's interface."""
    src = Path(live_module.__file__).parents[2]
    if not (tmp_path / "src").exists():
        shutil.copytree(src, tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    r = subprocess.run(
        [sys.executable, "-c", OWN + code, how],
        env={**os.environ, "PYTHONPATH": str(tmp_path / "src")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert not r.returncode, r.stderr
    return json.loads(r.stdout)


@pytest.mark.parametrize("extra", ["", "\n!true", "\n%time 1"])
def test_an_import_in_a_cell_with_magics_follows(lane, tmp_path, extra):
    (tmp_path / "pxhq.py").write_text("LIMIT = 1\n")
    s = lane()
    s.py("from pxhq import LIMIT" + extra)
    (tmp_path / "pxhq.py").write_text("LIMIT = 22\n")
    assert s.py("LIMIT").endswith("22")


@pytest.mark.parametrize("folder", ["", ".lane/lib/"])
def test_a_module_whose_load_was_stopped_is_still_followed(lane, tmp_path, folder):
    f = tmp_path / f"{folder}pxslow.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("import time\nX = 1\n")
    s = lane(
        [
            {
                "python": f"open({str(f)!r}, 'w').write('import time\\nopen(\"began\", \"w\").close()\\nwhile True: time.sleep(0.01)\\nX = 2\\n')\n5"
            }
        ]
    )
    s.py("import pxslow")
    s.wire.send("user", text="go")
    s.wait_for((tmp_path / "began").exists)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 14)
    s.wait_for(lambda: s.py("pxslow.X") == "1")  # the stop may hit this cell, too
    assert "Stop" in s.py("import lane.live.state as st; st.live.errors")
    f.write_text("X = 7\n")
    assert s.py("pxslow.X").endswith("7")


def test_lanes_own_files_need_no_tracking_when_they_are_loaded(tmp_path):
    """They register things, whose line is known, but fill no tables of others."""
    code = """
kinds = [api.renderers, api.keys, api.panels, api.docks, api.commands, api.styles, api.watchers, api.timers]
there = {n: code.Unit(u.source, u.path) for n, u in api.live.units.items()}
src = lambda x: [x["src"][0], (there[x["src"][0]].at(x["src"][1]) if isinstance(x["src"][1], int) else x["src"][1])]
others = [n for n, e in api.live.effects.items() for backs in e.values() if backs]
print(json.dumps([[[src(x) for x in r] for r in kinds], sorted(there), others]))
"""
    plain, tracked = own_files(tmp_path, "plain", code), own_files(tmp_path, "tracked", code)
    assert plain[:2] == tracked[:2] and sum(map(len, plain[0])) > 30 and tracked[2] == []


def test_an_update_of_lanes_own_files_while_it_runs(tmp_path):
    out = own_files(
        tmp_path,
        "plain",
        """
ui, n = Path(app.__file__).parent, len(api.commands)
def edit(name, old, new):
    f = ui / name
    assert old in f.read_text()
    f.write_text(f.read_text().replace(old, new, 1))
edit("choices.py", "def safe(text: object) -> str:", "def brand_new(text):\\n    return text\\n\\n\\ndef safe(text: object) -> str:")
edit("curves.py", "from .choices import cut, safe", "from .choices import brand_new, cut, safe")
edit("defaults.py", '@command("new"', '@command("newer"')
done, failed = api.live.sync()
from lane.ui import curves
names = [c["name"] for c in api.commands]
print(json.dumps([sorted(done), [str(e) for e in failed.values()], curves.brand_new(1), len(api.commands) - n, names.count("new"), names.count("newer")]))
""",
    )
    assert out[1:] == [[], 1, 0, 0, 1] and {"lane.ui.choices", "lane.ui.curves", "lane.ui.defaults"} <= set(
        out[0]
    )


def test_a_value_in_an_object_is_added_to(lib):
    m = lib.new(
        "import types\nconf = types.SimpleNamespace(n=1)\nconf.n += 1\nrows = {'a': 1}\nrows['a'] += 1\n"
    )
    lib.edit(
        m, "import types\nconf = types.SimpleNamespace(n=1)\nconf.n += 5\nrows = {'a': 1}\nrows['a'] += 5\n"
    )
    assert (m.conf.n, m.rows) == (6, {"a": 6})
