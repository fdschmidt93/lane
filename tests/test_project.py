"""Modules of a project follow their files as a whole: in place if only bodies changed, else loaded anew."""

import importlib
import sys
import textwrap

import pytest

from lane.core.live import Live


@pytest.fixture
def pro(tmp_path, monkeypatch):
    before = set(sys.modules)
    live = Live({"__name__": "__main__"})
    top = tmp_path / "work"
    top.mkdir()
    live.add_root(top)
    live.add_root(tmp_path / "lib", own=True)
    monkeypatch.syspath_prepend(str(top))

    class Pro:
        main, dir = live.main, top

        def write(self, **files):
            for name, text in files.items():
                f = (tmp_path if name.startswith("lib__") else top) / (
                    name.replace("__init__", "/@").replace("__", "/").replace("@", "__init__") + ".py"
                )
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(textwrap.dedent(text))
            importlib.invalidate_caches()

        def cell(self, code):
            was = dict(live.main)
            exec(textwrap.dedent(code), live.main)
            live.cell(was, textwrap.dedent(code))
            return live.main.get("_")

    pro = Pro()
    pro.live = live
    yield pro
    for n in set(sys.modules) - before:
        if n in live.units or n.startswith("px"):
            del sys.modules[n]


def change(pro, **files):
    pro.write(**files)
    return pro.live.sync()


NET = """
    class Net:
        def __init__(self): self.n = 1
        def forward(self, x):
            "Add."
            return x + self.n
"""


def test_a_new_body_goes_in_place(pro):
    pro.write(pxnet=NET)
    pro.cell("import pxnet\nfrom pxnet import Net\nnet = Net(); net.n = 5; run = net.forward; kind = Net")
    done, failed = change(
        pro,
        pxnet="# one line more\n"
        + textwrap.dedent(NET)
        .replace("x + self.n", "sum(x * k for k in [self.n])")
        .replace("Add.", "Multiply."),
    )
    assert (done, failed) == ({"pxnet": ["Net"]}, {})
    pro.cell(
        "_ = net.forward(3), run(3), Net().forward(3), kind is Net is pxnet.Net, Net.forward.__doc__, Net.forward.__code__.co_firstlineno"
    )
    assert pro.main["_"] == (15, 15, 3, True, "Multiply.", 5)


def test_more_than_a_body_loads_the_package_anew(pro):
    pro.write(
        px__init__="",
        px__base="class Base: size = 1\nTABLE = {Base: 1}\n",
        px__use="from .base import Base, TABLE\nclass Sub(Base): pass\ndef look(): return TABLE[Base], Sub.size\n",
        pxother="import px.use as u\nSIZE = u.Sub.size\n",
        pxalone="data = []\n",
    )
    pro.cell(
        "import px.use, pxother, pxalone\nfrom px.use import Sub, look\nfrom pxother import SIZE\nold = Sub(); pxalone.data.append(1); n = 7"
    )
    done, failed = change(pro, px__base="class Base: size = 2\nTABLE = {Base: 2}\n")
    assert (
        not failed
        and set(done) == {"px", "pxother"}
        and [*done["px"], *done["pxother"]] == ["old"]
        and done["px"].files == 3
    )
    pro.cell(
        "_ = px.use.look(), look(), Sub().size, SIZE, pxother.SIZE, old.size, isinstance(old, Sub), pxalone.data, n"
    )
    assert pro.main["_"] == ((2, 2), (2, 2), 2, 2, 2, 1, False, [1], 7)


@pytest.mark.parametrize(
    ("text", "change", "got"),
    [
        ("def f(x): return x + 1\nT = [f(1)]\n", ("x + 1", "x + 2"), 3),
        ("def g(x): return x + 1\ndef f(x): return g(x)\nT = [f(1)]\n", ("x + 1", "x + 2"), 3),
        ("def g(x): return x + 1\nT = [*map(g, [1])]\n", ("x + 1", "x + 2"), 3),
        ("class A:\n    def __init__(self): self.x = 2\nclass B(A): pass\nT = [B().x]\n", ("= 2", "= 3"), 3),
        (
            "import functools\ndef g(): return 2\n@functools.lru_cache\ndef f(): return g()\nclass T:\n    def __class_getitem__(c, i): return f()\nf()\n",
            ("return 2", "return 3"),
            3,
        ),
        (
            "class M(type):\n    def __new__(m, n, b, d): return super().__new__(m, n, b, {**d, 'x': 2})\nclass A(metaclass=M): pass\nT = [A.x]\n",
            ("'x': 2", "'x': 3"),
            3,
        ),
        ("def f(x, y=1): return x + y\nT = [0]\n", ("y=1", "y=2"), 0),
        ("def f(x): return x + 1\ng = f\nT = [g(1)]\n", ("x + 1", "x + 2"), 3),
    ],
)
def test_what_ran_at_import_is_not_left_old(pro, text, change, got):
    pro.write(pxran=text)
    pro.cell("import pxran\npxran.T[0]")
    pro.write(pxran=text.replace(*change))
    done, failed = pro.live.sync()
    pro.cell("_ = pxran.T[0]")
    assert not failed and hasattr(done["pxran"], "files") and pro.main["_"] == got


def test_what_only_runs_as_a_script_does_not_count(pro):
    text = "def main(): return 1\nif __name__ == '__main__':\n    main()\n"
    pro.write(pxscript=text)
    pro.cell("import pxscript")
    assert (
        change(pro, pxscript=text.replace("return 1", "return 2")) == ({"pxscript": ["main"]}, {})
        and pro.main["pxscript"].main() == 2
    )


def test_if_it_fails_all_stays_as_it_was(pro):
    pro.write(px__init__="", px__a="X = 1\n", px__b="from .a import X\ndef get(): return X\n")
    pro.cell("import px.b, px.a")
    was = pro.main["px"]
    done, failed = change(pro, px__a="X = 2\n", px__b="from .a import X, Y\ndef get(): return X\n")
    assert not done and list(failed) == ["px"] and "Y" in str(failed["px"]) and pro.live.sync() == ({}, {})
    assert pro.main["px"] is was is sys.modules["px"] and was.b.get() == 1 and was.b is sys.modules["px.b"]
    done, failed = change(pro, px__a="X = 3\nY = 1\n")
    assert not failed and list(done) == ["px"] and pro.main["px"].b.get() == 3
    done, failed = change(pro, px__a="X = (\n")
    assert not done and list(failed) == ["px.a"] and pro.main["px"].b.get() == 3
    done, failed = change(pro, px__b="from .a import X\ndef get(): return -X\n")
    assert not done and "a.py" in str(failed["px"]) and pro.main["px"].b.get() == 3
    done, failed = change(pro, px__a="X = 5\n")
    assert not failed and pro.main["px"].b.get() == -5


def test_a_library_that_uses_the_project_follows(pro):
    pro.write(
        pxdata="SIZE = 1\nclass Row: pass\n",
        lib__pxtools="from pxdata import SIZE, Row\nimport pxdata\ncalls = []\ndef two(): return SIZE * 2, Row is pxdata.Row\n",
    )
    pro.cell("import pxtools\npxtools.calls.append(1)")
    done, failed = change(pro, pxdata="SIZE = 4\nclass Row: pass\n")
    assert not failed and pro.main["pxtools"].two() == (8, True) and pro.main["pxtools"].calls == [1]


def test_files_that_go_and_come(pro):
    pro.write(px__init__="from .one import f\n", px__one="def f(): return 1\n")
    pro.cell("import px")
    (pro.dir / "px/one.py").unlink()
    done, failed = change(pro, px__init__="from .two import f\n", px__two="def f(): return 2\n")
    assert not failed and pro.main["px"].f() == 2 and "px.one" not in sys.modules
    (pro.dir / "px/two.py").unlink()
    pro.live.sync()
    _, failed = pro.live.sync()
    assert isinstance(failed["px.two"], FileNotFoundError) and pro.main["px"].f() == 2


def test_two_edits_within_a_second_of_the_same_size(pro):
    pro.write(pxfast="X = 1\n")
    pro.cell("import pxfast")
    for i in range(2, 8):
        assert not change(pro, pxfast=f"X = {i}\n")[1] and pro.main["pxfast"].X == i


def test_an_edit_in_place_leaves_no_older_version_in_the_cache(pro):
    pro.write(px__init__="", px__a="X = 1\n", px__b="def f(): return 1\n")
    pro.cell("import px.a, px.b")
    change(pro, px__b="def f(): return 2\n")
    change(pro, px__a="X = 3\n")
    assert pro.main["px"].b.f() == 2


def test_the_same_function_in_two_files(pro):
    text = "def f(x): return x + 1\ndef g(x): return x\n"
    pro.write(pxone=text, pxtwo=text)
    pro.cell("import pxone, pxtwo")
    change(pro, pxone=text.replace("x + 1", "x + 2"), pxtwo=text.replace("return x\n", "return -x\n"))
    pro.cell("_ = pxone.f(1), pxone.g(1), pxtwo.f(1), pxtwo.g(1)")
    assert pro.main["_"] == (3, 1, 2, -1)


def test_a_function_imported_under_another_name(pro):
    pro.write(pxut="def f(): return 1\n", pxuse="from pxut import f as _f\nT = _f()\n")
    pro.cell("import pxuse")
    change(pro, pxut="def f(): return 2\n")
    assert pro.main["pxuse"].T == 2


def test_a_stop_at_any_time_leaves_the_module_followed(pro, monkeypatch):
    pro.write(pxstop="X = 1\n")
    pro.cell("import pxstop")
    with monkeypatch.context() as m:
        m.setattr(importlib, "invalidate_caches", lambda: 1 / 0)
        pro.live.stamps.clear()
        (pro.dir / "pxstop.py").write_text("X = 22\n")
        assert "ZeroDivisionError" in repr(pro.live.sync()[1])
    assert not change(pro, pxstop="X = 333\n")[1] and pro.main["pxstop"].X == 333


def test_modules_that_a_job_imports_during_a_sync(pro, monkeypatch):
    pro.write(pxone="X = 1\n", **{f"pxnew{i}": "" for i in range(9)})
    pro.cell("import pxone")
    whole, new = pro.live.whole, iter(range(9))
    monkeypatch.setattr(
        pro.live, "whole", lambda n: importlib.import_module(f"pxnew{next(new, 0)}") and whole(n)
    )
    assert not change(pro, pxone="X = 22\n")[1] and pro.main["pxone"].X == 22
