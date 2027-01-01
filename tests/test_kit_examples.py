"""The examples in kit.py are what the agent learns from: they must run."""

import ast
import functools
import inspect
import re
import sys
from pathlib import Path

import lane as lane_package

KIT = (Path(lane_package.__file__).parent / "live/kit.py").read_text()


def examples():
    """{name: code under "Examples:"} from the docstrings, also from those behind `me = …` and `loop = …`."""
    out, last = {}, None
    for n in ast.parse(KIT).body:
        text = (
            ast.get_docstring(n)
            if isinstance(n, ast.FunctionDef)
            else inspect.cleandoc(n.value.value)
            if last and isinstance(n, ast.Expr)
            else ""
        )
        if "Examples:\n" in text:
            out[n.name if isinstance(n, ast.FunctionDef) else last] = inspect.cleandoc(
                "\n" + text.partition("Examples:\n")[2]
            )
        last = n.targets[0].id if isinstance(n, ast.Assign) else None
    return out


def of(file, cls):
    """The code under "Examples:" of a class of lane."""
    tree = ast.parse((Path(lane_package.__file__).parent / file).read_text())
    return inspect.cleandoc(
        "\n"
        + ast.get_docstring(next(n for n in tree.body if getattr(n, "name", "") == cls)).partition(
            "Examples:\n"
        )[2]
    )


def test_the_examples_run(lane, tmp_path):
    e = examples()
    assert {"bash", "edit", "agent", "show", "loop"} <= {*e}
    tests = "import sys\nsys.path.insert(0, 'src')\nimport a\n\ndef test_five(): assert a.retries == 5\n\ndef test_three(): assert a.retries == 3\n\ndef test_no(): assert 0\n"
    for f, text in {
        "tests/test_a.py": tests,
        "src/a.py": "import os\nretries = 3\n\n\ndef old():\n    return load_all(x)\n\n\ndef load(x):\n    return 30\n",
        "src/b.py": "load_all(y)\n",
        "results.json": '[{"a": 1}]',
        "log.jsonl": '{"step": 1, "loss": 2.0, "eval_loss": 3.0, "run": "r"}\n' * 3,
    }.items():
        (tmp_path / f).parent.mkdir(exist_ok=True)
        (tmp_path / f).write_text(text)
    s = lane()
    run = lambda name, *change: s.py(functools.reduce(lambda text, c: text.replace(*c), change, e[name]))
    out = run("bash", ("pytest -q", f"{sys.executable} -B -m pytest -q"))
    assert out.startswith("{'tests/test_a.py::test_no': 'assert 0'}\n{'tests/test_a.py::test_three'}"), (
        out
    )  # five is repaired, three is new
    (tmp_path / "src/a.py").write_text(
        (tmp_path / "src/a.py").read_text().replace("retries = 5", "retries = 3")
    )
    assert "Error" not in (out := run("edit")), out
    a = (tmp_path / "src/a.py").read_text()
    assert (
        "retries = 5" in a
        and "def new(" in a
        and "load(x, every=True)" in a
        and (tmp_path / "src/b.py").read_text() == "load(y, every=True)\n"
    )
    assert "Error" not in (
        out := run(
            "show", ("show(rows); ", "show([{'a': 1}]); "), ("show(fig); ", ""), ('show("plot.png"); ', "")
        )
    ), out
    assert "Error" not in (
        out := s.py(of("live/me.py", "Me").replace("def load", "retries").replace(".run()", ""))
    ), out
    assert "Error" not in (out := s.py(of("core/loop.py", "Loop"))), out
    assert "Error" not in (
        out := run(
            "loop",
            ("python train.py", "echo CUDA; sleep 9"),
            ("nvidia-smi", "echo 80C"),
            ("1800", "0.2"),
            ("make test", "echo tested"),
        )
    ), out
    s.py("bg(bash, 'true', name='build')")
    s.wait_for(
        lambda: s.py("me.jobs['tests'].out") == "'tested\\n'" or "tested" in s.py("me.jobs['tests'].out"), 5
    )
    s.wait_for(
        lambda: (
            "CUDA\n80C" in str(s.messages)
            and "after half an hour" in str(s.messages)
            or "80C" in str(s.messages)
        ),
        5,
    )


def test_names_of_other_harnesses(lane, tmp_path):
    s = lane()
    s.py("write(file_path='x.txt', content='one\\n')")
    s.py("edit(file_path='x.txt', old_string='one', new_string='two')")
    assert (tmp_path / "x.txt").read_text() == "two\n"


def test_lines_mean_the_same_everywhere(lane, tmp_path):
    (tmp_path / "a.py").write_text("one\nhere\nthree\n")
    s = lane()
    assert "here" in (out := s.py("show('a.py:2')")) and "three" not in out
    assert "Error" not in s.py("edit('a.py:2', 'here', 'there')") + s.py("write('a.py:2', 'here')")
    assert "three" in (
        out := s.py("write('a.py', open('a.py').read().upper()); print(open('a.py').read().lower())")
    ), out


def test_the_prompt_names_only_what_there_is(lane, tmp_path):
    s = lane(["done"])
    prompt = s.py("from lane.live import prompt; print(prompt.build().split('```python')[0])")
    live = Path(lane_package.__file__).parent / "live"
    assert str(live / "README.md") in prompt
    prompt = (live / "README.md").read_text()
    named = sorted(
        {
            x
            for x in re.findall(r"(?<![/\w])(\w+)\.py\b", prompt)
            if (live / f"{x}.py").is_file() or x not in ("loop", "supervisor", "tests")
        }
    )
    assert named and all((live / f"{x}.py").is_file() for x in named), named
    assert all((live / x).is_file() for x in re.findall(r"(?<=read )\S+\.md", prompt))
    for x in {*named} - {"kit"}:  # a copy of each, with a change, and lane goes on
        out = s.py(
            f"p = me.copy_of({x!r})\nwith open(p, 'a') as f: n = f.write('MINE = 7')\nimport sys\nsys.modules['lane.live.{x}'].__dict__.get('MINE')"
        )
        out = (
            s.py(f"sys.modules['lane.live.{x}'].MINE") if "7" not in out else out
        )  # it counts from the next cell on
        assert out.endswith("7") and "Error" not in out, (x, out)
    assert s.py("print(bash('echo hi'))") == "hi"
    s.turn("go")
    assert s.messages[-1]["content"] == "done"


def test_the_prompt_shows_functions_without_their_code(lane, tmp_path):
    s = lane()
    s.py(
        """edit(me.folder / "kit.py", "me: Agent = Me()", '@property\\ndef mine(x: int) -> int:\\n    "Mine."\\n    return secret(x)\\n\\n\\ndef bare(y): return 1\\n\\n\\nme: Agent = Me()')"""
    )
    kit = s.py("from lane.live import prompt; print(prompt.build())")
    assert '@property\ndef mine(x: int) -> int:\n    "Mine."\n\n' in kit and "def bare(y)" in kit
    assert (
        "secret" not in kit
        and "import state" not in kit
        and all(f"def {x}(" in kit for x in ("bash", "bg", "edit", "write", "agent", "show", "wake"))
    )


def test_types_of_kit_are_there_for_your_own_functions(lane):
    s = lane()
    assert (
        "Error"
        not in (
            out := s.py(
                "def f(job: Job, e: Event, a: Agent, o: Output) -> None: ...\n[x for x in ('files', 'agents', 'jobs') if x in globals()]"
            )
        )
        and out == "[]"
    ), out
    assert "Job" not in s.py("print(me)")
