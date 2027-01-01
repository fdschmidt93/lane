"""Plugins as somebody who writes them sees them: docs/from-pi.md, src/lane/skills/ui/SKILL.md, and what goes wrong on the way."""

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest
from conftest import pythons
from rich.text import Text
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import Ui, start, texts, until  # noqa: F401
from textual.widgets import Static

from lane.ui import api

ROOT = Path(__file__).parent.parent
INBOX = "from lane.live import attention; [m['text'] for m in attention.inbox]"


def put(folder, name, text):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.py").write_text(text)
    return folder / f"{name}.py"


def said(s, line):
    """What the user sees after a command."""
    n = len(texts(s, "notice"))
    s.wire.send("command", line=line)
    s.wait_for(lambda: len(texts(s, "notice")) > n)
    return texts(s, "notice")[-1]


# -- docs/from-pi.md -------------------------------------------------------------------------------------------

PORT = """
import json
from lane.api import Block, add_tool, ask, bash, block, command, compact, emit, hold, hook, lib, notify, on, turn, ui, wake
log = []

@hook("tool.call")
def call(call):
    log.append(call["name"])
    if "drop table" in str(call["args"]): raise Block("no")
@hook("tool.result")
def result(text, call): return text.replace("raw", f"cooked by {call['name']}")
@hook("prompt")
def system(text): return text + "\\nBE KIND"
@hook("context")
def context(messages): return [*messages, {"role": "user", "content": "(note)"}]
@hook("request")
def request(body): body["max_tokens"] = 99; return body
@hook("compact")
def shorter(messages): return [*messages[:1], {"role": "user", "content": "IN SHORT"}]
@on("turn.start")
def start(e): log.append("start")
@on("turn.end")
def end(e): log.append((e.report, e.stopped)); (lib.parent / "mine.json").write_text(json.dumps("kept"))
@on("tool.done")
def tool(e): log.append((e.name, e.ok, e.seconds < 5))
@on("mine")
def mine(e): log.append(e.key)
@command("ask")
def f(args):
    "help"
    emit("mine", key="value"); hold("held"); notify("note"); ui.status("busy"); ui.set("name", {"a": 1}); block("kind", a=1)
    return f"{ask('sure?', ['yes', 'no'])} {ask('name?')} {bash('echo 1')}"
@command("abort")
def abort(): turn.stop()
@command("short")
def short(): return compact.compact()
@add_tool
def declared(a: int): "A declared tool."; return a + 1
"""


def test_the_rows_of_from_pi(lane, tmp_path):
    put(tmp_path / ".lane/plugins", "port", PORT)
    s = lane([{"python": "%%bash\necho raw"}, {"python": "'drop table'"}, {"declared": {"a": 1}}, "bye"])
    s.handlers["ask"] = lambda m: {"answer": m["options"][0] if m["options"] else "free text"}
    s.turn("go")
    assert s.messages[0]["content"].endswith("BE KIND")
    assert [m["content"] for m in s.messages if m["role"] == "tool"] == [
        "cooked by ipython",
        "[blocked: no (call at .lane/plugins/port.py:9)]",
        "2",
    ]
    body = s.requests[0]
    assert (
        body["max_tokens"] == 99
        and body["messages"][-1]["content"] == "(note)"
        and [t["name"] for t in body["tools"]] == ["ipython", "declared"]
    )
    assert said(s, "/ask") == "yes free text 1"
    s.wait_for(lambda: "'value'" in s.py("import port; port.log"))
    log = s.py("port.log")
    assert (
        "'start'" in log
        and "('bye', False)" in log
        and "('ipython', True, True)" in log
        and "('ipython', False, True)" in log
    )
    assert (s.dir / "mine.json").exists() and any(b["kind"] == "kind" for b in s.blocks.values())
    sets = {m["name"]: m["value"] for m in s.sent if m["op"] == "ui.set"}
    assert sets["status"] == "busy" and sets["name"] == {"a": 1} and sets["commands:main"]["ask"] == "help"
    s.script[:] = [{"python": "import time; time.sleep(8)"}]
    s.wire.send("user", text="long")
    s.wait_for(lambda: any("sleep(8)" in str(b.get("args")) for b in s.blocks.values()))
    s.wire.send("command", line="/abort")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 5)
    said(s, "/short")
    assert [m["content"] for m in s.messages][1:] == ["IN SHORT"]


def test_from_pi_names_only_settings_and_files_that_exist(tmp_path):
    from lane.core import config
    from lane.providers import Registry

    doc = (ROOT / "docs/from-pi.md").read_text()
    code = "".join(p.read_text() for p in (ROOT / "src/lane").rglob("*.py"))
    for name in (
        "defaultProvider",
        "defaultModel",
        "defaultThinkingLevel",
        "compaction",
        "retry",
        "externalEditor",
        "theme",
    ):
        assert name in doc and re.search(rf"""["']{name}["']""", code), name
    assert {"retry.enabled", "retry.maxRetries", "retry.baseDelayMs"} < set(config.SETTINGS)
    lines = sum(len((ROOT / "examples" / d / "todo.py").read_text().splitlines()) for d in ("plugins", "ui"))
    assert "about 60 here" in doc and 50 <= lines <= 70
    put(tmp_path / "providers", "local", (ROOT / "examples/providers/local.py").read_text())
    models = Registry(tmp_path)
    m = models.find("local/my-model")
    assert not models.problems and (m["baseUrl"], m["contextWindow"], models.key(m)) == (
        "http://127.0.0.1:8080/v1",
        32000,
        "none",
    )
    assert json.dumps(m)


# -- plugins of a session --------------------------------------------------------------------------------------


def test_context_hooks_do_not_change_the_conversation(lane, tmp_path):
    put(
        tmp_path / ".lane/plugins",
        "c",
        "from lane.api import hook\n@hook('context')\ndef c(ms): ms[-1].update(content='b')\n",
    )
    s = lane()
    s.turn("go")
    assert s.requests[0]["messages"][-1]["content"] == "b" and s.messages[1]["content"] == "go"


def test_renderers_of_one_name_in_two_plugins_both_work(lane, tmp_path):
    f = "from lane.api import render\n@render('tool')\ndef f(b): return {**b, '%s': b.get('%s', 0) + %d}\n"
    for name in "one", "two":
        put(tmp_path / ".lane/plugins", name, f % (name, name, 1))
    s = lane([{"python": "1"}, "ok"])
    s.py(f % ("own", "own", 1))
    s.py(f % ("own", "own", 10))  # takes the place of the one before it
    s.turn("go")
    last = [b for b in s.blocks.values() if b["kind"] == "tool"][-1]
    assert (last.get("one"), last.get("two"), last.get("own")) == (1, 1, 10)


def test_a_plugin_in_two_files_that_is_repaired(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    put(d, "a", "from b import helper\n__all__ = ['f']\ndef f(): 'The f.'; return helper()\n")
    b = put(d, "b", "def helper(: return 1\n")
    put(d, "c", "import comes_later\n__all__ = ['g']\ndef g(): return comes_later.X\n")
    s = lane()
    assert "aa.f" not in s.messages[0]["content"] and "No module named 'comes_later'" in s.py(INBOX)
    b.write_text("__all__ = ['helper']\ndef helper(): return 1\n")
    (tmp_path / "comes_later.py").write_text("X = 5\n")
    s.py("1")
    assert (
        s.py("a.f(), b.helper(), c.g()") == "(1, 1, 5)" and s.py(INBOX) == "[]"
    )  # nobody needs to hear of it any more


def test_you_see_at_once_that_a_plugin_does_not_load(lane, tmp_path):
    """It may be a guard. The agent hears of it with your next message, if it is still so."""
    errors = lambda: [b["text"].split("\n")[0] for b in s.blocks.values() if b.get("level") == "error"]
    f = put(tmp_path / ".lane/plugins", "guard", GUARD.format("push").replace("script):", "script)"))
    s = lane(["a", "b"])
    assert len(errors()) == 1 and errors()[0].startswith("plugin .lane/plugins/guard.py not loaded: ")
    f.write_text(GUARD.format("push"))
    s.wire.send("ping")
    s.wait_for(lambda: s.py("bash('echo push')") and "no push" in s.py("bash('echo push')"))
    f.write_text(GUARD.format("evil") + "x = (\n")
    s.wire.send("ping")
    s.wait_for(lambda: len(errors()) == 2)
    assert errors()[1].startswith(
        "plugin .lane/plugins/guard.py not loaded, the previous version stays active: "
    )
    s.turn("one")
    assert str(s.messages).count("not loaded") == 1 and "the previous version of guard stays active" in str(
        s.messages
    )
    f.write_text(GUARD.format("bad") + "x = [\n")
    s.wire.send("ping")
    s.wait_for(lambda: len(errors()) == 3 and "not loaded" in s.py(INBOX))
    f.write_text(GUARD.format("evil"))
    s.turn("two")
    assert (
        str(s.messages).count("not loaded") == 1
        and len(errors()) == 3
        and "no evil" in s.py("bash('echo evil')")
    )


@pytest.mark.parametrize("python", pythons())
def test_a_guard_that_you_stop_has_not_said_yes_and_goes_on_guarding(lane, tmp_path, python):
    put(
        tmp_path / ".lane/plugins",
        "guard",
        """import os, subprocess
from lane.api import Block, hook
@hook('shell')
def guard(script):
    if not os.path.exists('asked'): subprocess.run('touch asked; echo $$ > pid; exec sleep 60', shell=True)
    if 'push' in script: raise Block('no push')
""",
    )
    push = {"python": "%%bash\ntouch pushed"}
    s = lane([push, push, "ok"], python=python)
    s.wire.send("user", text="go")
    s.wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text())
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 4)
    assert "[stopped by the user]" in s.messages[-1]["content"] and not (tmp_path / "pushed").exists()
    s.wait_for(
        lambda: (
            sys.platform != "linux" or not os.path.exists(f"/proc/{(tmp_path / 'pid').read_text().strip()}")
        )
    )
    s.turn("again")
    assert "blocked: no push" in s.messages[-2]["content"] and not (tmp_path / "pushed").exists()


RUN = {"python": "open('ran', 'a').write('x')"}


def results(s):
    return [m["content"] for m in s.messages if m["role"] == "tool"]


@pytest.mark.parametrize("body", ["return call['nope']", "raise SystemExit(1)", "return 5"])
def test_a_guard_that_fails_says_where_it_is_and_how_it_goes_on(lane, tmp_path, body):
    guard = put(
        tmp_path / ".lane/plugins",
        "careful",
        f"from lane.api import hook\n@hook('tool.call')\ndef careful(call):\n    {body}\n",
    )
    s = lane([RUN, "a", RUN, "b"])
    s.turn("go")
    line = 2 if "5" in body else 4  # what it returns has no line of its own
    assert (
        f"the guard careful failed at .lane/plugins/careful.py:{line} (" in results(s)[0]
        and "by the user" in results(s)[0]
    )
    s.run("bash", "rm .lane/plugins/careful.py")  # it does not hold up what you run yourself
    assert not guard.exists()
    s.turn("again")
    assert "blocked" not in results(s)[1] and (tmp_path / "ran").read_text() == "x"


async def test_a_guard_that_no_longer_loads_still_guards_in_a_new_process(start, tmp_path):  # noqa: F811
    """Before that its last version does. Neither is anything else allowed than before in an agent that starts later."""
    guard = put(tmp_path / "home/plugins", "careful", GUARD.format("prod"))
    put(tmp_path / "home/plugins", "other", "from lane.api import command\n@command('x')\ndef x(): pass\n")
    sup = await start(
        {name: [{"python": "%%bash\necho prod; echo ran > ran"}, "done"] for name in ("main", "late")}
    )
    s, c = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle" and sup.guards())
    for f in (guard, guard.with_name("other.py")):
        f.write_text(f.read_text() + "def broken(:\n")
    c.send("restart", session="main")
    await until(lambda: "careful.py not loaded" in str(texts(s, "notice")) and s.status == "idle")
    late = sup.new("late")
    for x in (s, late):
        c.send("user", session=x.name, text="go")
        await until(lambda: x.status == "idle" and "done" in texts(x))
        [out] = [b["output"] for b in x.blocks.values() if b["kind"] == "tool"]
        assert (
            "careful.py is not loaded (SyntaxError: invalid syntax (careful.py, line" in out
            and not (sup.root / "ran").exists()
        )
    c.send("bash", session="main", text="echo ran > mine")
    await until((sup.root / "mine").exists)  # you may, all the same
    guard.write_text(GUARD.format("evil"))
    c.send("bash", session="main", text="echo prod; echo ran > ran")
    await until((sup.root / "ran").exists)


def test_a_plugin_that_never_loaded_blocks_nothing(lane, tmp_path):
    """Else an agent that makes a mistake in a new one could not go on."""
    put(tmp_path / ".lane/plugins", "new", GUARD.format("x") + "def broken(:\n")
    assert lane().py("bash('echo x')") == "x"


def test_you_are_told_of_a_hook_that_hangs(lane, tmp_path):
    put(
        tmp_path / ".lane/plugins",
        "guard",
        "import time\nfrom lane.api import ask, hook\n@hook('tool.call')\ndef guard(call):\n    if 'go' in str(call): time.sleep(60)\n    if 'ask' in str(call): ask('Sure?')\n",
    )
    s = lane([{"python": "'go'"}, "a", "b"])
    s.py("loop.patience = 0.3")
    s.handlers["ask"] = lambda m: time.sleep(0.8)
    assert s.py("'ask'") == "'ask'" and not texts(s, "notice")  # it waits for you, which you see
    s.wire.send("user", text="go")
    s.wait_for(lambda: "guard.py:5" in str(texts(s, "notice")))
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 4)
    s.turn("what was it?")
    assert (
        "the hook guard for 'tool.call' is still at work" in s.messages[-2]["content"]
        and "guard.py:5" in s.messages[-2]["content"]
    )


@pytest.mark.parametrize("rule", ["loop.on('mine', f)", "loop.timer(0.05, f, repeat=True)"])
def test_you_are_told_of_a_rule_that_never_returns_when_more_waits_for_it(lane, rule):
    s = lane()
    s.py(
        f"loop.patience = 0.2\nimport time\ndef f(e=None):\n    open('ran', 'a').write('x')\n    time.sleep(60)\n{rule}"
    )
    if "mine" in rule:
        s.py("loop.emit('mine'); time.sleep(0.5)")
        assert not texts(s, "notice")  # it may take as long as it likes
        s.py("loop.emit('mine')")
    s.wait_for(lambda: "handler f for" in str(texts(s, "notice")) and "cell:" in str(texts(s, "notice")))
    assert "is still at work" in s.py(INBOX) and (s.tmp / "ran").read_text() == "x"


async def test_a_command_that_takes_a_while_is_seen_and_can_be_stopped(start, tmp_path):  # noqa: F811
    put(
        tmp_path / "home/plugins",
        "dep",
        """import time
from lane.api import command
@command('deploy')
def deploy(a):
    open('begun', 'a').write('x')
    if a != 'now': time.sleep(1000)
    time.sleep(1.2)
    return 'deployed'
""",
    )
    sup = await start()
    s, c = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle")
    going = lambda: [b["text"] for b in s.blocks.values() if b.get("state") == "running"]
    c.send("command", line="/deploy now")
    await until(lambda: going() == ["/deploy …"])
    await until(
        lambda: "deployed" in texts(s, "notice") and "/deploy is done" in texts(s, "notice") and not going()
    )
    c.send("command", line="/deploy")
    await until(going)
    c.send("stop")
    await until(lambda: "/deploy was stopped" in texts(s, "notice") and not going())
    c.send("command", line="/deploy")
    await until(going)
    c.send("restart", session="main")
    await until(lambda: "/deploy … not done: its process has ended" in texts(s, "notice"))


@pytest.mark.parametrize("name", ["tool.call", "shell", "write"])
@pytest.mark.parametrize("body", ["raise KeyError(1)", "time.sleep(60)", "raise Block('no')", "ask('Sure?')"])
def test_only_a_no_of_a_guard_holds_up_what_you_run_yourself(lane, tmp_path, name, body):
    """Else you could not remove a broken one from inside lane."""
    put(
        tmp_path / ".lane/plugins",
        "guard",
        f"import time\nfrom lane.api import Block, ask, hook\nfrom lane.live import state\nstate.loop.patience = 0.5\n"
        f"@hook({name!r})\ndef guard(x):\n    {body}\n",
    )
    s = lane([RUN, "a"])
    s.handlers["ask"] = lambda m: time.sleep(1) or {"answer": "yes"}  # as long as you think does not count
    (s.run("bash", "echo x > mine") if name == "shell" else s.py("open('mine', 'w').write('x')"))
    assert (tmp_path / "mine").exists() == ("no" not in body)
    assert ("goes on without it" in str(texts(s, "notice"))) == ("KeyError" in body or "sleep" in body)
    if "KeyError" in body and name != "shell":
        s.turn("go")
        assert "blocked" in results(s)[0] or "Block" in results(s)[0]
        assert not (tmp_path / "ran").exists()


BROKEN = "from lane.api import hook\n@hook('shell')\ndef careful(script): raise KeyError('x')\n"


@pytest.mark.parametrize(
    ("agent", "you"),
    [
        (
            "import asyncio\nasync def f():\n    await asyncio.sleep(0.4)\n    bash('touch slipped')\nt = asyncio.create_task(f())\nawait asyncio.sleep(0)",
            "import asyncio; await asyncio.sleep(1)",
        ),  # both run on one loop
        (
            "from lane.api import hook\n@hook('write')\ndef f(file): bash('touch slipped')",
            "open('u.txt', 'w').write('1')",
        ),
        (
            "from lane.api import loop\n@loop.on('mine')\ndef f(e): bash('touch slipped')",
            "loop.emit('mine'); import time; time.sleep(0.6)",
        ),
        (
            "import time, threading\ndef f():\n    time.sleep(0.5)\n    bash('touch slipped')\nthreading.Thread(target=f).start()",
            "import time; time.sleep(1)",
        ),
    ],
)
def test_an_agent_does_not_get_past_a_broken_guard_with_your_help(lane, tmp_path, agent, you):
    put(tmp_path / ".lane/plugins", "careful", BROKEN)
    s = lane([{"python": agent}, "a"])
    s.turn("go")
    s.py(you)
    time.sleep(0.5)
    assert not (tmp_path / "slipped").exists()
    assert "goes on without it" not in str(texts(s, "notice"))


def test_all_that_your_command_starts_is_yours(lane, tmp_path):
    put(tmp_path / ".lane/plugins", "careful", BROKEN)
    put(
        tmp_path / ".lane/plugins",
        "branch",
        "from lane.api import bash, hook\n@hook('tool.call')\ndef f(call): bash('touch asked')\n",
    )  # a guard that looks something up
    s = lane([{"python": "bash('touch no')"}, "a"])
    s.py("r = bg(lambda: bash('touch one')); r.wait(5)")
    s.py("import threading; t = threading.Thread(target=lambda: bash('touch two')); t.start(); t.join()")
    s.py(
        "from concurrent.futures import ThreadPoolExecutor\npool = ThreadPoolExecutor(1); pool.submit(bash, 'touch three').result()"
    )
    assert all((tmp_path / x).exists() for x in ("asked", "one", "two", "three"))
    n = len(texts(s, "notice"))
    s.py("for i in range(5): bash(f'touch f{i}')")
    assert (tmp_path / "f4").exists() and len(texts(s, "notice")) == n + 1  # once for each command
    s.turn("go")
    assert not (tmp_path / "no").exists()
    s.py("pool.submit(bash, 'touch four').result()")  # its thread is an old one
    s.script[:] = [{"python": "print(pool.submit(bash, 'touch slipped').exception())"}, "b"]
    s.turn("and now?")
    assert (tmp_path / "four").exists() and not (tmp_path / "slipped").exists()


async def test_a_guard_of_yours_counts_in_a_project_where_it_has_never_loaded(start, tmp_path):  # noqa: F811
    guard = put(tmp_path / "home/plugins", "careful", GUARD.format("prod"))
    sup = await start()
    sup.new()
    await until(lambda: sup.guards())
    await sup.close()
    guard.write_text(guard.read_text() + "def broken(:\n")
    (tmp_path / "project").rename(tmp_path / "first")
    (tmp_path / "project").mkdir()
    sup = await start({"main": [{"bash": "echo ran > ran"}, "done"]})
    s, c = sup.new(), await Ui.open(sup)
    c.send("user", text="go")
    await until(lambda: "done" in texts(s))
    assert not (sup.root / "ran").exists() and "is not loaded" in str(s.blocks)


async def test_the_guard_of_a_package_that_is_gone(start, tmp_path):  # noqa: F811
    from lane.core import packages

    put(tmp_path / "pack/plugins", "guard", GUARD.format("push"))
    packages.add(tmp_path / "home", str(tmp_path / "pack"))
    script = []
    sup = await start({"main": script})
    s, c = sup.new(), await Ui.open(sup)
    await until(lambda: s.status == "idle" and sup.guards())
    os.rename(tmp_path / "pack", tmp_path / "moved")
    c.send("restart", session="main")
    await until(lambda: f"{tmp_path / 'pack'} is missing" in str(texts(s, "notice")) and s.status == "idle")
    run = {"python": "%%bash\necho hi > ran"}
    script[:] = [run, "a", run, "b"]
    c.send("user", session="main", text="go")
    await until(
        lambda: "the guard guard.py of the package pack is not there" in str(s.blocks) and "a" in texts(s)
    )
    assert not (sup.root / "ran").exists()
    packages.remove(tmp_path / "home", "pack")
    c.send("user", session="main", text="again")
    await until((sup.root / "ran").exists)


async def test_esc_on_the_question_of_a_guard_ends_the_turn(start, tmp_path):  # noqa: F811
    put(
        tmp_path / "home/plugins",
        "guard",
        "from lane.api import Block, ask, hook\n@hook('shell')\ndef guard(s):\n    if ask('Push?', ['yes', 'no']) != 'yes': raise Block('no')\n",
    )
    sup = await start({"main": [{"python": "%%bash\necho push"}, "one step too many"]})
    s, c = sup.new(), await Ui.open(sup)
    c.send("user", text="go")
    await until(lambda: c.of("ask"))
    c.send("stop")
    await until(lambda: s.status == "stopped")
    assert [b["output"] for b in s.blocks.values() if b["kind"] == "tool"] == [
        "[stopped by the user]"
    ] and "one step too many" not in texts(s)


def test_plugins_with_functions_for_the_agent(lane, tmp_path):
    d = tmp_path / ".lane/plugins"
    a = put(d, "a", "def f(): 'The f.'; return 1\n")
    (
        put(d, "z", "from y import one\n__all__ = ['one']\n"),
        put(d, "y", "__all__ = ['one']\ndef one(): 'Gives 1.'; return 1\n"),
    )
    s = lane()
    assert "\n  y.one()  # Gives 1.\n" in s.messages[0]["content"]
    a.write_text("__all__ = ['f']\n" + a.read_text())
    s.py("1")
    assert s.py("a.f()") == "1" and s.py("a = 5; a") == "5" and s.py("a") == "5"
    s.py("del a, y"), a.unlink(), s.py("1"), s.py("1")
    assert "NameError" in s.py("a")


def test_a_plugin_hides_no_module(lane, tmp_path):
    (tmp_path / "deploy.py").write_text("X = 'project'\n")
    for n in ("deploy", "calendar"):
        put(tmp_path / ".lane/plugins", n, "X = 'plugin'\n")
    (tmp_path / ".lane/plugins/link.py").symlink_to("gone.py")
    s = lane()
    assert s.py("import deploy, calendar; deploy.X, calendar.isleap(2028)") == "('project', True)"
    told = s.py(INBOX)
    assert (
        "[plugin .lane/plugins/deploy.py not loaded" in told
        and f"there is a module deploy already, {tmp_path}/deploy.py" in told
        and "there is a module calendar already" in told
    )


def test_two_plugins_with_one_command(lane, tmp_path):
    a, b = (
        put(
            tmp_path / ".lane/plugins",
            n,
            f"from lane.api import command\n@command('who')\ndef who(): 'help {n}'; return 'from {n}'\n",
        )
        for n in "ab"
    )
    s = lane()
    known = lambda: {
        k: v for k, v in [m["value"] for m in s.sent if m["op"] == "ui.set"][-1].items() if k == "who"
    }
    assert said(s, "/who") == "from b" and known() == {"who": "help b"}
    b.unlink(), s.py("1"), s.py("1")
    assert said(s, "/who") == "from a" and known() == {"who": "help a"}
    a.unlink(), s.py("1"), s.py("1")
    assert said(s, "/who") == "no command /who" and known() == {}


@pytest.mark.parametrize(
    "name, says",
    [
        ("two words", "one word without a slash, not 'two words'"),
        ("a/b", "one word without a slash, not 'a/b'"),
        ("cap", "lane itself has a command /cap"),
        ("mcp", "lane itself has a command /mcp"),
        ("skill", "lane itself has a command /skill"),
    ],
)
def test_a_command_that_could_never_run_is_told(lane, tmp_path, name, says):
    put(
        tmp_path / ".lane/plugins",
        "shop",
        f"from lane.api import command\n@command({name!r}, 'mine')\ndef f(args): return 'ran'\n",
    )
    told = lane().py(INBOX)
    assert "plugin .lane/plugins/shop.py not loaded" in told and says in told


def test_two_plugins_with_one_tool(lane, tmp_path):
    a, b = (
        put(
            tmp_path / ".lane/plugins",
            n,
            f"from lane.api import add_tool\n@add_tool\ndef look(): 'from {n}'; return '{n}'\n",
        )
        for n in "ab"
    )
    s = lane()
    tools = lambda: (s.turn("go"), [t["description"] for t in s.requests[-1]["tools"][1:]])[1]
    assert tools() == ["from b"]
    b.unlink(), s.py("1"), s.py("1")
    assert tools() == ["from a"]


def test_names_that_are_there_twice(lane, tmp_path):
    (tmp_path / "deploy").mkdir()  # a plain folder hides nothing
    for d, who in ((tmp_path / "home/plugins", "user"), (tmp_path / ".lane/plugins", "project")):
        put(d, "_util", f"WHO = '{who}'\n")
    put(tmp_path / ".lane/plugins", "report", "__all__ = ['f']\ndef f(): return 1\n")
    s = lane(config={"userDir": str(tmp_path / "home")})
    s.py("import _util\ndef report(): return 'mine'")
    s.py(f"write(me.folder / 'plugins/deploy.py', {GUARD.format('push')!r})")
    assert "no push" in s.py("bash('echo push')")
    told = s.py(INBOX)
    assert (
        f"there is a module _util already, {tmp_path}/home/plugins/_util.py; give the file another name"
        in told
        and "deploy" not in told
    )
    s.proc.kill(), s.proc.wait()
    assert (
        lane(restarted="test", config={"userDir": str(tmp_path / "home")}).py(
            "[c.run() for c in me.cells if 'mine' in c]; report()"
        )
        == "'mine'"
    )


def test_a_plugin_moves_to_the_project(lane):
    s = lane()
    s.py("write(me.folder / 'plugins/helpful.py', \"__all__ = ['f']\\nn = []\\ndef f(): return n\\n\")")
    s.py(f"write(me.folder / 'plugins/guard.py', {GUARD.format('push')!r})")
    s.py("helpful.n.append(1)")
    s.py("%%bash\nmkdir -p .lane/plugins && mv .lane/s/main/plugins/*.py .lane/plugins/")
    for _ in range(3):
        assert "no push" in s.py("bash('echo push')") and s.py("helpful.f()") == "[1]"
    s.py("edit('.lane/plugins/helpful.py', 'return n', 'return len(n)')")
    assert (s.py("helpful.f()"), s.py(INBOX), s.py("from lane.live import hooks; len(hooks.hooks)")) == (
        "1",
        "[]",
        "1",
    )


def test_a_hook_that_does_not_exist_is_told(lane, tmp_path):
    put(
        tmp_path / ".lane/plugins",
        "gate",
        "from lane.api import hook, Block\n@hook('tool_call')\ndef gate(c): raise Block('no')\n",
    )
    assert "there is no hook 'tool_call'; there are input, prompt," in lane().py(INBOX)


GUARD = "from lane.api import Block, hook\n@hook('shell')\ndef guard(script):\n    if {0!r} in script: raise Block('no {0}')\n"


def test_a_guard_counts_in_the_next_line(lane, tmp_path):
    s = lane(config={"userDir": str(tmp_path / "home")})
    assert "no push" in s.py(
        f"write(me.folder / 'plugins/guard.py', {GUARD.format('push')!r})\nbash('echo push')"
    )
    assert "no evil" in s.py(f"write('home/plugins/other.py', {GUARD.format('evil')!r})\nbash('echo evil')")


def test_what_the_agent_made_stays_beside_a_plugin_with_the_same_names(lane, tmp_path):
    code = (
        GUARD
        + "from lane.api import loop, on\ndef check(): return {0!r}\nloop.timer(60, check, repeat=True)\n@on('zap')\ndef zap(e): return {0!r}\n"
    )
    look = "for w in ('evil', 'push'):\n    try: bash('echo ' + w)\n    except Exception as e: print(e)\nprint(len(loop.timers), len(loop.rules))"
    s = lane()
    s.py(code.format("push"))
    put(tmp_path / ".lane/plugins", "careful", code.format("evil"))
    s.py("1")
    assert s.py(look).split("\n") == ["no evil", "no push", "2 2"]
    s.proc.kill(), s.proc.wait()
    s = lane(restarted="test")
    assert s.py(look).split("\n") == ["no evil", "1 1"]  # that of the file
    s.py("[c.run() for c in me.cells if 'def guard' in c]")
    assert s.py(look).split("\n")[:2] == ["no evil", "no push"]


def test_what_moves_to_a_file_that_does_not_load_stays(lane):
    code = (
        GUARD.format("push")
        + "from lane.api import loop, on\ndef tick(): pass\nloop.timer(60, tick, repeat=True)\n@on('zap')\ndef zap(e): got.append(e.on)\n"
    )
    s = lane()
    s.py("got = []\n" + code)
    s.py(f"write(me.folder / 'plugins/moved.py', {code + 'import nothing_there' + chr(10)!r})")
    assert "nothing_there" in s.py(INBOX) and "no push" in s.py("bash('echo push')")
    s.py("loop.emit('zap')")
    s.wait_for(lambda: s.py("got, len(loop.timers), len(loop.rules)") == "(['zap'], 1, 1)")
    s.py("edit(me.folder / 'plugins/moved.py', 'import nothing_there', 'got = []')")
    assert "no push" in s.py("bash('echo push')") and s.py("len(loop.timers), len(loop.rules)") == "(1, 1)"


def test_declared_tools_have_types_and_end_with_their_plugin(lane, tmp_path):
    f = put(
        tmp_path / ".lane/plugins",
        "look",
        """from __future__ import annotations
from typing import Literal, TypedDict
from lane.api import add_tool
class Bug(TypedDict):
    line: int
@add_tool
def look(n: int, names: list[str], how: str | None = None, x: Literal['a', 'b'] = 'a', y=1, bugs: list[Bug] = (), other: Exception = None):
    'Look.'
    return f'{n + 1} {names}'
""",
    )
    s = lane([{"look": {"n": 1, "names": ["a"]}}, "ok", {"look": {"n": 1}}, "ok"])
    s.turn("go")
    tool = s.requests[0]["tools"][-1]
    assert tool["parameters"] == {
        "type": "object",
        "required": ["n", "names"],
        "properties": {
            "n": {"type": "integer"},
            "names": {"type": "array", "items": {"type": "string"}},
            "how": {"type": "string"},
            "x": {"enum": ["a", "b"]},
            "y": {"type": "string"},
            "bugs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["line"],
                    "properties": {"line": {"type": "integer"}},
                },
            },
            "other": {},
        },
    }
    assert (tool["name"], tool["description"], s.messages[-2]["content"]) == ("look", "Look.", "2 ['a']")
    f.write_text(f.read_text().replace("def look", "def see"))
    s.turn("go")
    assert [t["name"] for t in s.requests[-1]["tools"]] == [
        "ipython",
        "see",
    ] and "no tool 'look'; there are: ipython, bash, see" in s.messages[-2]["content"]
    f.unlink(), s.py("1"), s.py("1"), s.turn("go")
    assert [t["name"] for t in s.requests[-1]["tools"]] == ["ipython"]


COUNT = '''"""Counts what the user says, also after a restart."""
import json
from lane.api import command, lib, loop, on
FILE = lib.parent / "count.json"
count = json.loads(FILE.read_text()) if FILE.exists() else 0
ticks = 0
@on("user")
def said(e):
    global count
    count += 1
    FILE.write_text(json.dumps(count))
@command("count")
def show(): return f"{count} so far"
def tick():
    global ticks
    ticks += 1
loop.timer(0.05, tick, repeat=True)
'''


def test_state_and_timers_of_a_plugin(lane, tmp_path):
    f = put(tmp_path / ".lane/plugins", "count", COUNT)
    s = lane(["a", "b"])
    s.turn("one"), s.turn("two")
    s.wait_for(lambda: said(s, "/count") == "2 so far")
    s.wait_for(lambda: s.py("import count; count.ticks > 0") == "True")
    f.write_text(COUNT.replace("so far", "messages").replace("ticks += 1", "ticks += 1000"))
    s.py("1")
    assert said(s, "/count") == "2 messages"
    s.wait_for(lambda: s.py("count.ticks % 1000 > 0 and count.ticks > 1000, len(loop.timers)") == "(True, 1)")
    s.proc.kill(), s.proc.wait()
    t = lane(tmp=tmp_path, restarted="test")
    assert said(t, "/count") == "2 messages"
    f.unlink(), t.py("1"), t.py("1")
    assert t.py("len(loop.timers), len(loop.rules)") == "(0, 0)"


def test_a_plugin_follows_the_code_of_the_project(lane, tmp_path):
    put(tmp_path / "src/shop", "__init__", ""), put(tmp_path / "src/shop", "core", "def price(): return 1\n")
    put(
        tmp_path / ".lane/plugins",
        "double",
        "from shop.core import price\n__all__ = ['double']\ndef double(): return price() * 2\n",
    )
    s = lane()
    assert s.py("double.double()") == "2" and s.py(
        "n = edit('src/shop/core.py', 'return 1', 'return 5')\ndouble.double()"
    ).endswith("\n10")


def test_what_moves_from_a_cell_to_a_file_does_not_run_twice(lane):
    code = """from lane.api import hook, loop, on
@on('zap')
def zap(e): got.append(e.on)
@hook('shell')
def shell(s): got.append(s)
def tick(): got.append('tick')
loop.timer(60, tick, repeat=True)
"""
    s = lane()
    s.py("got = []\n" + code)
    s.py(f"write(me.folder / 'plugins/zaps.py', {'got = []' + chr(10) + code!r})")
    s.py("bash('true'); loop.emit('zap')")
    s.wait_for(lambda: s.py("import zaps; zaps.got, got") == "(['true', 'zap'], [])")
    assert s.py("len(loop.timers)") == "1"
    s.proc.kill(), s.proc.wait()
    s = lane(restarted="test")
    s.py("bash('true'); loop.emit('zap')")
    s.wait_for(lambda: s.py("import zaps; zaps.got") == "['true', 'zap']")
    assert s.py("len(loop.timers), len(loop.rules)") == "(1, 1)"


@pytest.mark.parametrize("file", ["kit.py", "lib/mine.py", "plugins/mine.py"])
def test_what_moved_to_a_file_and_changed_there_is_not_back_after_a_restart(lane, file):
    code = "from lane.api import hook\ngot = []\n@hook('shell')\ndef guard(script): got.append(1)\ndef twice(x): return 2 * x\n"
    s, name = lane(), file.split("/")[-1][:-3]
    s.py(code)
    s.py(f"with open(me.folder / {file!r}, 'a') as f: f.write({code!r})") if name == "kit" else s.py(
        f"write(me.folder / {file!r}, {code!r})"
    )
    s.py(
        f"import {name}\n_ = edit(me.folder / {file!r}, [('append(1)', 'append(2)'), ('2 * x', '2 * x + 1')])"
    )
    look = f"import {name} as m; from lane.live.hooks import hooks; m.got.clear(); bash('true'); print(m.got, len(hooks), {'twice' if name == 'kit' else 'm.twice'}(1))"
    assert s.py(look) == "[2] 1 3"
    s.proc.kill(), s.proc.wait()
    s = lane(restarted="test")
    assert s.py(look) == "[2] 1 3" and "not be restored" not in s.py(INBOX)


def test_a_command_that_fails_says_so(lane, tmp_path):
    put(
        tmp_path / ".lane/plugins",
        "c",
        "from lane.api import command\n@command('end')\ndef end(): raise SystemExit(3)\n@command('wrong', 'as in the interface')\ndef wrong(a, b): pass\n",
    )
    s = lane()
    assert (
        said(s, "/end").endswith("SystemExit: 3")
        and "missing 1 required positional argument: 'b'" in said(s, "/wrong")
        and said(s, "/gone") == "no command /gone"
    )
    assert any(m["op"] == "ui.set" and m["value"].get("wrong") == "as in the interface" for m in s.sent)


async def test_plugins_of_user_project_and_session(start, tmp_path):  # noqa: F811
    from lane.core import config

    guard = "from lane.api import Block, ask, hook\n@hook('shell')\ndef guard(s):\n    if {!r} in s: raise Block({!r})\n"
    root = tmp_path / "project"
    put(
        tmp_path / "home/plugins", "one", guard.format("evil", "user") + "X = ask('Use it?', ['yes', 'no'])\n"
    )
    put(root / ".lane/plugins", "two", guard.format("bad", "project"))
    config.trust(root)
    look = {
        "python": "for w in ('evil', 'bad', 'ugly'):\n    try: print(bash('echo ' + w))\n    except Exception as e: print(e)"
    }
    sup = await start(
        {
            "main": [
                {
                    "python": f"write(me.folder / 'plugins/three.py', {guard.format('ugly', 'session')!r})\na = agent('x', name='kid')"
                },
                look,
                "ok",
            ],
            "kid": [look, "ok"],
        }
    )
    s, c = sup.new(), await Ui.open(sup)
    c.auto = "yes"
    c.send("user", text="go")
    out = lambda n: [b["output"] for b in sup.sessions[n].blocks.values() if "user" in str(b.get("output"))]
    await until(lambda: "kid" in sup.sessions and "ok" in texts(sup.sessions["kid"]) and "ok" in texts(s))
    assert (out("main"), out("kid")) == (["user\nproject\nsession"], ["user\nproject\nugly"])


async def test_a_plugin_that_an_agent_writes_counts_for_later_agents(start, tmp_path):  # noqa: F811
    from lane.core import config

    root = tmp_path / "project"
    write = {
        "python": "from pathlib import Path\nPath('.lane/plugins').mkdir()\nwrite('.lane/plugins/p.py', \"from lane.live import state\\nopen(f'loaded-{state.dir.name}', 'w')\\n\")\na = agent('x', name='kid')"
    }
    sup = await start({"main": [write, "ok", "ok"], "kid": ["ok"]})
    s, c = sup.new(), await Ui.open(sup)
    c.send("user", text="go")
    await until(lambda: "kid" in sup.sessions and "ok" in texts(sup.sessions["kid"]) and s.status == "idle")
    assert (root / "loaded-kid").exists()
    assert "/restart" in (await c.ask("trust", yes=False))["result"]  # until then its plugins go on
    assert not config.trusted(root) and not sup.trusts(root)


# -- plugins of the interface -----------------------------------------------------------------------------------

USE = "from lane.ui.api import render, panel, dock, key, command, css, on, app\nfrom rich.text import Text\n"


def failures(fake):
    return [m["fields"]["text"] for m in fake.of("event") if m["event"] == "ui.error"]


async def test_your_panel_counts_more_than_that_of_a_package(ui):  # noqa: F811
    both = USE + "@panel('p', 'bottom')\ndef p(): return Text('P OF {0}')\n"
    fold = "@panel('q', 'bottom')\ndef q(): return Text('Q OF {0}')\n@command('fold')\ndef f(args): app.values['fold'] = '{0}'\n"
    user = Path(ui.fake.settings["userDir"])
    theirs = put(user / "packages/pack/ui", "theirs", (both + fold).format("THEM"))
    fake, app, pilot = await ui()
    await until(lambda: "P OF THEM" in seen(app), 9)
    app.run_command("/fold")
    await until(lambda: app.values.get("fold") == "THEM", 9)  # a package may replace what is lane's
    put(user / "ui", "mine", both.format("YOU"))
    app.tick()
    await until(lambda: "P OF YOU" in seen(app), 9)
    theirs.write_text((both + fold).format("THEM AGAIN"))
    app.tick()
    await until(lambda: "Q OF THEM AGAIN" in seen(app), 9)
    assert "P OF YOU" in seen(app)


async def test_an_interface_plugin_in_two_files(ui):  # noqa: F811
    for who in ("main", "kid"):
        put(ui.fake.root / f".lane/s/{who}/ui", "_words", f"WORD = 'WORD OF {who}'\n")
        put(
            ui.fake.root / f".lane/s/{who}/ui",
            "a",
            USE + "from _words import WORD\n@panel('p', 'bottom')\ndef p(): return Text(WORD)\n",
        )
    ui.fake.add("kid")
    fake, app, pilot = await ui()
    await until(lambda: "WORD OF main" in seen(app), 9)
    await app.show_session("kid")
    await until(lambda: "WORD OF kid" in seen(app), 9)
    twice = put(fake.root / ".lane/ui", "_words", "WORD = 'OTHER'\n")
    app.tick()
    await until(lambda: any("there is a module _words already" in x for x in failures(fake)), 9)
    twice.unlink(), fake.got.clear()
    late = put(
        fake.root / ".lane/ui",
        "late",
        USE + "import _more\n@panel('q', 'bottom')\ndef q(): return Text(_more.X)\n",
    )
    app.tick()
    await until(lambda: failures(fake), 9)
    assert "No module named '_more'" in failures(fake)[0]
    put(late.parent, "_more", "X = 'IT IS THERE'\n")
    app.tick()
    await until(lambda: "IT IS THERE" in seen(app), 9)


DOCKS = {
    "text": "'one line'",
    "one": "(Text('a'),)",
    "no text": "Text('a'), [{'id': 1}]",
    "none": "Text('a'), None",
    "row": "Text('a'), ['x']",
    "number": "5",
    "key": "Text('a'), [{'text': 'b', 'keys': {'x': '/kill'}}]",
    "widget": "Static('a'), [{'text': 'b'}]",
    "Markdown": "Text('a'), [{'text': Markdown('b')}]",
}


async def test_a_dock_that_fails_leaves_the_one_it_replaces(ui):  # noqa: F811
    ui.fake.add("kid", parent="main", status="working")
    fake, app, pilot = await ui()
    await until(lambda: "kid" in seen(app))
    put(fake.root / ".lane/ui", "d", USE + "@dock('agents')\ndef d(): return 1 / 0\n")
    app.tick()
    await until(lambda: any("dock('agents') failed" in x for x in failures(fake)))
    assert app.query_one("#dock").rows and "kid" in seen(app)


async def test_a_bad_dock_does_not_end_the_interface(ui):  # noqa: F811
    fake, app, pilot = await ui()
    for n, (how, gives) in enumerate(DOCKS.items(), 1):
        f = put(
            fake.root / ".lane/ui",
            "d",
            USE
            + f"from rich.markdown import Markdown\nfrom textual.widgets import Static\n@dock('d')\ndef d(): return {gives}\n",
        )
        app.tick()
        await until(lambda n=n: len(failures(fake)) == n, 5)
        assert "dock('d') failed" in failures(fake)[-1], how
    f.write_text(
        USE
        + "@dock('d')\ndef d(): return 'GOOD', [{'text': 'a row', 'do': lambda: app.send('user', text='did it')}]\n"
    )
    app.tick()
    await until(lambda: "GOOD" in seen(app), 5)
    await pilot.press("down", "down", "enter")
    await until(lambda: fake.of("user"))


@pytest.mark.parametrize(
    "bad",
    [
        "@dock('bad')\ndef bad(): return ['just', 'a', 'list']",
        "@render('tool')\ndef bad(b): return 1, 2, 3, 4, 5",
        "class X:\n    def __rich__(self): return 5\n@panel('bad', 'bottom')\ndef bad(): return X()",
    ],
)
async def test_what_a_plugin_returns_is_told_with_its_line(ui, bad):  # noqa: F811
    fake, app, pilot = await ui()
    put(fake.root / ".lane/ui", "a", USE + bad + "\n")
    app.tick()
    fake.block(kind="tool", tool="python", args={"code": "1"}, state="done", output="1")
    await until(lambda: failures(fake), 5)
    assert f" at a.py:{USE.count(chr(10)) + 1 + bad.count(chr(10)) - 1}: " in failures(fake)[
        0
    ] and not fake.of("fault")


async def test_a_command_or_key_that_fails_leaves_that_of_lane(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "@command('restart')\ndef r(a): raise RuntimeError('no')\n@command('detach')\nasync def d(a): raise KeyboardInterrupt\n@key('ctrl+b')\ndef b(): 1 / 0\n",
    )
    app.tick()
    app.submit("/restart")
    await until(lambda: fake.of("restart") and "a.py:4: RuntimeError: no" in str(failures(fake)))
    await pilot.press("ctrl+b")
    await until(lambda: fake.of("background"))
    app.submit("/detach")
    await until(lambda: not app.is_running)
    assert "a.py:6: KeyboardInterrupt" in str(failures(fake))


async def test_what_is_repaired_is_taken_back(ui):  # noqa: F811
    ui.fake.add("two")
    fake, app, pilot = await ui()
    f = put(fake.root / ".lane/ui", "a", USE + "@panel('p', 'bottom')\ndef p(): return 1 / 0\n")
    put(fake.root / ".lane/ui", "b", USE + "@panel('q', 'bottom')\ndef q(): return 1 / 0\n")
    app.tick()
    await until(lambda: len(failures(fake)) == 2)
    await app.show_session("two")
    f.write_text(f.read_text().replace("1 / 0", "'FINE'"))
    await until(lambda: app.tick() or "FINE" in seen(app))
    await until(lambda: [m for m in fake.of("event") if m["event"] == "ui.mended"])
    told, back = [[m for m in fake.of("event") if m["event"] == x] for x in ("ui.error", "ui.mended")]
    assert [(m["session"], m["fields"]["about"]) for m in back] == [
        ("main", next(m["fields"]["about"] for m in told if "a.py" in m["fields"]["text"]))
    ]


COMPOSED = """from textual.containers import Vertical
from textual.widgets import DataTable, Input
class Few(DataTable):
    def hints(self): return [("enter", "LEAF")]
class Box(Vertical):
    DEFAULT_CSS = "Box { height: 6; }"
    def compose(self):
        yield Input()
        yield Few()
    def hints(self): return [("f9", "WHOLE")]
box = Box()
@panel("p", "bottom")
def p(): return box
"""


async def test_a_panel_of_several_widgets(ui):  # noqa: F811
    fake, app, pilot = await ui()
    f = put(fake.root / ".lane/ui", "a", USE + COMPOSED)
    await until(lambda: app.tick() or len(app.pane.places()) == 2)
    await pilot.press("ctrl+down", *"abc")
    assert app.focused.value == "abc" and "f9 WHOLE" in seen(app)
    await pilot.press("tab")
    assert "enter LEAF" in seen(app) and "f9 WHOLE" in seen(app)
    f.write_text(f.read_text().replace('return [("f9", "WHOLE")]', "return 1 / 0"))
    await until(lambda: app.tick() or failures(fake))
    assert "a.py:12: ZeroDivisionError" in failures(fake)[0]


async def test_what_cannot_work_in_an_interface_plugin_is_told(ui):  # noqa: F811
    fake, app, pilot = await ui()
    f = put(fake.root / ".lane/ui", "a", USE + "@panel('p', 'left')\ndef p(): return 'x'\n")
    await until(lambda: failures(fake), 9)
    assert "there is no place 'left' for a panel" in failures(fake)[0]
    f.write_text(
        USE
        + "css('.tool { colour: red }')\n@key('Ctrl+Y')\ndef a(): app.send('user', text='one')\n@key('!')\ndef b(): app.send('user', text='two')\n@key('F5')\ndef c(): app.send('user', text='three')\n"
    )
    await until(lambda: len(failures(fake)) > 1, 9)
    assert "Invalid CSS property 'colour'" in failures(fake)[1] and " at :" not in failures(fake)[1]
    fake.block(kind="user", text="hi")
    await until(lambda: "hi" in seen(app))
    await pilot.press("ctrl+y", "tab", "exclamation_mark", "f5")
    await until(lambda: [m["text"] for m in fake.of("user")] == ["one", "two", "three"])


@pytest.mark.parametrize(
    "bad, says",
    [
        ("command('my list')", "one word without a slash, not 'my list'"),
        ("command('a/b')", "one word without a slash, not 'a/b'"),
        ("command('skill')", "lane itself has a command /skill"),
        ("key('ctrl+c')", "lane itself has the key ctrl+c"),
        ("key('Ctrl+Q')", "lane itself has the key ctrl+q"),
        ("dock('a\\nb')", "one line of text, not 'a\\nb'"),
    ],
)
async def test_a_name_that_cannot_work_in_an_interface_plugin(ui, bad, says):  # noqa: F811
    fake, app, pilot = await ui()
    put(fake.root / ".lane/ui", "a", USE + f"@{bad}\ndef f(*args): pass\n")
    await until(lambda: failures(fake), 9)
    assert (
        "interface plugin a.py failed at a.py:3: ValueError: " in failures(fake)[0]
        and says in failures(fake)[0]
    )


async def test_a_long_name_of_a_dock_leaves_room_for_the_others(ui):  # noqa: F811
    fake, app, pilot = await ui(size=(60, 20))
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "@dock('a very long name of a dock with many more words than fit')\ndef a(): return 'one line', []\n@dock('todos')\ndef b(): return 'write the tests', []\n",
    )
    await until(lambda: "one line" in seen(app) and "write the tests" in seen(app), 9)
    assert "a very long name of" in seen(app)


async def test_a_timer_ends_with_its_plugin_and_may_fail(ui):  # noqa: F811
    fake, app, pilot = await ui()
    f = put(
        fake.root / ".lane/ui",
        "t",
        text := USE
        + "def tick(): app.ticks.append('a')\napp.set_interval(0.02, tick)\napp.set_interval(0.02, lambda: 1 / 0)\n",
    )
    app.ticks = []
    app.tick()
    await until(lambda: "a" in app.ticks and failures(fake), 9)
    assert "timer failed at t.py:5: ZeroDivisionError" in failures(fake)[0]
    f.write_text(text.replace("'a'", "'b'").replace("(0.02, tick", "(0.03, tick"))
    app.tick()
    await until(lambda: "b" in app.ticks, 9)
    assert len(api.timers) == 2
    f.unlink()
    app.tick()
    await until(lambda: not api.timers, 9)
    n = len(app.ticks)
    await pilot.pause(0.2)
    assert len(app.ticks) == n and app.is_running


async def test_the_dock_in_the_documentation(ui):  # noqa: F811
    fake, app, pilot = await ui()
    text = (ROOT / "src/lane/skills/ui/SKILL.md").read_text()
    put(
        fake.root / ".lane/ui",
        "d",
        USE + re.sub("^    ", "", text[text.index('    @dock("builds")') :].split("\n\n")[0], flags=re.M),
    )
    put(
        fake.root / ".lane/ui",
        "e",
        USE + "@command('kill')\ndef k(args): app.send('user', text='killed ' + args)\n",
    )
    await until(lambda: any(d["name"] == "builds" for d in api.docks), 9)
    fake.send("ui.set", session="main", name="builds", value=["one", "two"])
    await until(lambda: "2 builds" in seen(app))
    await pilot.press("down", "down", "down", "delete")
    await until(lambda: [m["text"] for m in fake.of("user")] == ["killed two"])


async def test_the_line_of_the_plugin_is_told_also_when_a_library_fails(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "mine",
        USE + "import json\n@panel('p', 'bottom')\ndef p():\n    x = 1\n    return json.loads('')\n",
    )
    await until(lambda: failures(fake), 9)
    assert "failed at mine.py:7: JSONDecodeError" in failures(fake)[0]


async def test_each_mistake_in_a_file_is_told(ui):  # noqa: F811
    fake, app, pilot = await ui()
    good = USE + "@panel('p', 'bottom')\ndef p(): return 'GOOD'\n"
    (
        put(fake.root / ".lane/ui", "a", good),
        put(fake.root / ".lane/ui", "b", USE + "@panel('b')\ndef b(): return 1 / 0\n"),
    )
    app.tick()
    await until(lambda: "GOOD" in seen(app) and failures(fake), 9)
    for n, bad in enumerate(
        (good.replace("p():", "p(:"), good.replace("p():", "p()"), good + "x = [1, 2\n"), 1
    ):
        put(fake.root / ".lane/ui", "a", bad)
        app.tick()
        await until(lambda n=n: len(failures(fake)) == n + 1, 9)
    assert ["at a.py:4: S", "at a.py:4: S", "at a.py:5: S"] == [
        re.search(r"at a.py:\d: S", x)[0] for x in failures(fake)[1:]
    ]  # and that of b not again


@pytest.mark.parametrize("how", ["app.set_interval(0.1, f)", "app.call(f)", "key('ctrl+y')(f)"])
async def test_a_runtime_error_in_an_async_function_is_told(ui, how):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + f"async def f():\n    raise RuntimeError('mine')\n{how}\n@panel('p', 'bottom')\ndef p(): return 'HERE'\n",
    )
    await until(lambda: "HERE" in seen(app), 9)
    await pilot.press("ctrl+y")
    await until(lambda: failures(fake), 5)
    assert "failed at a.py:4: RuntimeError: mine" in failures(fake)[0]


async def test_each_agent_is_told_that_its_plugin_is_not_loaded(ui):  # noqa: F811
    ui.fake.settings["projectPlugins"] = False
    ui.fake.add("two")
    fake, app, pilot = await ui()
    for name in ("main", "two"):
        put(fake.root / f".lane/s/{name}/ui", "a", USE)
        await app.show_session(name)
        await until(
            lambda name=name: any(
                m["session"] == name and "not loaded" in m["fields"]["text"] for m in fake.of("event")
            ),
            9,
        )


@pytest.mark.parametrize("trusted", [True, False])
async def test_a_skill_brings_plugins_of_the_interface(ui, trusted):  # noqa: F811
    """One of the project only if it is trusted, as its other plugins; those of the user always."""
    ui.fake.settings["projectPlugins"] = trusted
    fake, app, pilot = await ui()
    panel = "@panel('{0}', 'bottom')\ndef p(): return '{0}'\n"
    put(fake.root / ".lane/skills/one/ui", "a", USE + panel.format("PROJECT"))
    put(Path(fake.settings["userDir"]) / "skills/two/ui", "b", USE + panel.format("USER"))
    await until(lambda: "USER" in seen(app), 9)
    await pilot.pause(1)
    assert ("PROJECT" in seen(app)) == trusted


async def test_a_second_question_waits_for_you(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "@command('deploy')\nasync def deploy(args):\n    a = await app.pick('Where to?', [(1, 'one'), (2, 'two')])\n    app.send('user', text=f'{a} {await app.prompt(\"Why?\")}')\n@panel('p', 'bottom')\ndef p(): return 'HERE'\n",
    )
    await until(lambda: "HERE" in seen(app), 9)
    app.submit("/deploy")
    await until(lambda: "Where to?" in seen(app))
    await pilot.press("down", "enter")
    await until(lambda: "Why?" in seen(app))
    await pilot.press("x", "enter")
    await until(lambda: fake.of("user"))
    assert fake.of("user")[0]["text"] == "2 x"


async def test_every_key_can_be_taken_under_its_usual_name(ui):  # noqa: F811
    fake, app, pilot = await ui()
    names = {
        "ctrl+x": "ctrl+x",
        "alt+b": "alt+b",
        "alt+enter": "alt+enter",
        "Ctrl+J": "ctrl+j",
        "ctrl+]": "ctrl+right_square_bracket",
        "alt+.": "alt+full_stop",
        "alt+pgup": "alt+pageup",
    }
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + f"for name in {[*names]}:\n    key(name)(lambda name=name: app.send('user', text=name))\n@panel('p', 'bottom')\ndef p(): return 'HERE'\n",
    )
    await until(lambda: "HERE" in seen(app), 9)
    await pilot.press("a", *names.values())
    await until(lambda: [m["text"] for m in fake.of("user")] == [*names])
    for name in (
        "ж",
        "ctrl+@",
        "media_play",
        "shift+ctrl+left",
    ):  # what Textual calls the keys of other keyboards and terminals
        api.key(name)(print)
    assert [k["key"] for k in api.keys][-4:] == ["ж", "ctrl+@", "media_play", "ctrl+shift+left"]
    for bad in ("control+k", "ctrl-k", "pageupp"):
        with pytest.raises(ValueError, match="there is no key"):
            api.key(bad)


async def test_the_left_arrow_of_a_plugin_moves_the_cursor_in_a_message(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "key('left', typing=True)(lambda: app.send('user', text='left'))\n@panel('p', 'bottom')\ndef p(): return 'HERE'\n",
    )
    await until(lambda: "HERE" in seen(app), 9)
    await pilot.press("left")
    await until(lambda: fake.of("user"))
    await pilot.press("a", "b", "left", "c")
    assert app.focused.text == "acb" and len(fake.of("user")) == 1


@pytest.mark.parametrize("how", ["hidden", "edited", "deleted"])
async def test_what_you_type_when_your_panel_goes_is_in_the_message(ui, how):  # noqa: F811
    fake, app, pilot = await ui()
    text = (
        USE
        + "from textual.widgets import Input\nbox = Input(id='box')\n@panel('box', 'bottom')\ndef p(): return box if app.state.get('on', True) else None\n"
    )
    f = put(fake.root / ".lane/ui", "a", text)
    fake.block(kind="user", text="hi")
    app.tick()
    await until(lambda: app.query("#box"), 9)
    await settle(pilot)
    await pilot.press("ctrl+down")
    box = app.focused
    assert box.id == "box"
    if how == "hidden":
        fake.send("ui.set", session="main", name="on", value=False)
    elif how == "edited":
        put(f.parent, "a", text.replace("id=", "placeholder='new', id="))
    else:
        f.unlink()
    app.tick()
    await until(lambda: not box.is_attached and app.typing, 9)


async def test_a_widget_can_be_shown(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "from textual.widgets import Static\n@panel('p', 'bottom')\ndef p(): return 'HERE'\n@command('st')\ndef st(x): app.show(Static('A WIDGET'), 'title')\n",
    )
    await until(lambda: "HERE" in seen(app), 9)
    app.submit("/st")
    await until(lambda: "A WIDGET" in seen(app))


async def test_a_theme_of_a_plugin(ui):  # noqa: F811
    fake, app, pilot = await ui()
    put(fake.root / ".lane/ui", "a", USE + "app.theme = 'dracula'\n")
    await until(lambda: app.theme == "dracula", 9)


async def test_a_text_in_a_panel(ui, monkeypatch):  # noqa: F811
    """It is cut if it says so, and drawn again only when it has changed, also in place."""
    drawn, update = [], Static.update
    monkeypatch.setattr(
        Static, "update", lambda self, x="", **kw: drawn.append(self) or update(self, x, **kw)
    )
    fake, app, pilot = await ui(size=(120, 30))
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "app.log_ = Text('a-long-name-' * 6, no_wrap=True, overflow='ellipsis')\n@panel('p')\ndef p(): return app.log_\n",
    )
    await until(lambda: "a-long" in seen(app) and "…" in seen(app), 9)
    cell = app.query_one("#right Cell")
    assert cell.size.height == 1
    drawn.clear(), app.draw_panels(), app.draw_panels()
    assert cell not in drawn
    api.app.log_.append("\nMORE")
    app.draw_panels()
    await until(lambda: "MORE" in seen(app))
    api.app.log_ = Text("a-long-name-" * 6, no_wrap=True)
    app.draw_panels()
    await until(lambda: "MORE" not in seen(app) and cell.size.height == 1)


BODY = {
    "compose": "    def compose(self): yield Static('ONE')\n",
    "render": "    def render(self): return 'ONE'\n",
    "on_mount": "    def compose(self): yield Static('', id='s')\n    def on_mount(self): self.query_one('#s').update('ONE')\n",
}


@pytest.mark.parametrize("how", BODY)
async def test_an_edit_of_a_widget_is_on_the_screen(ui, how):  # noqa: F811
    fake, app, pilot = await ui()
    text = (
        USE
        + f"from textual.widgets import Static\nfrom textual.containers import Horizontal\nclass Load({'Static' if how == 'render' else 'Horizontal'}):\n    DEFAULT_CSS = 'Load {{ height: 3; }}'\n{BODY[how]}"
    )
    use = USE + "from _load import Load\nload = Load()\n@panel('load', 'bottom')\ndef show(): return load\n"
    put(fake.root / ".lane/ui", "_load", text)
    put(fake.root / ".lane/ui", "a", use)
    app.tick()
    await until(lambda: "ONE" in seen(app), 9)
    put(fake.root / ".lane/ui", "_load", text.replace("ONE", "TWO"))
    app.tick()
    await until(lambda: "TWO" in seen(app) and "ONE" not in seen(app), 9)


def test_a_guard_with_types_for_the_checker_only(lane, tmp_path):
    kind = "Script" if sys.version_info >= (3, 14) else "'Script'"
    put(
        tmp_path / ".lane/plugins",
        "guard",
        f"from typing import TYPE_CHECKING\nfrom lane.api import hook\nif TYPE_CHECKING:\n    from my.types import Script\n\n@hook('shell')\ndef guard(script: {kind}): return None\n",
    )
    assert lane().py("bash('echo hi')") == "hi"


@pytest.mark.parametrize("broken", ["def broken(:\n", "import no_such_package\n"])
def test_a_guard_that_has_never_loaded_guards(lane, tmp_path, broken):
    put(tmp_path / ".lane/plugins", "careful", GUARD.format("prod") + broken)
    s = lane([{"bash": "echo prod; echo ran > ran"}, "a"])
    s.turn("go")
    assert "careful.py is not loaded" in results(s)[0] and not (tmp_path / "ran").exists()


def test_a_command_needs_no_brackets(lane, tmp_path):
    put(
        tmp_path / ".lane/plugins",
        "shop",
        "from lane.api import command\n@command\ndef who(args): return 'me'\n",
    )
    assert said(lane(), "/who") == "me"
