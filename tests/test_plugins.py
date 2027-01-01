"""Plugins as somebody who writes them sees them: docs/from-pi.md, src/lane/skills/ui/SKILL.md, and what goes wrong on the way."""

import os
import re
import sys
import time
from pathlib import Path

import pytest
from rich.text import Text
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import Ui, start, texts, until  # noqa: F401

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
def context(messages): messages[-1].update(content="seen"); return [*messages, {"role": "user", "content": "(note)"}]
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
    assert s.messages[1]["content"] == "go"  # what the model gets changes nothing in the conversation
    assert s.requests[0]["messages"][-2]["content"] == "seen"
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
    s.script[:] = [{"python": "import time; time.sleep(30)"}]
    s.wire.send("user", text="long")
    s.wait_for(lambda: any("sleep(30)" in str(b.get("args")) for b in s.blocks.values()))
    s.wire.send("command", line="/abort")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 5)
    said(s, "/short")
    assert [m["content"] for m in s.messages][1:] == ["IN SHORT"]


def test_the_example_of_a_provider_works(tmp_path):
    from lane.providers import Registry

    put(tmp_path / "providers", "local", (ROOT / "examples/providers/local.py").read_text())
    models = Registry(tmp_path)
    m = models.find("local/my-model")
    assert not models.problems and (m["baseUrl"], m["contextWindow"], models.key(m)) == (
        "http://127.0.0.1:8080/v1",
        32000,
        "none",
    )


# -- plugins of a session --------------------------------------------------------------------------------------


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
    s.wait_for(lambda: len(errors()) == 2 and "not loaded" in s.py(INBOX))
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


def test_a_guard_that_you_stop_has_not_said_yes_and_goes_on_guarding(lane, tmp_path):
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
    s = lane([push, push, "ok"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text())
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent))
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


def test_a_guard_that_fails_says_where_it_is_and_how_it_goes_on(lane, tmp_path):
    bodies = {
        "return call['nope']": 4,
        "raise SystemExit(1)": 4,
        "return 5": 2,
    }  # a value has no line of its own
    s = lane([RUN, "a"] * 4)
    for body, line in bodies.items():
        text = f"from lane.api import hook\n@hook('tool.call')\ndef careful(call):\n    {body}\n"
        guard = put(tmp_path / ".lane/plugins", "careful", text)
        s.turn("go")
        said = results(s)[-1]
        assert f"the guard careful failed at .lane/plugins/careful.py:{line} (" in said, body
        assert "by the user" in said and not (tmp_path / "ran").exists()
    s.run("bash", "rm .lane/plugins/careful.py")  # it does not hold up what you run yourself
    assert not guard.exists()
    s.turn("again")
    assert "blocked" not in results(s)[-1] and (tmp_path / "ran").read_text() == "x"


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


def test_you_are_told_of_a_rule_that_never_returns_when_more_waits_for_it(lane):
    s = lane()
    s.py(
        "loop.patience = 0.2\nimport time\ndef f(e=None):\n    open('ran', 'a').write('x')\n    time.sleep(60)\nloop.on('mine', f)"
    )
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


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("tool.call", "raise KeyError(1)"),
        ("shell", "time.sleep(60)"),
        ("write", "raise Block('no')"),
        ("tool.call", "ask('Sure?')"),
    ],
)
def test_only_a_no_of_a_guard_holds_up_what_you_run_yourself(lane, tmp_path, name, body):
    """Else you could not remove a broken one from inside lane."""
    put(
        tmp_path / ".lane/plugins",
        "guard",
        f"import time\nfrom lane.api import Block, ask, hook\nfrom lane.live import state\nstate.loop.patience = 0.5\n"
        f"@hook({name!r})\ndef guard(x):\n    {body}\n",
    )
    s = lane()
    s.handlers["ask"] = lambda m: time.sleep(1) or {"answer": "yes"}  # as long as you think does not count
    (s.run("bash", "echo x > mine") if name == "shell" else s.py("open('mine', 'w').write('x')"))
    assert (tmp_path / "mine").exists() == ("no" not in body)
    assert ("goes on without it" in str(texts(s, "notice"))) == ("KeyError" in body or "sleep" in body)


BROKEN = "from lane.api import hook\n@hook('shell')\ndef careful(script): raise KeyError('x')\n"


def test_an_agent_does_not_get_past_a_broken_guard_with_your_help(lane, tmp_path):
    """What it has left behind runs while you run something, or because of it, and is not yours."""
    put(tmp_path / ".lane/plugins", "careful", BROKEN)
    agent = """import asyncio, threading, time
from lane.api import hook, loop
tried = []
def go(how):
    tried.append(how)
    bash(f'touch slipped-{how}')
async def task():
    await asyncio.sleep(0.4)
    go('task')
def thread():
    time.sleep(0.5)
    go('thread')
@hook('write')
def write(file): go('write')
loop.on('mine', lambda e: go('rule'))
threading.Thread(target=thread).start()
t = asyncio.create_task(task())
await asyncio.sleep(0)"""
    s = lane([{"python": agent}, "a"])
    s.turn("go")
    for yours in (
        "open('u.txt', 'w').write('1')",
        "loop.emit('mine')",
        "import asyncio; await asyncio.sleep(1)",
    ):
        s.py(yours)
    s.wait_for(lambda: s.py("{*tried} == {'task', 'thread', 'write', 'rule'}") == "True")
    time.sleep(0.3)
    assert not [*tmp_path.glob("slipped*")]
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


def test_two_plugins_with_the_same_names(lane, tmp_path):
    """Of a command and a tool that of the last one counts, and that of the other when it is gone. Renderers work one after the other."""
    a, b = (
        put(
            tmp_path / ".lane/plugins",
            n,
            f"""from lane.api import add_tool, command, render
@command('who')
def who(): 'help {n}'; return 'from {n}'
@add_tool
def look(): 'from {n}'; return '{n}'
@render('tool')
def f(b): return {{**b, '{n}': 1}}
""",
        )
        for n in "ab"
    )
    s = lane([{"python": "1"}, "ok"])
    s.turn("go")
    last = [b for b in s.blocks.values() if b["kind"] == "tool"][-1]
    assert (last.get("a"), last.get("b")) == (1, 1)

    def known():
        s.turn("go")
        commands = [m["value"] for m in s.sent if m["op"] == "ui.set" and m["name"] == "commands:main"][-1]
        return said(s, "/who"), commands.get("who"), [t["description"] for t in s.requests[-1]["tools"][1:]]

    assert known() == ("from b", "help b", ["from b"])
    b.unlink(), s.py("1"), s.py("1")
    assert known() == ("from a", "help a", ["from a"])
    a.unlink(), s.py("1"), s.py("1")
    assert known() == ("no command /who", None, [])


def test_commands_that_could_never_run_and_that_fail_are_told(lane, tmp_path):
    d, text = tmp_path / ".lane/plugins", "from lane.api import command\n"
    put(d, "words", f"{text}@command('two words', 'mine')\ndef f(args): pass\n")
    put(d, "own", f"{text}@command('cap', 'mine')\ndef f(args): pass\n")
    put(
        d,
        "shop",
        f"{text}@command\ndef who(args): return 'me'\n@command('end')\ndef end(): raise SystemExit(3)\n"
        "@command('wrong', 'as in the interface')\ndef wrong(a, b): pass\n",
    )
    s = lane()
    told = s.py(INBOX)
    assert "plugins/words.py not loaded" in told and "one word without a slash, not 'two words'" in told
    assert "plugins/own.py not loaded" in told and "lane itself has a command /cap" in told
    assert said(s, "/who") == "me" and said(s, "/end").endswith("SystemExit: 3")
    assert "missing 1 required positional argument: 'b'" in said(s, "/wrong")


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
    write = f"write(me.folder / 'plugins/guard.py', {GUARD.format('push')!r})"
    assert "no push" in s.py(f"{write}\nbash('echo push')")  # it counts in the next line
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


GUARD = "from lane.api import Block, hook\n@hook('shell')\ndef guard(script):\n    if {0!r} in script: raise Block('no {0}')\n"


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
from typing import TYPE_CHECKING, Literal, TypedDict
from lane.api import add_tool, hook
if TYPE_CHECKING:
    from my.types import Script
class Bug(TypedDict):
    line: int
@add_tool
def look(n: int, names: list[str], how: str | None = None, x: Literal['a', 'b'] = 'a', y=1, bugs: list[Bug] = (), other: Exception = None):
    'Look.'
    return f'{n + 1} {names}'
@hook('tool.call')
def guard(call: Script): return None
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


def test_what_moves_from_a_cell_to_a_file_does_not_run_twice(lane):
    """Nor is it back as it was in the cell after a change there and a restart."""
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
    s.py("_ = edit(me.folder / 'plugins/zaps.py', 'got.append(s)', 'got.append(s * 2)')")
    s.proc.kill(), s.proc.wait()
    s = lane(restarted="test")
    s.py("bash('true'); loop.emit('zap')")
    s.wait_for(lambda: s.py("import zaps; zaps.got") == "['truetrue', 'zap']")
    assert s.py("len(loop.timers), len(loop.rules)") == "(1, 1)" and "not be restored" not in s.py(INBOX)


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
    assert list(root.glob("loaded-*-kid"))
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


async def test_a_bad_dock_does_not_end_the_interface(ui):  # noqa: F811
    """And leaves the one that it replaces."""
    ui.fake.add("kid", parent="main", status="working")
    fake, app, pilot = await ui()
    await until(lambda: "kid" in seen(app))
    good = "'GOOD', [{'text': 'a row', 'do': lambda: app.send('user', text='did it')}]"
    docks = (
        ("agents", "1 / 0"),
        ("d", "'one line'"),
        ("d", "Text('a'), [{'text': 'b', 'keys': {'x': '/kill'}}]"),
        ("d", good),
    )
    for n, (name, gives) in enumerate(docks, 1):
        put(fake.root / ".lane/ui", "d", f"{USE}@dock({name!r})\ndef d(): return {gives}\n")
        app.tick()
        if gives != good:
            await until(lambda n=n: len(failures(fake)) == n)
            assert f"dock({name!r}) failed" in failures(fake)[-1]
            assert app.query_one("#dock").rows and "kid" in seen(app)
    await until(lambda: "GOOD" in seen(app))
    app.query_one("#dock").focus()
    await pilot.press("end", "enter")
    await until(lambda: fake.of("user"))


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
    app.tick()
    await until(lambda: failures(fake))
    assert "a.py:3: ValueError: there is no place 'left' for a panel" in failures(fake)[0]
    names = {"Ctrl+Y": "ctrl+y", "ctrl+]": "ctrl+right_square_bracket", "alt+.": "alt+full_stop", "F5": "f5"}
    f.write_text(
        f"{USE}css('.tool {{ colour: red }}')\nfor name in {[*names]}:\n    key(name)(lambda name=name: app.send('user', text=name))\n"
    )
    app.tick()
    await until(lambda: len(failures(fake)) > 1)
    assert "Invalid CSS property 'colour'" in failures(fake)[1] and " at :" not in failures(fake)[1]
    await pilot.press(*names.values())
    await until(lambda: [m["text"] for m in fake.of("user")] == [*names])
    for add, name, says in (
        (api.command, "my list", "one word without a slash, not 'my list'"),
        (api.command, "skill", "lane itself has a command /skill"),
        (api.key, "Ctrl+C", r"lane itself has the key ctrl\+c"),
        (api.key, "ctrl-k", "there is no key"),
        (api.dock, "a\nb", "one line of text"),
    ):
        with pytest.raises(ValueError, match=says):
            add(name)(print)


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


async def test_each_mistake_in_a_file_is_told(ui):  # noqa: F811
    """With its line in the plugin, also if a library fails, or what it returns cannot be shown."""
    text = f"""{USE}import json
@panel('p', 'bottom')
def p():
    return json.loads('')  # 6
@dock('bad')  # 7
def d(): return ['just', 'a', 'list']
@render('tool')  # 9
def r(b): return 1, 2, 3, 4, 5
class X:
    def __rich__(self): return 5
@panel('x', 'bottom')  # 13
def x(): return X()
async def f():
    raise RuntimeError('mine')  # 16
async def g():
    raise RuntimeError('mine')  # 18
app.set_interval(0.1, f)
app.call(g)
@key('ctrl+y')
def k(): 1 / 0  # 22
"""
    fake, app, pilot = await ui()
    put(fake.root / ".lane/ui", "a", text)
    app.tick()
    fake.block(kind="tool", tool="python", args={"code": "1"}, state="done", output="1")
    await until(lambda: len(failures(fake)) >= 6)
    await pilot.press("ctrl+y")
    lines = lambda: {int(re.search(r" at a\.py:(\d+): ", x)[1]) for x in failures(fake)}
    await until(lambda: lines() == {6, 7, 9, 13, 16, 18, 22})
    assert not fake.of("fault")
    fake.got.clear()
    for line, bad in {5: text.replace("p():", "p(:"), 23: text + "x = [1, 2\n"}.items():
        put(fake.root / ".lane/ui", "a", bad)
        app.tick()
        await until(lambda line=line: any(f"at a.py:{line}: SyntaxError" in x for x in failures(fake)))


@pytest.mark.parametrize("trusted", [True, False])
async def test_a_skill_brings_plugins_of_the_interface(ui, trusted):  # noqa: F811
    """One of the project only if it is trusted, as its other plugins; those of the user always."""
    ui.fake.settings["projectPlugins"] = trusted
    fake, app, pilot = await ui()
    panel = "@panel('{0}', 'bottom')\ndef p(): return '{0}'\n"
    put(fake.root / ".lane/skills/one/ui", "a", USE + panel.format("PROJECT"))
    put(Path(fake.settings["userDir"]) / "skills/two/ui", "b", USE + panel.format("USER"))
    app.tick()
    await until(lambda: "USER" in seen(app))
    app.tick()
    await settle(pilot)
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


async def test_what_you_type_when_your_panel_goes_is_in_the_message(ui):  # noqa: F811
    fake, app, pilot = await ui()
    text = "from textual.widgets import Input\nbox = Input(id='box')\n@panel('box', 'bottom')\ndef p(): return box if app.state.get('on', True) else None\n"
    put(fake.root / ".lane/ui", "a", USE + text)
    fake.block(kind="user", text="hi")
    app.tick()
    await until(lambda: app.query("#box"))
    await settle(pilot)
    await pilot.press("ctrl+down")
    box = app.focused
    assert box.id == "box"
    fake.send("ui.set", session="main", name="on", value=False)
    await until(lambda: not box.is_attached and app.typing)
    await pilot.press("x")
    assert app.query_one("#prompt").text == "x"


async def test_a_text_in_a_panel(ui):  # noqa: F811
    """It is cut if it says so, and a change in place is seen."""
    fake, app, pilot = await ui(size=(120, 30))
    put(
        fake.root / ".lane/ui",
        "a",
        USE
        + "app.log_ = Text('a-long-name-' * 12, no_wrap=True, overflow='ellipsis')\n@panel('p')\ndef p(): return app.log_\n",
    )
    app.tick()
    app.run_command("/show p")
    await until(lambda: "a-long" in seen(app) and "…" in seen(app))
    assert seen(app).count("a-long-") < 12
    app.log_.append("\nMORE")
    app.draw_panels()
    await until(lambda: "MORE" in seen(app))
    app.log_ = Text("SHORT")
    app.draw_panels()
    await until(lambda: "MORE" not in seen(app) and "SHORT" in seen(app))


BODY = {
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


def test_a_guard_that_has_never_loaded_guards(lane, tmp_path):
    """But not what you run yourself."""
    s = lane([{"bash": "echo prod; echo ran > ran"}, "a"] * 2)
    for broken in "def broken(:\n", "import no_such_package\n":
        put(tmp_path / ".lane/plugins", "careful", GUARD.format("prod") + broken)
        s.turn("go")
        assert "careful.py is not loaded" in results(s)[-1] and not (tmp_path / "ran").exists()
    assert s.py("bash('echo prod')") == "prod"
