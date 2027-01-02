"""The command itself, in a real terminal (a pty) and without one, as in scripts."""

import asyncio
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import folder_of, listed
from rich.cells import cell_len

from lane import cli
from lane.client import Client
from lane.core import procs


@pytest.fixture
def place(tmp_path):
    run = tempfile.mkdtemp(prefix="lane-", dir="/tmp")  # socket paths must be short
    (tmp_path / "home").mkdir(), (tmp_path / "p/.git").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_KEY") and k not in ("VIRTUAL_ENV",)}
    env |= {
        "LANE_HOME": str(tmp_path / "home"),
        "XDG_RUNTIME_DIR": run,
        "LANE_NO_DESKTOP": "1",
        "TERM": "xterm-256color",
    }
    (tmp_path / "home/settings.json").write_text(json.dumps({"python": [sys.executable]}))
    yield tmp_path / "p", env
    subprocess.run(
        [sys.executable, "-m", "lane.cli", "stop"],
        cwd=tmp_path / "p",
        env=env,
        capture_output=True,
        timeout=15,
    )
    shutil.rmtree(run)


class Term:
    def __init__(self, args, cwd, env, start=("-m", "lane.cli"), trust=True):
        """trust: you have been in this folder before and said that you trust it."""
        if trust:
            f = Path(env.get("LANE_HOME") or f"{env['HOME']}/.config/lane") / "trust.json"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"projects": [str(Path(cwd).resolve())]}))
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            signal.signal(
                signal.SIGINT, signal.SIG_DFL
            )  # what runs in the background of a shell ignores it, and hands that on
            os.chdir(cwd)
            os.execvpe(sys.executable, [sys.executable, "-P", *start, *args], env)
        import fcntl
        import struct

        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.out = ""

    def until(self, text, timeout=30):
        """What comes behind it stays for the next one: nothing is drawn twice."""
        end = time.time() + timeout
        while text not in (plain := re.sub(r"\x1b\[[0-9;?<>=]*[A-Za-z]", "", self.out)):
            assert time.time() < end, f"no {text!r} in {self.out[-1500:]!r}"
            if select.select([self.fd], [], [], 0.2)[0]:
                try:
                    self.out += os.read(self.fd, 65536).decode(errors="replace")
                except OSError:
                    raise AssertionError(f"ended without {text!r}: {self.out[-1500:]!r}") from None
        self.out = plain.partition(text)[2]

    def all(self, last, timeout=30):
        """All that came since the last until(), with every escape, up to `last`."""
        end = time.time() + timeout
        while last not in self.out:
            assert time.time() < end, f"no {last!r} in {self.out[-1500:]!r}"
            if select.select([self.fd], [], [], 0.2)[0]:
                self.out += os.read(self.fd, 65536).decode(errors="replace")
        return self.out

    def type(self, text):
        os.write(self.fd, text.encode())

    def end(self, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if select.select([self.fd], [], [], 0.1)[0]:
                try:
                    os.read(self.fd, 65536)
                except OSError:
                    pass
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                return os.waitstatus_to_exitcode(status)
        raise AssertionError("still running")


def kept(place, name, text):
    """Wait until the conversation `name` has this text in its folder."""
    end = time.time() + 20
    while not any(text in f.read_text() for f in folder_of(place[0], name).glob("*.jsonl")):
        assert time.time() < end, f"no {text!r} in {name}"
        time.sleep(0.05)


def lane(place, *args, **kw):
    return subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", *args],
        cwd=place[0],
        env=place[1],
        capture_output=True,
        text=True,
        timeout=30,
        **kw,
    )


def test_the_editor_gets_the_terminal_as_it_was(place, tmp_path):
    (ed := tmp_path / "ed.sh").write_text(
        '#!/bin/bash\nread -p "editor> " x\necho "GOT $x"; echo "$x" > "$1"\n'
    )
    ed.chmod(0o755)
    t = Term([], place[0], {**place[1], "EDITOR": str(ed)})
    t.until("no model")
    t.type("draft\x07")
    t.until("editor> ")
    t.type("written there\r")
    t.until("GOT written there")
    t.until("written there")  # in the message
    t.type("\x03")  # not into the message
    t.until("? keys")
    t.type("/detach\r")
    assert t.end() == 0


def test_a_closed_terminal_keeps_what_you_had_not_sent(place):
    t = Term([], *place)
    t.until("no model")
    t.type("half a thought")
    t.until("half a thought")
    os.close(t.fd)  # as when ssh breaks
    end = time.time() + 20
    while not list((place[0] / ".lane").glob("unsent-*.json")):
        assert time.time() < end, "nothing was kept"
        time.sleep(0.05)
    os.waitpid(t.pid, 0)
    t = Term([], *place)
    t.until("half a thought")
    t.type("\x03/quit\r")
    assert t.end() == 0


def test_work_by_hand_detach_attach_continue(place):
    cwd, env = place
    t = Term([], cwd, env | {"COLUMNS": "60", "LINES": "20"})
    t.until("─" * 110), t.until("no model")  # as wide as the window, whatever the environment says
    t.type(">x = 6*7; x\r")
    t.until("> x = 6*7; x")
    t.type("/detach\r")
    assert t.end() == 0
    assert str(cwd) in lane(place, "ls").stdout
    t = Term([], *place)  # attaches to the same one
    t.until("> x = 6*7; x")
    t.type(">y = x + 1000; print(y)\r")
    t.until("print(y)")
    t.type("\x0f")  # unfold tool calls
    t.until("1042")
    t.type("/quit\r")
    assert t.end() == 0
    assert lane(place, "ls").stdout == ""
    t = Term(["-c"], *place)  # with several that were open, see test_all_that_was_open
    t.until("x = 6*7; x")
    t.type("/quit\r")
    t.end()


def test_choose_a_conversation(place):
    t = Term([], *place)
    t.until("no model")
    t.type("the first one\r")
    t.until("the first one")
    t.type("/new exp\r")
    t.until("exp idle")
    t.type("the second one\r")
    t.until("the second one")
    kept(place, "main", "the first one"), kept(place, "exp", "the second one")
    t.type("/quit\r")
    t.end()
    t = Term(["-r"], *place)
    t.until("the second one")
    t.type("first\r")  # as fast as it goes
    t.until("main asleep")  # where the message was found
    assert lane(place, "@main", "and more").returncode == 0
    kept(place, "main", "and more")
    t.type("\x03\x03\x03")
    t.end()
    # the other one is still among those that `lane -c` opens
    assert {*listed(place[0])[0]} == {"main", "exp"}


def test_run_without_a_model_says_what_to_do(place):
    r = lane(place, "run", "hello", stdin=subprocess.DEVNULL)
    assert r.returncode == 3 and "lane models" in r.stderr and r.stderr.count("\n") == 1
    assert lane(place, "ls").stdout == ""


# -- lane run, with the fake model ---------------------------------------------------------------------------------


@pytest.fixture
def run(model, tmp_path):
    """run(*args, input="") in the project; the environment is that of the test, see fake.py."""

    def run(*args, input="", **kw):
        return subprocess.run(
            [sys.executable, "-P", "-m", "lane.cli", "run", *args],
            cwd=tmp_path / "project",
            capture_output=True,
            text=True,
            input=input,
            timeout=60,
            **kw,
        )

    return run


def test_run_prints_the_answer_and_nothing_else(model, run):
    model.script["run"] = [{"python": "x = 1"}, "It is `one`."]
    r = run("what", "is $(x)?", input="a\u2028b\n")
    assert (r.returncode, r.stdout, r.stderr) == (0, "It is `one`.\n", "")
    assert model.requests[0]["messages"][1]["content"] == "what is $(x)?\n\n<input>\na\u2028b\n\n</input>"
    # agents make blocks as they like
    odd = "from lane.live.display import block\nblock('notice', text=5), block('notice', title=['a']), block('tool', tool=['x'], args='no', seconds='2 s')"
    model.script["run"] = [{"python": "%%bash\necho no luck; false"}, {"python": odd}, "fixed"]
    r = run("-v", "-c", "--", "--json", "and fix it")
    assert r.returncode == 0 and r.stdout == "fixed\n" and "is a new one" in r.stderr.split("\n")[0]
    assert "\n✗ $ echo no luck; false: no luck [exit 1]\n" in r.stderr and "✓ ['x'] no\n" in r.stderr
    assert "It is `one`." in model.text() and "--json and fix it" in model.text()
    model.script["run-2"] = ["seen"]
    r = run(input="\n".join(map(str, range(90_000))))  # without words it is the task
    assert r.stdout == "seen\n" and "shortened" in r.stderr and r.stderr.count("\n") == 1
    assert any(r["messages"][1]["content"].startswith("0\n1\n") for r in model.requests)


def test_run_as_json(model, run, tmp_path):
    model.script["run"] = [{"python": "print(agent('look', name='kid').wait(20))"}, '```json\n{"n": 3}\n```']
    model.script["kid"] = ["found"]
    schema = tmp_path / "s.json"
    schema.write_text('{"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}')
    r = run("--json", "--schema", str(schema), "count")
    *blocks, last = map(json.loads, r.stdout.splitlines())
    assert last == {
        "kind": "result",
        "ok": True,
        "answer": '```json\n{"n": 3}\n```',
        "data": {"n": 3},
        "cost": pytest.approx(0.006),
        "tokens": {"input": 3000, "cached": 0, "written": 0, "output": 300},
        "session": "run",
    }
    assert {b["session"] for b in blocks} == {"run", "kid"}
    assert not any(b.get("state") == "running" for b in blocks)
    model.script["*"] = ["no", '{"n": 4}', "no", "no", "no"]
    assert run("--schema", schema.read_text(), "count").stdout == '{"n": 4}\n'
    r = run("--schema", str(schema), "--json", "count")
    assert r.returncode == 1 and "not JSON" in r.stderr
    assert json.loads(r.stdout.splitlines()[-1])["ok"] is False


@pytest.mark.parametrize(
    "args, code, says",
    [
        (["--cap", "0.001", "x"], 4, "spending cap"),
        (["-m", "anthropic/claude-sonnet-5", "x"], 3, "ANTHROPIC_API_KEY"),
        (["x"], 3, "nonsense-9"),  # the model of the settings
    ],
)
def test_run_exit_codes(model, run, tmp_path, args, code, says):
    if says == "nonsense-9":
        f = tmp_path / "home/settings.json"
        f.write_text(json.dumps(json.loads(f.read_text()) | {"defaultModel": says}))
    r = run(*args)
    assert r.returncode == code and says in r.stderr and r.stderr.count("\n") == 1 and r.stdout == "", r


def test_what_is_wrong_with_the_command_itself(model, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path / "project")
    for args, says in (
        (["run"], "nothing to do"),
        (["run", "-c", "x"], "no run to continue"),
        (["run", "--cap", "-1", "x"], "dollars"),
        (["run", "--timeout", "soon", "x"], "10m"),
        (["run", "-C", "nowhere", "x"], "no folder nowhere"),
        (["run", "--schema", "nofile", "x"], "nofile"),
        (["run", "--schema", '{"type": "nonsense"}', "x"], "nonsense"),
        (["run", "--port", "1", "x"], "`lane serve`"),
        (["stop", "/some/where"], "-C DIR"),
        ([], "lane run"),  # no terminal
    ):
        with pytest.raises(SystemExit) as e:
            cli.main(args)
        said = capsys.readouterr().err
        assert e.value.code == 2 and says in said and said.count("\n") == 1, (args, said)
    assert not model.requests and not cli.running()


@pytest.mark.parametrize("how, code", [("--timeout=3", 4), (signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_an_answer_that_is_there_is_not_lost(model, tmp_path, how, code):
    """The agent has left a server running, so the command does not end by itself; the server ends with it."""
    model.script["run"] = [
        {"python": "bg(bash, 'echo $$ > pid; exec sleep 45679', name='server')"},
        "The server is up.",
    ]
    normal = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
    args = ["--json", how] if isinstance(how, str) else []
    p = subprocess.Popen(
        [sys.executable, "-P", "-m", "lane.cli", "run", *args, "x"],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=normal,
    )
    kept((tmp_path / "project",), "run", "The server is up.")
    if not args:
        p.send_signal(how)
    out, err = p.communicate(timeout=20)
    assert p.returncode == code and err.count("\n") <= 2, err  # what it waits for, and why it ends
    if args:
        last = json.loads(out.splitlines()[-1])
        assert (last["kind"], last["ok"], last["answer"]) == ("result", False, "The server is up.")
        assert last["error"] in err and last["cost"] > 0
    else:
        assert out == "The server is up.\n"
    assert not procs.look(int((tmp_path / "project/pid").read_text()))[0].strip("Z")


def patient(tmp_path):
    """With settings that try a failed call again."""
    f = tmp_path / "home/settings.json"
    f.write_text(
        json.dumps(
            json.loads(f.read_text()) | {"retry": {"enabled": True, "maxRetries": 3, "baseDelayMs": 100}}
        )
    )


def test_run_says_why_nothing_comes(model, run, tmp_path):
    patient(tmp_path)
    model.script["run"] = [
        {"status": 429, "text": "quota used up", "headers": {"retry-after": "30"}},
        "never",
    ]
    r = run("--timeout", "2", "--json", "x")
    note, last = r.stderr.splitlines()
    assert r.returncode == 4 and "quota used up" in note and "quota used up" in last and "within 2 s" in last
    assert [b["kind"] for b in map(json.loads, r.stdout.splitlines()) if "quota used up" in str(b)] == [
        "notice",
        "result",
    ]


def test_run_says_that_nobody_can_allow_a_server(model, run, tmp_path):
    """Nobody can allow the project's server here: the user reads that on stderr, and the agent that it need not try again."""
    (tmp_path / "project/.mcp.json").write_text(
        '{"mcpServers": {"its": {"command": "touch", "args": ["ran"]}}}'
    )
    model.script["*"] = [{"python": "mcp.its.tools()"}, "without it"]
    r = run("x")
    assert (r.returncode, r.stdout) == (0, "without it\n") and "MCP server its touch ran" in r.stderr
    assert "nobody can answer here" in model.text() and "lane mcp add" in model.text()
    assert not (tmp_path / "project/ran").exists()


def test_run_says_what_of_the_project_it_does_not_use(model, run, tmp_path):
    """It may be a guard."""
    its = tmp_path / "project/.lane"
    (its / "plugins").mkdir(parents=True)
    (its / "plugins/guard.py").touch()
    r = run("x")
    assert ".lane/plugins/guard.py; /trust in lane to use it" in r.stderr and r.stdout == "done\n"
    (tmp_path / "home/trust.json").write_text(json.dumps({"projects": [str(tmp_path / "project")]}))
    (its / "settings.json").write_text("{ broken")
    r = run("x")
    assert "settings.json" in r.stderr and "not used" in r.stderr and r.stdout == "done\n"


def test_run_in_a_terminal(model, tmp_path):
    """The answer as it is written, and what goes on in lines of its own."""
    patient(tmp_path)
    wide = f"x = '{'日本語' * 30}'; bg(bash, 'until test -e go; do sleep 0.05; done', name='server')"
    model.script["run"] = [
        {"say": "The slowest tests are test_a and test_b.", "finish": "drop"},
        {"python": wide},
        {"after": 0.7, "say": "It runs\x1b[31m.\n\nFor now"},
        "It has ended.",
    ]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    t.until("… starting"), t.until("… thinking")
    lines = [
        re.sub(r"\x1b\[[0-9;]*[A-Za-z]|.*\r(?!$)", "", x) for x in t.all("waiting for server").split("\n")
    ]
    half = next(i for i, x in enumerate(lines) if x.startswith("The slowest"))
    assert "Trying again" in lines[half + 1]
    [step] = (x for x in lines if x.startswith("✓ > x = '日本"))
    assert cell_len(step.strip()) < 120 and step.strip().endswith("…")
    assert "It runs[31m.\r\n\r\nFor now\r\n" in t.out
    (tmp_path / "project/go").touch()
    t.until("It has ended."), t.until("$0.0")
    assert t.end() == 0


def test_steps_of_others_do_not_tear_the_answer(model, tmp_path):
    text = "They are at work and I go on when they report, which can take a while."
    model.script["run"] = [{"python": "agent('look', name='kid')"}, {"say": text, "pace": 50}, "All done."]
    model.script["kid"] = [{"python": "1 + 1"}, {"python": "%%bash\nsleep 0.2"}, {"python": "2 + 2"}, "found"]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = t.all("$0.0")
    assert t.end() == 0
    assert out.count(text) == 1 and out.index(text) < out.index("✓ kid: $ sleep 0.2") < out.index("All done.")


def test_run_when_the_answer_goes_nowhere(model, tmp_path):
    def sh(script: str) -> tuple[int, str]:
        r = subprocess.run(
            ["bash", "-c", script, sys.executable],
            cwd=tmp_path / "project",
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        return r.returncode, r.stderr

    assert sh('"$0" -P -m lane.cli run --json x | true; exit ${PIPESTATUS[0]}') == (1, "")
    if sys.platform == "linux":
        code, says = sh('"$0" -P -m lane.cli run x > /dev/full')
        assert code == 1 and "No space left" in says and says.count("\n") == 1


@pytest.mark.parametrize("where", ["2>&-", "2> >(head -1)"])
def test_steps_that_cannot_be_shown_cost_nothing(model, tmp_path, where):
    model.script["run"] = [{"bash": "echo x > a1"}, {"bash": "echo x > a2"}, "the answer"]
    r = subprocess.run(
        ["bash", "-c", f'"$0" -P -m lane.cli run -v x {where}', sys.executable],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0 and "the answer\n" in r.stdout and (tmp_path / "project/a2").exists(), r


def test_the_time_limit_holds_while_stdin_is_open(model, tmp_path):
    p = subprocess.Popen(
        [sys.executable, "-P", "-m", "lane.cli", "run", "--json", "--timeout", "0.5", "x"],
        cwd=tmp_path / "project",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    p.stdin.write(b"a part"), p.stdin.flush()
    assert (
        p.wait(10) == 4
        and b"stdin had not ended after 0.5 s" in p.stderr.read()
        and not json.loads(p.stdout.read())["ok"]
        and not model.requests
    )
    p.stdin.close(), p.stdout.close(), p.stderr.close()


def test_two_runs_in_one_terminal(model, tmp_path):
    """Both answers stay on the screen, although one of them shows what goes on now and takes that away again."""
    slow = [{"bash": "touch begun; until test -e go; do sleep 0.05; done", "wait": 60}, "answer one"]
    model.script["*"] = [lambda body: slow.pop(0) if "slow" in str(body) else "answer two"] * 3
    two = "'{0}' -P -m lane.cli run slow & until test -e begun; do sleep 0.02; done; '{0}' -P -m lane.cli run fast; touch go; wait"
    script = f"import os; os.execvp('bash', ['bash', '-c', {two.format(sys.executable)!r}])"
    t = Term([], tmp_path / "project", os.environ, ("-c", script))
    t.all("$0.0", 60), t.all("answer one")
    out = t.out
    assert t.end() == 0
    for answer in ("answer one", "answer two"):
        assert out.count(answer) == 1 and "\x1b[K" not in out.partition(answer)[2].partition("\n")[0], out


def test_a_run_while_another_lane_is_ending(model, run, tmp_path):
    socket = cli.start(tmp_path / "project", {}, False)
    model.script["main"] = [{"bash": "trap '' TERM INT HUP; touch begun; sleep 30", "wait": 60}]

    async def end():
        c = await Client.open(socket)
        await c.ask("new", name="main"), await c.ask("user", session="main", text="go")
        while not (tmp_path / "project/begun").exists():
            await asyncio.sleep(0.02)
        c.send("quit")
        async for m in c:
            if m["op"] == "ending":
                return c.writer.close()

    asyncio.run(end())
    model.script["*"] = ["here"]
    r = run("x")
    assert (r.returncode, r.stdout) == (0, "here\n"), r
    assert (
        cli.start(tmp_path / "project", {}, False) != socket
    )  # and a window waits until the old one is gone
    lane((tmp_path / "project", os.environ), "stop")


def test_run_beside_a_running_lane(model, run, tmp_path):
    """It is used, unless a sandbox was asked for; going on at once works too."""
    socket = cli.start(tmp_path / "project", {}, False)
    try:
        model.script["run"] = ["one", "two"]
        assert run("x").stdout == "one\n" and run("-c", "y").stdout == "two\n"
        r = run("--cap", "0.0001", "w")  # counts for this run alone
        assert r.returncode == 4 and "--cap" in r.stderr
        if shutil.which("bwrap"):
            model.script["run-3"] = [{"python": "import os; print(os.path.exists('/etc/hostname'))"}, "three"]
            assert run("--sandbox=closed", "z").stdout == "three\n" and "False" in model.text()
            t = Term(["--sandbox=closed"], tmp_path / "project", os.environ)
            t.until("does not have the sandbox `closed`")
            assert t.end() == 2
        assert cli.find(tmp_path / "project") == socket
    finally:
        subprocess.run([sys.executable, "-P", "-m", "lane.cli", "stop"], cwd=tmp_path / "project", timeout=20)


@pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")
def test_every_lane_keeps_the_sandbox_that_was_asked_for(model, tmp_path):
    root = tmp_path / "project"

    async def one(given, resume, act=True):
        """The sandbox of a lane that was started so, and in which you then do something."""
        c = await Client.open(cli.start(root, given, resume))
        if not resume:
            await c.ask("new", name="main")
        if act:
            await c.ask("user", session="main", text="hello")
        kind = await cli.sandbox_of(cli.find(root))
        c.send("quit")
        async for _ in c:
            pass
        return kind

    for given, resume, act, kind in (
        ({"sandbox": "on"}, False, False, "on"),  # also if nothing was done
        ({}, False, False, "on"),  # as an editor starts it
        ({}, True, True, "on"),
        ({"sandbox": "off"}, True, True, "off"),
        ({}, True, True, "off"),
        ({"sandbox": "on"}, False, True, "on"),
    ):
        assert asyncio.run(one(given, resume, act)) == kind, (given, resume, act)
    t = Term(["-r"], root, os.environ)
    t.until("esc close")
    assert asyncio.run(cli.sandbox_of(cli.find(root))) == "on"
    t.type("\x1b"), t.until("ctrl+l model"), t.type("\x03\x03"), t.end()
    assert not cli.find(root) and cli.config.sandbox(root) == "on"


def test_a_session_folder_that_an_agent_made_elsewhere_is_not_yours(tmp_path, monkeypatch):
    """It can read the mark of its own project, and write in a folder below, which is a project of its own if there is a .lane."""
    from lane.core import config

    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    sub = tmp_path / "project/sub"
    (sub / ".lane/s").mkdir(parents=True)
    config.sessions(tmp_path / "project")
    assert not config.foreign(tmp_path / "project")
    (sub / ".lane/s/.mark").write_text((tmp_path / "project/.lane/s/.mark").read_text())
    assert config.foreign(sub) and config.sandbox(sub) is None
    (tmp_path / "home/mark").write_text("one for all")  # of an older lane
    (sub / ".lane/s/.mark").write_text("one for all")
    assert config.foreign(sub)
    config.trust(sub)
    assert not config.foreign(sub) and not config.sessions(sub)
    (tmp_path / "home/mark").unlink()  # it has a mark of its own now
    assert not config.foreign(sub)
    (tmp_path / "project").rename(tmp_path / "moved")
    assert not config.foreign(tmp_path / "moved")


def test_after_its_folder_was_renamed_it_says_how_to_end_it(model, tmp_path):
    cli.start(tmp_path / "project", {})
    [d] = cli.running()
    (tmp_path / "project").rename(tmp_path / "renamed")
    r = subprocess.run(
        [sys.executable, "-P", "-c", "from lane import cli; cli.BESIDE = 0.5; cli.main()", "acp"],
        cwd=tmp_path / "renamed",
        capture_output=True,
        text=True,
        input="",
        timeout=30,
    )
    os.kill(d["pid"], signal.SIGTERM)
    assert f"`kill {d['pid']}`" in r.stderr and r.stderr.count("\n") == 1, r


def test_what_is_wrong_around_it_is_one_line_too(model, tmp_path):
    def sh(script: str) -> tuple[int, str]:
        r = subprocess.run(
            ["bash", "-c", script.replace("lane", f"'{sys.executable}' -P -m lane.cli")],
            cwd=tmp_path / "project",
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert r.stderr.count("\n") == 1, r
        return r.returncode, r.stderr

    assert sh("mkdir gone; cd gone; rmdir ../gone; lane ls")[0] == 1
    code, says = sh("lane acp < /dev/null")  # an editor talks through pipes
    assert code == 2 and "pipes" in says
    (tmp_path / "home/settings.json").write_text("{nonsense")
    for script in "lane models", "echo | lane acp | cat; exit ${PIPESTATUS[1]}":
        code, says = sh(script)
        assert code == 1 and "settings.json" in says
    assert cli.running() == []


def test_a_model_for_a_lane_that_runs(model, tmp_path):
    """It is that of the conversation that you come to, before your message is answered; one that there is not, reaches nobody."""
    file, root = tmp_path / "home/models.json", tmp_path / "project"
    models = json.loads(file.read_text())
    its = models["providers"]["fake"]["models"]
    its[:] = [{**its[0], "id": id} for id in ("m", "small")]
    file.write_text(json.dumps(models))
    model.script["*"] = ["the answer"]
    for runs, args, says in (
        (False, ["-m", "nonsense-9", "hello"], "no model 'nonsense-9'"),
        (True, ["-m", "nonsense-9", "hello"], "no model 'nonsense-9'"),
        (True, ["--cap", "1", "spend it"], "/cap"),  # it counts only when lane starts
    ):
        if runs and not cli.running():
            cli.start(root, {})
        t = Term(args, root, os.environ)
        t.until(says)
        assert t.end() and not model.requests and bool(cli.find(root)) == runs
    t = Term(["-m", "fake/small", "hello"], root, os.environ)
    t.until("the answer")
    assert model.requests[0]["model"] == "small"
    t.type("/quit\r")
    assert t.end() == 0


def test_beside_the_lane_of_an_editor(model, tmp_path):
    """It has no agent `main` yet."""
    cli.start(tmp_path / "project", {}, False)
    model.script["main"], model.script["main-2"] = ["the answer"], ["it is fixed"]
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle"), t.type("hello\r"), t.until("the answer"), t.type("/detach\r")
    assert t.end() == 0
    t = Term(["fix it"], tmp_path / "project", os.environ)
    t.until("it is fixed"), t.type("/quit\r")
    assert t.end() == 0


def test_a_terminal_that_takes_nothing_is_no_hung_plugin(model, tmp_path):
    """As when ssh stalls while an answer comes in."""
    model.script["main"] = ["\n\n".join(f"line {i} " + "word " * 40 for i in range(400))]
    t = Term([], tmp_path / "project", os.environ, ("-c", "from lane import cli; cli.HUNG = 3; cli.main()"))
    t.until("main idle"), t.type("go\r"), t.until("line 3")
    time.sleep(7)  # we read nothing
    out, end = "", time.time() + 2
    while time.time() < end:
        out += os.read(t.fd, 9999).decode(errors="replace")
    t.type("/quit\r")
    assert t.end() == 0 and "without plugins" not in out


def test_a_plugin_that_hangs_while_the_interface_starts(model, tmp_path):
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/loop.py").write_text("import time\nwhile True:\n    time.sleep(0.1)\n")
    t = Term([], tmp_path / "project", os.environ, ("-c", "from lane import cli; cli.HUNG = 2; cli.main()"))
    # and not after the 20 s that a slow computer has to start it
    t.until("stopped answering at loop.py:3. Starting it again without this plugin", 15)
    t.until("main idle"), t.type("/quit\r"), t.end()


def test_what_you_type_while_the_interface_starts_again(model, tmp_path):
    """No key is lost, whichever of the two gets it."""
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle")
    t.type("/reload\r")
    text = "abcdefghijklmnopqrstuvwxyz0123456789"
    for key in text:
        t.type(key)
        time.sleep(0.05)
    t.type("\r"), t.until("done")
    assert model.requests[0]["messages"][-1]["content"].endswith(text)
    t.type("/quit\r"), t.end()


def test_what_died_says_how_to_go_on(model, tmp_path):
    for what, says in ("interface", "`lane` returns"), ("lane", "`lane` goes on"):
        t = Term([], tmp_path / "project", os.environ)
        t.until("main idle"), t.type(">1000 + 1\r"), t.until("1001")
        ui = min(p for p in procs.of_session({t.pid: 0}) if p != t.pid)
        os.kill(ui if what == "interface" else cli.running()[0]["pid"], signal.SIGKILL)
        t.until(says)
        t.end()


def test_two_windows_at_once(model, tmp_path):
    model.script["*"] = [lambda body: "re " + body["messages"][-1]["content"]] * 4
    ts = [Term([], tmp_path / "project", os.environ) for _ in range(2)]
    for t in ts:
        t.until("main idle")
    for wait in 0.2, 1.0:  # and another one that starts while the only other one quits
        ts.append(Term([], tmp_path / "project", os.environ))
        for t in ts[:-1]:
            time.sleep(wait / len(ts[:-1]))
            t.type("/quit\r")
        assert [t.end() for t in ts[:-1]] == [0] * (len(ts) - 1)
        ts = ts[-1:]
        ts[0].until("main idle"), ts[0].type(f"hello {wait}\r"), ts[0].until(f"re hello {wait}")
    ts[0].type("\x03\x03")
    assert ts[0].end() == 0 and not cli.running()


@pytest.mark.parametrize("gap", [0, 0.05, 0.5])
def test_two_windows_quit_together(model, tmp_path, gap):
    """Both conversations are still listed, however close to each other they go."""
    root = tmp_path / "project"
    model.script |= {"main": ["first here"], "main-2": ["second here"]}
    t = Term(["go"], root, os.environ)
    t.until("first here")
    u = Term(["something else"], root, os.environ)
    u.until("second here")
    t.type("\x03\x03"), time.sleep(gap), u.type("\x03\x03")
    assert t.end() == u.end() == 0 and not cli.running()
    assert {*listed(root)[0]} == {"main", "main-2"}


def test_writing_to_one_that_runs(model, tmp_path):
    root = tmp_path / "project"
    say = lambda *words, given="": subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", *words],
        cwd=root,
        capture_output=True,
        text=True,
        input=given,
        timeout=30,
    )
    r = say("@main", "hello")
    assert r.returncode == 1 and "no lane runs" in r.stderr
    model.script["main"] = [
        {
            "python": "from lane.api import ask\nx = ask('Which one?', ['red', 'blue']); open('said', 'w').write(x)"
        },
        "thanks",
        "as you say",
    ]
    t = Term(["go"], root, os.environ)
    t.until("1 red")
    r = say("@nobody", "hello")
    assert r.returncode == 1 and "main" in r.stderr
    (root / "main").mkdir()  # an agent counts more than a file of the same name
    r = say("@main 2")
    assert (r.returncode, r.stdout) == (0, "answered main with 'blue': Which one?\n"), r
    t.until("thanks")
    assert (root / "said").read_text() == "blue"
    r = say("@main", "and", "this", given="a piped diff")
    assert r.returncode == 0 and "main" in r.stdout
    t.until("and this"), t.until("as you say")
    assert "a piped diff" in model.text()
    model.script["main-2"] = ["the second one"]
    u = Term(["something else"], root, os.environ)  # beside it, not into it
    u.until("the second one")
    t.type("\x03\x03"), u.type("\x03\x03")
    assert t.end() == u.end() == 0 and not cli.running()
    (root / "notes.md").write_text("x")
    model.script["main-3"] = ["I have read it"]
    t = Term(["@notes.md", "what is in it?"], root, os.environ)  # a file, as in the message box
    t.until("I have read it"), t.type("\x03\x03"), t.end()


def test_a_folder_that_was_made_again_under_a_running_lane(model, tmp_path):
    root = tmp_path / "project"
    t = Term([], root, os.environ)
    t.until("main idle")
    root.rename(tmp_path / "old")
    root.mkdir()
    r = subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", "@main", "hello"], cwd=root, capture_output=True, text=True
    )
    assert r.returncode == 1 and "lane stop" in r.stderr
    t.type("\x03\x03"), t.end()


def test_no_answer_to_a_question_is_no_yes(model, tmp_path):
    odd = tmp_path / "\x1b[2J\x1b[Hsafe\nfolder"
    (odd / ".lane/plugins").mkdir(parents=True)
    (odd / ".lane/plugins/a\x1b[2J.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'w')")
    t = Term([], odd, os.environ, trust=False)
    out = t.all("Use them?")
    assert "\x1b[2J" not in out and "\\x1b[2J\\x1b[Hsafe\\nfolder" in out
    t.out = ""
    t.type("fix the tests\r")  # typed before the question was there
    t.until("Use them?")
    t.type("\x04")
    assert t.end() == 130 and not (tmp_path / "ran").exists() and not cli.running()


def test_nothing_is_imported_from_the_project(model, tmp_path):
    for name in ("json", "asyncio", "lane", "textual", "httpx2"):
        (tmp_path / f"project/{name}.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'a').write({name!r})")
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle")
    t.type("/quit\r")
    assert t.end() == 0 and not (tmp_path / "ran").exists()


# -- words and options -----------------------------------------------------------------------------------------------


def test_commands_and_messages():
    what = lambda line: cli.parse(line.split())[1:]
    assert what("stop") == ("stop", []) and what("fix the server") == (None, ["fix", "the", "server"])
    assert (
        what("-- stop the server") == (None, ["stop", "the", "server"])
        and what("-- stop") == (None, ["stop"])
        and what("run -v -- run --json") == ("run", ["run", "--json"])
    )
    assert what("models gpt") == ("models", ["gpt"]) and what("models are slow today") == (
        None,
        ["models", "are", "slow", "today"],
    )
    assert what("serve --port 1") == ("serve", []) and what("fix it -m x now") == (None, ["fix", "it", "now"])
    kind = lambda *argv: (lambda a, _, words: (a.sandbox, words))(*cli.parse(["run", *argv]))
    assert kind("--sandbox=closed", "x") == kind("--sandbox", "closed", "x") == kind(
        "x", "--sandbox", "closed"
    ) == ("closed", ["x"]) and kind("fix it") == (None, ["fix it"])
    for wrong in (
        ["--sandbox", "clsed", "fix it"],
        ["--sandbox=clsed", "fix it"],
        ["--sandbox", "fix it"],
        ["fix it", "--sandbox"],
        ["--sandbox", "--", "closed"],
    ):
        with pytest.raises(SystemExit) as e:  # never another sandbox than the one that was meant
            kind(*wrong)
        assert e.value.code == 2
    with pytest.raises(SystemExit):
        what("acp 2")
    assert cli.parse(["help"])[0].help and all(re.search(rf"\b{x}\b", cli.HELP) for x in cli.OPTIONS if x)


def test_models(model, tmp_path):
    place = tmp_path / "project", os.environ
    assert lane(place, "models").stdout.split() == ["*", "fake/m", "100k", "1,", "10"]
    r = lane(place, "models", "claude-sonnet-5")
    assert "anthropic/claude-sonnet-5 " in r.stdout and "no key (ANTHROPIC_API_KEY)" in r.stdout
    assert lane(place, "models", "no such").returncode == 1
    (tmp_path / "home/models.json").unlink()
    r = lane(place, "models")
    assert r.returncode == 3 and "/login" in r.stderr


def test_serve(model, tmp_path):
    (tmp_path / "project/.git").mkdir(), (tmp_path / "project/sub").mkdir()
    p = subprocess.Popen(
        [sys.executable, "-P", "-m", "lane.cli", "serve", "--port", "0", "--sandbox=off", "-C", "sub"],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "LANE_TOKEN": "abc"},
    )
    try:
        said = p.stdout.readline()
        assert "abc" not in said  # it ends up in logs
        url = re.search(r"http://127\.0\.0\.1:\d+/", said)[0]
        get = lambda token: urllib.request.urlopen(
            urllib.request.Request(f"{url}chats", headers={"Authorization": f"Bearer {token}"}), timeout=10
        )
        with get("abc") as r:
            assert json.load(r) == []
        with pytest.raises(urllib.error.HTTPError, match="401"):
            get("abd")
        assert (tmp_path / "project/sub/.lane").exists() and not (
            tmp_path / "project/.lane"
        ).exists()  # not all of the project
        r = lane((tmp_path / "project", os.environ), "serve", "--port", url.split(":")[2].strip("/"))
        assert r.returncode == 1 and "Address already in use; --port" in r.stderr
        p.send_signal(signal.SIGINT)
        assert p.wait(20) == 0
    finally:
        p.kill(), p.wait(), p.stdout.close()


def test_a_project_that_brings_nothing_for_lane_is_no_question(place):
    """Nor is what you and your agents put there later."""
    p, env = place
    t = Term([], p, env, trust=False)
    t.until("idle", 60)
    t.type("\x04\x04")
    t.end()
    (p / ".lane/plugins").mkdir(parents=True, exist_ok=True)
    (p / ".lane/plugins/mine.py").write_text("print(6 * 7)\n")
    (p / ".mcp.json").write_text('{"mcpServers": {"x": {"command": "true"}}}')
    t = Term([], p, env, trust=False)
    t.until("idle", 60)
    t.type("\x04\x04")
    t.end()


@pytest.mark.parametrize("answer", ["y", "n"])
def test_a_new_folder_runs_nothing_before_you_trust_it(place, answer):
    """If it brings something that would run by itself. After a no agents work, but on lane's own Python; you are asked once."""
    p, env = place
    python = p / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\ntouch {p}/ran\nexec {sys.executable} "$@"\n')
    python.chmod(0o755)
    (p / ".lane/plugins").mkdir(parents=True)
    (p / ".lane/plugins/its.py").write_text(f"open('{p}/loaded', 'w')\n")
    Path(env["LANE_HOME"], "settings.json").unlink()  # it names a Python
    t = Term([], p, env, trust=False)
    t.until(".lane/plugins/its.py\r\n\r\nIf not, agents work without them")
    time.sleep(0.3)  # Python does not see it in the moment in which it begins to ask
    assert not (p / "ran").exists() and not (p / ".lane/s").exists()
    t.type(f"{answer}\n")
    if answer == "n":
        t.until("idle", 60)
        t.type(">1000 + 1\r")
        t.until("1001")
        assert not (p / "ran").exists() and not (p / "loaded").exists()
    else:
        end = time.time() + 30
        while not (p / "ran").exists():
            assert time.time() < end
            time.sleep(0.05)
    t.type("/quit\r")
    t.end()
    t = Term([], p, env, trust=False)
    t.until("not used, as this project is not trusted" if answer == "n" else "idle", 60)
    t.type("\x04\x04")
    t.end()
    (p / "ran").unlink(missing_ok=True)
    run = [sys.executable, "-P", "-m", "lane.cli", "run", "hello"]
    subprocess.run(run, cwd=p, env=env, capture_output=True, timeout=60)
    assert (p / "ran").exists() == (answer == "y")


def serves(root: Path) -> tuple[subprocess.Popen, str]:
    """A lane that ends after a second in which nobody uses it, and its socket. It looks several times in a second, not every 5."""
    r, w = os.pipe()
    run = f"""import asyncio, pathlib
from lane import cli
real, cli.ALONE = asyncio.wait_for, 1
asyncio.wait_for = lambda what, seconds: real(what, 0.3 if seconds == 5 else seconds)
asyncio.run(cli.serve(pathlib.Path({str(root)!r}), {{'given': {{}}, 'resume': True, 'fd': {w}}}))"""
    p = subprocess.Popen([sys.executable, "-P", "-c", run], cwd=root, pass_fds=[w])
    os.close(w)
    with os.fdopen(r) as f:
        return p, f.readline().strip()


def test_a_lane_that_nobody_uses_ends(model, tmp_path):
    p, socket = serves(tmp_path / "project")
    assert socket and cli.running() and p.wait(20) == 0 and not cli.running()


def test_a_lane_stays_for_a_conversation_while_its_folder_is_there(model, tmp_path):
    """Also without a window and with nothing to do, as its variables are there."""
    p, socket = serves(tmp_path / "project")
    assert asyncio.run(cli.write(socket, "@main hello"))
    with pytest.raises(subprocess.TimeoutExpired):
        p.wait(4)
    (tmp_path / "project").rename(tmp_path / "gone")
    assert p.wait(40) == 0
