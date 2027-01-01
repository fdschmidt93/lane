"""A real session process, driven as the supervisor would."""

import shutil
import sys
import time

import pytest
from conftest import pythons


@pytest.mark.parametrize("python", pythons())
def test_everything_basic_on_each_python(lane, python, tmp_path):
    (tmp_path / "a file.txt").write_text('x "y" $HOME\nfoo\n')
    s = lane(python=python)
    assert s.py("x = 41\nx + 1") == "42"
    assert s.py("print('a'); x") == "a\n41"
    out = s.py("""j = bash('grep -F "$1" "$2" | sed "s/x/$3/"', '"y" $', "a file.txt", "z"); j.lines, j.ok""")
    assert out == """(['z "y" $HOME'], True)"""
    assert s.py("""bash('printf "%s," "$@"', *["a b", "c'd"])""") == "a b,c'd,"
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
            "finished",
        ]
    )
    s.turn("go")
    roles = [m["role"] for m in s.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool", "tool", "assistant"]
    assert [m["content"] for m in s.messages if m["role"] == "tool"] == ["1", "hi", "/tmp\n7\n[exit 1]"]
    assert all(m["reasoning_content"] == "hm" for m in s.messages if m.get("tool_calls"))
    final = [b for b in s.blocks.values() if b["kind"] == "text"][-1]
    assert final["md"] == s.messages[-1]["content"] == "finished"


def test_slow_call_goes_to_background_and_wakes(lane):
    s = lane([{"bash": "sleep 1; echo ready", "wait": 0.2}, "waiting", "got it"])
    s.turn("start")
    assert "in the background as" in s.messages[-2]["content"]
    s.wait_for(lambda: s.messages[-1]["content"] == "got it", 6)
    assert s.messages[-2]["role"] == "user" and "[shell b1 finished]\nready" in s.messages[-2]["content"]


def test_session_stays_usable_while_a_cell_runs(lane):
    s = lane(
        [{"python": "import time\nfor i in range(30): time.sleep(.1)", "wait": 0.2}, {"python": "1+1"}, "ok"]
    )
    t = time.time()
    s.turn("go")
    assert time.time() - t < 2.5 and s.messages[-2]["content"] == "2"


@pytest.mark.parametrize(
    "body",
    [
        "while True: pass",
        "while True:\n    try:\n        while True: pass\n    except BaseException: pass",
        "import time\nwhile True: time.sleep(.01)",
        "bash('sleep 60')",
    ],
)
def test_stop(lane, body):
    s = lane([{"python": "y = 5"}, {"python": body}, "never"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: any(b["kind"] == "tool" and b["args"]["code"] == body for b in s.blocks.values()))
    time.sleep(0.3)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 6)
    assert s.py("y") == "5" and s.messages[-1]["role"] == "tool"


def test_stop_kills_children(lane, tmp_path):
    s = lane([{"bash": "sleep 987654 & sleep 987654 & echo $! > pid; wait"}, "x"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: (tmp_path / "pid").exists())
    time.sleep(0.2)
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 6)
    pid = (tmp_path / "pid").read_text().strip()
    time.sleep(0.1)
    assert not __import__("os").path.exists(f"/proc/{pid}")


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
    s = lane([{"python": "import time; time.sleep(1); 'slept'"}, "ok"])
    s.wire.send("user", text="go")
    time.sleep(0.6)
    s.wire.send("user", text="also this")
    s.wait_for(lambda: any(m["role"] == "assistant" and m["content"] == "ok" for m in s.messages))
    # not at the end of the output: there DeepSeek once took it for something that the command had printed, and ignored it
    assert [(m["role"], m["content"]) for m in s.messages[-3:-1]] == [
        ("tool", "'slept'"),
        ("user", "also this"),
    ]


def test_timers_monitors_wake_and_repair(lane):
    s = lane(["one", "two", "three"])
    s.py("""loop.timer(0.2, lambda: wake("check the deploy"))""")
    s.wait_for(lambda: s.messages and s.messages[-1]["content"] == "one")
    assert s.messages[-2]["content"] == "[wake()] check the deploy"
    s.py("""bg(bash, "echo a; echo ERROR x; echo b").on_line("ERROR", wake)""")
    s.wait_for(lambda: any("ERROR x" in m["content"] for m in s.messages if m["role"] == "user"))
    s.py("""got = []\ndef tick(): got.append(len(got))\nloop.timer(0.1, tick, repeat=True)""")
    s.py("""def tick(): got.append("new")\nloop.timer(0.1, tick, repeat=True)""")
    time.sleep(0.4)
    assert s.py("got[-1], len(loop.timers)") == "('new', 1)"
    s.py("""def h(e): got.append(e.nope)\nloop.on("go", h)\nloop.emit("go", n=1)""")
    s.wait_for(lambda: "has no 'nope'" in s.py("len(loop.failed) and loop"), 3)
    assert "0 failed again" in s.py("""def h(e): fine = e.n\nloop.on("go", h)\nloop.retry()""")


def test_a_hanging_handler_holds_up_nobody_and_can_be_stopped(lane):
    s = lane()
    s.py("""got = []\ndef stuck(e):\n    while True:\n        try:\n            while True: pass\n        except BaseException: pass
loop.on("a", stuck); loop.on("b", lambda e: got.append(1))\nloop.emit("a"); loop.emit("b")""")
    s.wait_for(lambda: s.py("got") == "[1]", 6)
    s.py("loop.rules.drop(lambda r: r['on'] == 'a')")
    s.wait_for(
        lambda: (
            s.py("import threading; 'lane-handler' in [t.name for t in threading.enumerate()]") == "False"
        ),
        6,
    )


def test_patch_hook_override(lane):
    s = lane([{"python": "1"}, "a", {"bash": "rm -rf x"}, "b", "c", "d"])
    s.py("""edit(me.copy_of("turn"), "limit = limit or", "text = text + '!'\\n    limit = limit or")""")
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


def test_a_hook_that_was_taken_back_stays_away_after_a_restart(lane, tmp_path):
    s = lane()
    s.py(
        "from lane.live import hooks\n@hooks.hook('shell')\ndef guard(script):\n    if 'push' in script: raise hooks.Block('not today')"
    )
    assert "not today" in s.py("print(bash('echo push'))")
    s.py("hooks.hooks.drop(lambda h: h['do'] is guard)")
    s.close()
    s = lane(tmp=tmp_path)
    assert s.py("print(bash('echo push'))") == "push"


def test_restart_brings_back_jobs_and_no_definitions(lane, tmp_path):
    s = lane(
        [
            {"python": "import math\nv = 1\ndef f(): return math.pi"},
            {"bash": "sleep 1.5; echo late", "wait": 0.1, "name": "long"},
            "a",
        ]
    )
    s.turn("go")
    s.proc.kill()
    s.proc.wait()
    t = lane(["back"], tmp=tmp_path, restarted="test")
    assert [m["role"] for m in t.messages] == [] and "NameError" in t.py("f") and "NameError" in t.py("v")
    t.wait_for(lambda: any(m["role"] == "assistant" and m["content"] == "back" for m in t.messages), 6)
    assert "late" in t.messages[-2]["content"]


def test_output_limits_and_stray_output(lane):
    s = lane()
    out = s.py("print('\\n'.join(map(str, range(100000))))")
    assert len(out) < 51_000 and out.startswith("0\n") and out.endswith("99999") and "left out" in out
    out = s.py(
        "import subprocess\nsubprocess.run(['echo', 'direct'])"
    )  # it comes through a pipe, so perhaps after what the cell returns
    assert "direct" in out.replace("['echo', 'direct']", "") and "returncode=0" in out
    assert (
        s.py(
            "import threading\nt = threading.Thread(target=lambda: print('from thread')); t.start(); t.join()"
        )
        == "from thread"
    )


def test_bad_arguments_and_unknown_tool(lane):
    bad = {
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "1", "name": "python", "arguments": '{"code": "1'},
                {"id": "2", "name": "nope", "arguments": "{}"},
                {"id": "3", "name": "bash", "arguments": '{"cmd": "ls"}'},
            ],
        },
        "finish": "tool_calls",
    }
    s = lane([bad, "ok"])
    s.turn("go")
    a, b, c = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert "not valid JSON" in a and "no tool 'nope'" in b and "wrong arguments" in c


def test_failed_model_call_ends_the_turn_cleanly(lane):
    s = lane()
    s.handlers["model"] = lambda m: {"error": "no key"}
    s.turn("go")
    assert any("no key" in b.get("text", "") for b in s.blocks.values())
    del s.handlers["model"]
    s.script[:] = ["fine"]
    s.turn("again")
    assert s.messages[-1]["content"] == "fine"


def test_plugin_and_broken_plugin(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    d.mkdir(parents=True)
    (d / "good.py").write_text(
        "from lane.api import command\n@command('hi')\ndef hi(args): return f'hello {args}'\n"
    )
    (d / "bad.py").write_text("1/0\n")
    s = lane(["x"])
    s.wire.send("command", line="/hi you")
    s.wait_for(lambda: any(b.get("text") == "hello you" for b in s.blocks.values()))
    s.turn("go")
    assert "bad.py not loaded" in s.messages[1]["content"]


def test_start_is_quick_and_knows_the_mcp_servers(lane):
    t = time.time()
    s = lane(["ok"])
    assert time.time() - t < 3
    s.turn("go")
    assert "tracker" in s.messages[0]["content"]


def test_an_answer_that_begins_with_failed_still_ends_the_turn(lane):
    s = lane(["failed: 2 of 9 tests"])
    s.turn("go")
    assert [m for m in s.sent if m["op"] == "status"][-1]["status"] == "idle"


def test_edited_plugins_are_noticed_while_idle(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    d.mkdir(parents=True)
    (d / "one.py").write_text("__all__ = ['f']\ndef f(): return 'old'\n")
    s = lane()
    assert s.py("one.f()") == "'old'"
    (d / "one.py").write_text(
        "__all__ = ['f']\nfrom lane.api import notify\nnotify('loaded')\ndef f(): return 'new'\n"
    )
    s.wire.send("ping")
    s.wait_for(lambda: any(m["op"] == "notify" for m in s.sent))


def test_all_that_the_agent_made_can_be_listed(lane):
    """The list also stands in the notes when the conversation is shortened."""
    s = lane()
    s.handlers["agent.list"] = lambda m: {
        "agents": [
            {
                "name": "main",
                "context": 1,
                "window": 9,
                "usage": {"input": 0, "cached": 0, "written": 0, "output": 0, "cost": 0},
                "model": "a/b",
                "thinking": "low",
            }
        ]
    }
    kind = "DataFrame" if sys.version_info >= (3, 14) else "'DataFrame'"
    s.py(f"big = 10 ** 5000\ndef load(p: str) -> {kind}: ...")
    out = s.py("print(me)")
    assert "load(p: " in out and "DataFrame" in out and "big: int (16610 bits)" in out, out


@pytest.mark.parametrize("off", ["del bash", "import kit; bash = kit.bash"])
def test_a_function_that_was_taken_back_stays_away_after_a_restart(lane, off):
    s = lane()
    s.py("import functools\ndef bash(script): return 'mine'\ndef twice(x): return 2 * x")
    s.py(f"{off}\ntwice = functools.cache(twice)")
    assert s.py("bash('echo hi')") == "hi"
    s.close()
    assert lane(restarted="test").py("bash('echo hi')") == "hi"


@pytest.mark.parametrize("off", ["clear()", "pop()", "remove(x[-1])", "__delitem__(-1)"])
def test_hooks_and_rules_can_be_taken_out_as_from_any_list(lane, off):
    s = lane()
    s.py(
        "from lane.api import hook, hooks, on\n@hook('shell')\ndef f(script): return 'echo hooked'\n@on('mine')\ndef g(e): log.append(1)"
    )
    assert s.py("bash('echo hi')") == "hooked"
    s.py(f"for x in (hooks, loop.rules): x.{off}")
    s.close()
    s = lane(restarted="test")
    assert (
        s.py("log = []\nloop.emit('mine')\nimport time; time.sleep(0.2)\nbash('echo hi'), log")
        == "('hi', [])"
    )


def test_a_file_that_loads_can_take_hooks_out_one_by_one(lane):
    s = lane()
    s.py(
        "from lane.api import hook\n@hook('shell')\ndef a(script): return 'echo a'\n@hook('shell')\ndef b(script): return 'echo b'"
    )
    s.py("write('.lane/lib/off.py', 'from lane.api import hooks\\nhooks.pop(), hooks.pop()\\n')\nimport off")
    assert s.py("bash('echo hi')") == "hi"
