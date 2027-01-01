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
    text = "log = []\ncount = 0\ndef f():\n    global count\n    count += 1\nlimit = 5\nclass C:\n    n = 0\n    def f(self): return 1\n"
    m = lib.new(text)
    m.f(), m.log.append("x")
    m.C.n, c = 5, m.C()
    new = text.replace("+= 1", "+= 10").replace("limit = 5", "limit = 7").replace("return 1", "return 2")
    assert lib.edit(m, new) == ["C", "f", "limit"]
    m.f()
    assert (m.log, m.count, m.limit, m.C.n, c.f()) == (["x"], 11, 7, 5, 2)
    assert lib.edit(m, "# a comment\n" + new) == []


def test_what_depends_on_a_change_runs_again(lib):
    calls = "K = 1\ndef h(): return K\ndef f(): return h()\nx = f()\n"
    for text, old, new, got in [
        ("def base(): return 1\nx = base()\ny = x + 1\n", "return 1", "return 5", {"x": 5, "y": 6}),
        (calls, "K = 1", "K = 2", {"x": 2}),
        (calls, "return K", "return K * 10", {"x": 10}),
        ("x = 1\ny = x\nx = 2\n", "y = x", "y = x + 1", {"x": 2, "y": 2}),  # not the x below it
        ("parts = []\nparts.append('a')\n", "'a'", "'b'", {"parts": ["b"]}),
        ("parts = []\nparts.append('a')\n", "parts.append('a')\n", "", {"parts": []}),
        ("n = 0\nn += 1\n", "+= 1", "+= 2", {"n": 2}),
        ("import types\no = types.SimpleNamespace(n=1)\no.n += 1\nn = o.n\n", "+= 1", "+= 5", {"n": 6}),
        ("rows = {'a': 1}\nrows['a'] += 1\n", "+= 1", "+= 5", {"rows": {"a": 6}}),
    ]:
        m = lib.new("log = []\n" + text)
        m.log.append(1)
        lib.edit(m, "log = []\n" + text.replace(old, new))
        assert ({k: getattr(m, k) for k in got}, m.log) == (got, [1]), (text, new)


def test_failure_changes_nothing(lib):
    """Nor what a statement had put into a table or registered before the error."""
    closed = []
    sys.modules["liverules"].closed = closed
    c = lib.new("table = {'a': 1}\n")
    text = f"import liverules\nfrom {c.__name__} import table\ntools = {{}}\ndef tool(f):\n    tools[f.__name__] = f\n    return f\n@tool\ndef f(): return 'v1'\nliverules.add('a', f)\nn = 1\nclass C:\n    k = 1\n"
    m = lib.new(text)
    o = m.C()
    half = "table['b'], table['a'] = 1, 5\nliverules.add('b', f, lambda: liverules.closed.append('b'))\n@tool\ndef b(): pass\n1/0\n"
    for bad in "def f(: pass", text.replace("v1", "v2").replace("= 1\n", "= 2\n") + half:
        with pytest.raises((SyntaxError, ZeroDivisionError)):
            lib.edit(m, bad)
        assert (m.f(), m.tools["f"](), m.n, o.k, m.C.k) == ("v1", "v1", 1, 1, 1)
        assert (c.table, [*m.tools], [r["what"] for r in lib.rules]) == ({"a": 1}, ["f"], ["a"])
    assert closed == ["b"]
    lib.edit(m, text.replace("v1", "v3"))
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


def test_super_subclass_dataclass_property_static(lib):
    src = """
    import functools
    from dataclasses import dataclass
    def deco(f):
        @functools.wraps(f)
        def w(*a): return f(*a)
        return w
    class Z:
        def f(self): return ["z{v}"]
    class B(Z):
        @deco
        def f(self): return super().f() + ["b{v}"]
        @property
        def p(self): return "p{v}"
        @staticmethod
        def s(): return "s{v}"
        @classmethod
        def c(cls): return "c{v}"
        class Inner:
            def g(self): return "g{v}"
    class Child(B): pass
    @dataclass
    class D:
        x: int = 1
        {field}
    """
    m = lib.new(src.replace("{v}", "1").replace("{field}", ""))
    b, child, inner, d = m.B(), m.Child(), m.B.Inner(), m.D(4)
    lib.edit(m, src.replace("{v}", "2").replace("{field}", "y: str = 'new'"))
    for o in (b, child):
        assert (o.f(), o.p, o.s(), o.c()) == (["z2", "b2"], "p2", "s2", "c2")
    assert type(child).__mro__[:-1] == (m.Child, m.B, m.Z) and inner.g() == "g2"
    assert (d.x, d.y, d == m.D(4), repr(m.D(1, "z"))) == (4, "new", True, "D(x=1, y='z')")


def test_a_new_member_of_an_enum(lib):
    text = "import enum\nclass E(enum.Enum):\n    A = 1\n    B = 2\nclass N(enum.IntEnum):\n    A = 1\nTABLE = {E.A: 1}\ndef get(e=E.A): return TABLE[e]\n"
    new = text.replace("B = 2\n", "B = 3\n    C = 4\n").replace("IntEnum):\n", "IntEnum):\n    D = 2\n")
    m = lib.new(text)
    a, n = m.E.A, m.N.A
    with pytest.raises(ZeroDivisionError):
        lib.edit(m, new + "1 / 0\n")
    assert a is m.E.A and type(a) is m.E and m.get(a) == 1 and m.E.B.value == 2
    lib.edit(m, new)
    assert a is m.E.A is m.E(1) and type(a) is m.E and m.get(a) == m.get() == 1 and n is m.N.A
    assert [(e.name, e.value) for e in m.E] == [("A", 1), ("B", 3), ("C", 4)]


def test_line_numbers_after_moving(lib):
    text = "import functools\ndef deco(f):\n    @functools.wraps(f)\n    def w(): return f()\n    return w\ndef plain(f):\n    def w(): return f()\n    return w\ndef f():\n    return 1/0\nclass C:\n    def g(self):\n        return 1/0\n@deco\ndef h():\n    return 1/0\n@plain\ndef k():\n    return 1/0\n"
    m = lib.new(text)
    c = m.C()
    lib.edit(m, "x = 1\n\n\n" + text)
    for fn, line in ((m.f, 13), (c.g, 16), (m.h, 19), (m.k, 22)):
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


def test_future_annotations(lib):
    text = "from __future__ import annotations\ndef f(x: Nope): return 1\n"
    m = lib.new(text)
    lib.edit(m, text.replace("return 1", "return 2"))
    assert m.f(1) == 2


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
        f"import {n} as c\ntry:\n    from {n} import LIMIT, f, deco\nexcept ImportError:\n    LIMIT = 0\nx, y, z, kept = LIMIT + 1, c.LIMIT, f(), []\ndef get(): return LIMIT\ntop = [get()]\n@deco\ndef g(): return 0\n"
    )
    star = lib.new(f"from {n} import *\ndef f(): return 'own'\ndef get(): return LIMIT, f()\n")
    exec(f"from {n} import LIMIT, f as g", lib.main)
    lib.live.cell({}, f"from {n} import LIMIT, f as g")
    m.kept.append(1)
    lib.edit(c, "LIMIT = 7\ndef f(): return 2\ndef deco(f):\n    def w(): return ('d2', f())\n    return w\n")
    assert (m.x, m.y, m.z, m.get(), m.top, m.g(), m.kept) == (8, 7, 2, 7, [7], ("d2", 0), [])
    assert star.get() == (7, "own") and (lib.main["LIMIT"], lib.main["g"]()) == (7, 2)
    lib.edit(star, f"from {n} import *\ndef get(): return LIMIT, f()\n")
    assert star.get() == (7, 2)  # its own one is gone, so that of the other file counts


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


def test_a_copy_of_an_older_lane_lacks_nothing(lib, tmp_path):
    m = lib.new("def old(): return 1\ndef added(): return 2\n")
    user = lib.new(f"from {m.__name__} import added\n")
    (tmp_path / "copies").mkdir()
    own = tmp_path / "copies/x.py"
    own.write_text("def old(): return 'mine'\n")
    lib.live.move(m.__name__, str(own))
    assert not lib.live.sync()[1] and m.old() == "mine" and m.added() == user.added() == 2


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


def test_an_override_of_an_imported_name_stays(lib):
    c = lib.new("A, B = 1, 1\n")
    m = lib.new(f"from {c.__name__} import A, B\nA = 5\nB *= 10\n")
    lib.write("A, B, C = 2, 1, 0\n", c.__name__)
    assert not lib.live.sync()[1] and (m.A, m.B) == (5, 10)
    lib.write("A, B, C = 2, 3, 0\n", c.__name__)
    assert not lib.live.sync()[1] and (m.A, m.B) == (5, 30)


def test_files_that_use_each_other_come_to_an_end(lib):
    a, b = lib.write("X = 1\n"), lib.write("Y = 1\n")
    importlib.invalidate_caches()
    a, b = importlib.import_module(a), importlib.import_module(b)
    lib.write(f"import {b.__name__} as b\nX = [b.Y]\n", a.__name__)
    lib.write(f"import {a.__name__} as a\nY = [a.X]\n", b.__name__)
    assert not lib.live.sync()[1]
    lib.edit(a, f"import {b.__name__} as b\nX = [b.Y, 1]\n")


def test_wrappers_and_frozen_things_held_elsewhere_follow(lib):
    deco = "import functools\ndef deco(f):\n    @functools.wraps(f)\n    def w(): return ({n}, f())\n    return w\n"
    d = lib.new(deco.replace("{n}", "1"))
    text = f"import functools\nfrom dataclasses import dataclass\nfrom {d.__name__} import deco\n@deco\ndef f(): return {{n}}\n@functools.lru_cache\ndef g(): return {{n}}\n@dataclass(frozen=True, slots=True)\nclass D:\n    def g(self): return {{n}}\n"
    m = lib.new(text.replace("{n}", "1"))
    user = lib.new(f"from {m.__name__} import D, f, g\nclass E(D): pass\ne = E()\n")
    held, x = [m.f], m.D()
    assert user.f() == (1, 1) and user.g() == 1
    lib.edit(m, text.replace("{n}", "2"))
    assert held[0]() == user.f() == (1, 2) and user.g() == m.g() == x.g() == user.e.g() == 2
    lib.edit(d, deco.replace("{n}", "2"))
    assert held[0]() == user.f() == (2, 2)


# -- cells --------------------------------------------------------------------------------------------------


def test_another_thing_under_a_name_leaves_the_first(lib):
    """A cell or an edit gives a name to something else, which is no new version of what had it."""
    ns = lib.main
    exec(
        "def make(n):\n    class C: k = n\n    return C\nfs, cs = {'a': lambda: 1, 'b': lambda: 2}, [make(1), make(2)]\nf, C = fs['a'], cs[0]",
        ns,
    )
    before = dict(ns)
    exec("f, C = fs['b'], cs[1]", ns)
    lib.live.cell(before, "f, C = fs['b'], cs[1]")
    assert (ns["fs"]["a"](), ns["cs"][0].k, ns["f"](), ns["C"].k) == (1, 1, 2, 2)
    text = "def f(): return {n}\nclass C:\n    def f(self): return {n}\n"
    m = lib.new(text.replace("{n}", "1"))
    exec(text.replace("{n}", "'mine'") + "c = C()\n", ns)
    m.f, m.C = ns["f"], ns["C"]  # a cell patches the module
    lib.edit(m, text.replace("{n}", "2"))
    assert m.f() == m.C().f() == 2 and ns["f"]() == ns["c"].f() == "mine"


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


def test_a_library_that_is_a_link_is_followed(lib, tmp_path, tmp_path_factory):
    there = tmp_path_factory.mktemp("else") / "shared.py"
    there.write_text("x = 1\n")
    name = lib.write("")
    (tmp_path / f"{name}.py").unlink(), (tmp_path / f"{name}.py").symlink_to(there)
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
    """Another thread that changes data and registers something, and a file that loads for the first time."""
    text = "import sys, time, liverules\nrows, n = [], 0\ndef add():\n    global n\n    n += 1\n    rows.append(n)\ndef total(): return len(rows)\n"
    m, helper = lib.new(text), lib.write("import liverules\nliverules.add('helper')\n")
    bad, theirs = f"x = total()\nimport {helper}\nliverules.add('half')\ntime.sleep(0.1)\n1/0\n", []
    during(lib, m, text + bad, lambda: m.add() or theirs or theirs.append(lib.rules.add({"what": "theirs"})))
    assert m.n and m.rows == list(range(1, m.n + 1))
    assert sorted(r["what"] for r in lib.rules) == ["helper", "theirs"]
    lib.edit(m, text + "y = 1\n")
    assert len(lib.rules) == 2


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
        ("@tool\ndef a(): return 1", "@tool\ndef a(k=1): return 2"),
        ("@tool\ndef a(): return 1\n@tool\ndef b(): return 1", "@tool\ndef b(): return 1"),
        ("put('a')", "put('b')"),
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


# -- whose thing it is --------------------------------------------------------------------------------------


def test_objects_that_answer_every_question_with_an_error(lib):
    text = "class Cfg(dict):\n    def __getattr__(self, k): return self[k]\ncfg = Cfg(a={n})\n"
    m = lib.new(text.replace("{n}", "1"))
    lib.edit(m, text.replace("{n}", "2"))
    before = dict(lib.main, cfg=m.Cfg(a=1))
    lib.main["cfg"] = m.cfg
    lib.live.cell(before, "cfg = Cfg(a=2)")
    assert m.cfg.a == lib.main["cfg"].a == 2


def test_a_wrapped_function_of_the_same_name_follows(lib):
    text = "def f(): return {n}\norig = f\ndef f(): return ('w', orig())\n"
    m, ns = lib.new(text.replace("{n}", "1")), lib.main
    lib.edit(m, text.replace("{n}", "2"))
    assert m.f() == ("w", 2)
    exec("def f(): return 1", ns)
    before = dict(ns)
    exec("orig = f\ndef f(): return ('w', orig())", ns)
    lib.live.cell(before)
    assert ns["f"]() == ("w", 1)


# -- files that use each other ------------------------------------------------------------------------------


def test_a_change_reaches_a_file_that_was_broken_meanwhile(lib):
    a = lib.new("K = 1\n")
    text = f"from {a.__name__} import K\nx = K\ndef f(): return K\n"
    b = lib.new(text)
    lib.write("1/0\n", b.__name__), lib.live.sync()
    lib.edit(a, "K = 2\n")
    lib.edit(b, text)
    assert (b.x, b.f()) == (2, 2)


@pytest.mark.parametrize("away", [0, 2])
def test_a_library_becomes_a_package(lib, tmp_path, away):
    m = lib.new("def f(): return 1\nlog = []\n")
    n, _ = m.__name__, m.log.append(1)
    (tmp_path / f"{n}.py").unlink()
    for _ in range(away):  # steps between the two
        lib.live.sync()
    (tmp_path / n).mkdir()
    (tmp_path / n / "sub.py").write_text("def f(): return 2\n")
    (tmp_path / n / "__init__.py").write_text("from .sub import f\nlog = []\n")
    lib.live.sync()
    assert not lib.live.sync()[1] and importlib.import_module(n + ".sub").f() == m.f() == 2
    assert m.log == [1]
    (tmp_path / n / "__init__.py").write_text("X = 1\n")
    lib.live.sync()
    assert m.sub.f() == 2 and not hasattr(m, "f")


def test_a_module_whose_load_was_stopped_is_still_followed(lane, tmp_path):
    f = tmp_path / ".lane/lib/pxslow.py"
    f.parent.mkdir(parents=True)
    f.write_text("import time\nX = 1\n")
    slow = "import time\nopen('began', 'w').close()\nwhile True: time.sleep(0.01)\nX = 2\n"
    s = lane([{"python": f"open({str(f)!r}, 'w').write({slow!r})\n5"}])
    s.py("import pxslow")
    s.wire.send("user", text="go")
    s.wait_for((tmp_path / "began").exists)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 14)
    s.wait_for(lambda: s.py("pxslow.X") == "1")  # the stop may hit this cell, too
    f.write_text("X = 7\n")
    assert s.py("pxslow.X").endswith("7")


UPDATE = """
import json
from pathlib import Path
from lane.ui import api, app
ui, n = Path(app.__file__).parent, len(api.commands)
for name in ("defaults", "agents", "history", "settings", "mcp"):
    api.live.import_file(f"lane.ui.{name}", str(ui / f"{name}.py"))
n = len(api.commands)
def edit(name, old, new):
    f = ui / name
    assert old in f.read_text()
    f.write_text(f.read_text().replace(old, new, 1))
edit("choices.py", "def safe(", "def brand_new(text):\\n    return text\\n\\n\\ndef safe(")
edit("curves.py", "from .choices import cut, safe", "from .choices import brand_new, cut, safe")
edit("defaults.py", '@command("new"', '@command("newer"')
done, failed = api.live.sync()
from lane.ui import curves
names = [c["name"] for c in api.commands]
print(json.dumps([sorted(done), [str(e) for e in failed.values()], curves.brand_new(1), len(names) - n, names.count("new"), names.count("newer")]))
"""


def test_an_update_of_lanes_own_files_while_it_runs(tmp_path):
    src = Path(live_module.__file__).parents[2]
    shutil.copytree(src, tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    r = subprocess.run(
        [sys.executable, "-c", UPDATE],
        env={**os.environ, "PYTHONPATH": str(tmp_path / "src")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert not r.returncode, r.stderr
    done, *rest = json.loads(r.stdout)
    assert rest == [[], 1, 0, 0, 1] and {"lane.ui.choices", "lane.ui.curves", "lane.ui.defaults"} <= {*done}
