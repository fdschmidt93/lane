"""A real session process, driven as the supervisor would."""

import shutil

import pytest
from conftest import pythons
from test_supervisor import Ui, start, texts, until  # noqa: F401


@pytest.mark.parametrize("python", pythons()[:2])
def test_everything_basic_on_each_python(lane, python):
    s = lane(python=python)
    assert s.py("x = 41\nx + 1") == "42"
    assert s.py("print('a'); x") == "a\n41"
    assert "ZeroDivisionError: division by zero" in s.py("def f(): return 1/0\nf()")
    s.py("lib = me.folder / 'lib/tools.py'\nwrite(lib, 'def hi(): return \"one\"\\n')")
    assert s.py("import tools\ntools.hi()") == "'one'"
    assert "tools now has the new hi" in s.py("edit(lib, 'one', 'two')")
    assert s.py("tools.hi()") == "'two'"
    s.py(
        """seen = []\ndef done(e): seen.append(e.code)\nloop.on("job.exit", done)\nbg(bash, "exit 3", name="t").wait().ok"""
    )
    s.wait_for(lambda: s.py("seen") == "[3]", 3)
    assert (
        s.py(
            "import typing\nfrom lane.live import agents\nclass T(typing.TypedDict): a: int\nagents.schema(T)['required']"
        )
        == "['a']"
    )
    t = s.py('import sys\npat = "q"\nbash(t"echo {pat}") if sys.version_info >= (3, 14) else 0')
    assert t == "q" or """Pass values as arguments: bash('rg "$1"', pat)""" in t


def test_turn_with_tools(lane):
    s = lane(
        [
            {"think": "hm", "python": "a = 1\na"},
            [{"think": "hm", "bash": "cd /tmp; export V=7; echo hi"}, {"bash": "pwd; echo $V; false"}],
            "failed: 2 of 9 tests",
        ]
    )
    s.turn("go")
    roles = [m["role"] for m in s.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool", "tool", "assistant"]
    assert "tracker" in s.messages[0]["content"]  # the MCP server
    assert [m["content"] for m in s.messages if m["role"] == "tool"] == ["1", "hi", "/tmp\n7\n[exit 1]"]
    assert all(m["reasoning_content"] == "hm" for m in s.messages if m.get("tool_calls"))
    final = [b for b in s.blocks.values() if b["kind"] == "text"][-1]
    assert final["md"] == s.messages[-1]["content"] == "failed: 2 of 9 tests"
    assert [m for m in s.sent if m["op"] == "status"][-1]["status"] == "idle"  # whatever it says


@pytest.mark.skipif(not shutil.which("setsid"), reason="no setsid")
def test_what_a_stopped_function_starts_to_clean_up_is_left_alone(lane, tmp_path):
    """A process with a session of its own begins in ours, for a moment."""
    s = lane()
    s.py("""
import subprocess, time
def work():
    try: subprocess.run(["sleep", "60"])
    finally:
        for i in range(20): subprocess.Popen(["setsid", "sh", "-c", f"sleep 0.3; touch cleaned{i}"])
job = bg(work)
time.sleep(0.3)
job.stop()
""")
    s.wait_for(lambda: len(list(tmp_path.glob("cleaned*"))) == 20, 6)


def test_a_message_during_a_turn_is_one_of_its_own(lane):
    s = lane([{"python": "bash('until [ -e go ]; do sleep .05; done'); 'slept'"}, "ok"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.requests)
    s.wire.send("user", text="also this")
    s.wait_for(lambda: s.py("from lane.live import attention; len(attention.inbox)") == "1")
    (s.tmp / "go").touch()
    s.wait_for(lambda: any(m["role"] == "assistant" and m["content"] == "ok" for m in s.messages))
    # not at the end of the output: there DeepSeek once took it for something that the command had printed, and ignored it
    assert [(m["role"], m["content"]) for m in s.messages[-3:-1]] == [
        ("tool", "'slept'"),
        ("user", "also this"),
    ]


def test_patch_hook_override(lane):
    s = lane([{"python": "1"}, "a", {"bash": "rm -rf x"}, "b", "c", "d"])
    s.py(
        """with open(me.copy_of("turn"), "a") as f: n = f.write("\\nwas = view\\ndef view(*a, **k): return was(*a, **k) + '!'\\n")"""
    )
    s.turn("go")
    assert [m["content"] for m in s.messages if m["role"] == "tool"] == ["1!"]
    s.py("""me.copy_of("turn").unlink()""")
    s.py("""write(me.folder / "plugins/guard.py", '''from lane.api import Block, hook\n
@hook("tool.call")\ndef guard(call):\n    if "rm -rf" in call["args"].get("script", ""): raise Block("no deleting")\n''')""")
    s.turn("go")
    assert [m["content"] for m in s.messages if m["role"] == "tool"][
        -1
    ] == "[blocked: no deleting (guard at .lane/s/main/plugins/guard.py:5)]"
    s.py(
        """with open(me.copy_of("attention"), "a") as f: n = f.write("\\nold = fetch\\ndef fetch(later=False): return [{**x, 'text': 'MINE'} for x in old(later)]\\n")"""
    )
    s.turn("go")
    assert s.messages[-2]["content"] == "MINE"
    s.py("""me.copy_of("attention").unlink()""")
    s.turn("plain")
    assert s.messages[-2]["content"] == "plain"


def test_project_module_follows_edits(lane, tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    (tmp_path / "src/app/__init__.py").write_text("")
    (tmp_path / "src/app/core.py").write_text("def f(): return 1\nclass K:\n    def g(self): return 1\n")
    s = lane()
    assert s.py("from app.core import f, K\nk = K()\nf(), k.g()") == "(1, 1)"
    assert "app.core now has the new" in s.run(
        "bash", "sed -i.old 's/return 1/return 2/' src/app/core.py; touch -t 203801010000 src/app/core.py"
    )
    assert s.py("f(), k.g()") == "(2, 2)"
    out = s.run("bash", "echo 'def f(: x' >> src/app/core.py")
    assert "stays active" in out and "SyntaxError" in out and s.py("f()") == "2"


async def test_a_copy_has_the_hooks_of_cells_but_not_those_taken_back(start):  # noqa: F811
    guard = "@hook('shell')\ndef {0}(script):\n    if '{0}' in script: raise Block('not today')\n".format
    sup = await start(
        {
            "main": [
                {"python": "from lane.api import Block, hook, hooks\n" + guard("push")},
                {"python": guard("pull")},
                {"python": "hooks.drop(lambda h: h['do'] is push)"},
                {"python": "agent('one', name='kid', fork=True).wait(9)"},
                "end",
            ],
            "kid": [{"python": "print(bash('echo push'))"}, {"python": "print(bash('echo pull'))"}, "ok"],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "end" in texts(s))
    outs = [b["output"] for b in sup.sessions["kid"].blocks.values() if b["kind"] == "tool"]
    assert outs[-2].strip() == "push" and "not today" in outs[-1]


def test_calls_that_are_written_wrong(lane, tmp_path):
    call = lambda i, name, arguments: {"id": str(i), "name": name, "arguments": arguments}
    calls = [
        call(1, "python", '{"code": "1'),
        call(2, "nope", "{}"),
        call(3, "bash", '{"cmd": "ls"}'),
        call(4, "bash", '{"script": "touch ran", "wait": "soon"}'),
        call(5, "python", '{"code": "5", "wait": "9"}'),
        call(6, "python", '{"code": "x = 1\nprint(x + 41)"}'),  # a line break as it is
    ]
    s = lane([{"message": {"role": "assistant", "content": "", "tool_calls": calls}, "finish": "tool_calls"}])
    s.turn("go")
    a, b, c, d, e, f = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "not valid JSON" in a and "no tool 'nope'" in b and "wrong arguments" in c
    assert "could not convert" in d and not (tmp_path / "ran").exists() and (e, f) == ("5", "42")


def test_failed_model_call_ends_the_turn_cleanly(lane):
    s = lane()
    s.handlers["model"] = lambda m: {"error": "no key"}
    s.turn("go")
    assert [b["text"] for b in s.blocks.values() if "no key" in b.get("text", "")]
    assert not [b for b in s.blocks.values() if b.get("state") == "running"]
    del s.handlers["model"]
    s.script[:] = ["fine"]
    s.turn("again")
    assert s.messages[-1]["content"] == "fine"


def test_plugins_good_broken_and_edited(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    d.mkdir(parents=True)
    hi = "from lane.api import command\n@command('hi')\ndef hi(args): return f'{0} {{args}}'\n".format
    (d / "good.py").write_text(hi("hello"))
    (d / "bad.py").write_text("1/0\n"), (d / "quits.py").write_text("import sys\nsys.exit(0)\n")
    s = lane(["x"])
    s.wire.send("command", line="/hi you")
    s.wait_for(lambda: any(b.get("text") == "hello you" for b in s.blocks.values()))
    s.turn("go")
    assert all(f"{x}.py not loaded" in s.messages[1]["content"] for x in ("bad", "quits"))
    (d / "good.py").write_text(hi("bye") + "from lane.api import notify\nnotify('loaded')\n")
    s.wire.send("ping")  # it is noticed also while the agent rests
    s.wait_for(lambda: any(m["op"] == "notify" for m in s.sent))


def test_hooks_and_rules_can_be_taken_out_as_from_any_list(lane):
    s = lane()
    s.py("log = []")
    for off in ("clear()", "pop()", "remove(x[-1])", "__delitem__(-1)"):
        s.py(
            "from lane.api import hook, hooks, on\n@hook('shell')\ndef f(script): return 'echo hooked'\n@on('mine')\ndef g(e): log.append(1)"
        )
        assert s.py("bash('echo hi')") == "hooked"
        s.py(f"for x in (hooks, loop.rules): x.{off}\nloop.emit('mine')")
        assert s.py("bash('echo hi')") == "hi", off
    s.py("loop.on('end', lambda e: log.append('end')); loop.emit('end')")
    s.wait_for(lambda: s.py("log") == "['end']")
    s.py(
        "@hook('shell')\ndef a(script): return 'echo a'\n@hook('shell')\ndef b(script): return 'echo b'"
    )  # and by a file that loads
    s.py("write('.lane/lib/off.py', 'from lane.api import hooks\\nhooks.pop(), hooks.pop()\\n')\nimport off")
    assert s.py("bash('echo hi')") == "hi"
