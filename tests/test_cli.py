"""The command itself, in a real terminal (a pty) and without one, as in scripts."""

import asyncio
import contextlib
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
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import linux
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
        import termios

        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.out = ""

    def until(self, text, timeout=30):
        end = time.time() + timeout
        while text not in re.sub(r"\x1b\[[0-9;?<>=]*[A-Za-z]", "", self.out):
            assert time.time() < end, f"no {text!r} in {self.out[-1500:]!r}"
            if select.select([self.fd], [], [], 0.2)[0]:
                try:
                    self.out += os.read(self.fd, 65536).decode(errors="replace")
                except OSError:
                    raise AssertionError(f"ended without {text!r}: {self.out[-1500:]!r}") from None
        self.out = ""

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
    while not any(text in f.read_text() for f in (place[0] / f".lane/s/{name}").glob("*.jsonl")):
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
    t = Term([], *place)
    t.until("no model")
    t.type(">x = 6*7; x\r")
    t.until("> x = 6*7; x")
    t.type("/detach\r")
    assert t.end() == 0
    assert str(place[0]) in lane(place, "ls").stdout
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
    t.until("esc back")  # at the message that was found
    assert json.loads((place[0] / ".lane/s/open.json").read_text())["open"] == ["main"]
    t.type("\x1b")  # to the prompt
    time.sleep(0.5)
    t.type("/quit\r")
    t.end()
    t = Term(["-r"], *place)
    t.until("the second one")
    t.type("\x1b")  # none of them: a new one
    t.until("idle")
    t.type("/quit\r")
    assert t.end() == 0


def test_a_hung_plugin_is_left_out(place):
    d = place[0].parent / "home/ui"
    d.mkdir()
    (d / "hang.py").write_text(
        "from lane.ui.api import command\nimport time\n@command('hang')\ndef hang(a): time.sleep(1000)\n"
    )
    t = Term([], *place)
    t.until("no model")
    time.sleep(1.5)
    t.type("/hang\r")
    t.until("without this plugin", 20)
    t.until("no model")
    t.type("/quit\r")
    assert t.end() == 0


def test_run_without_a_model_says_what_to_do(place):
    r = lane(place, "run", "hello", stdin=subprocess.DEVNULL)
    assert (
        r.returncode == 3
        and "lane models" in r.stderr
        and r.stderr.count("\n") == 1
        and lane(place, "ls").stdout == ""
    )


def test_without_a_terminal(place):
    r = lane(place, stdin=subprocess.DEVNULL)
    assert r.returncode == 2 and "lane run" in r.stderr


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
    model.script["run"] = [{"python": "%%bash\necho no luck; false"}, "fixed"]
    r = run("-v", "-c", "--", "--json", "and fix it")
    assert (
        r.stdout == "fixed\n"
        and "is a new one" in r.stderr.split("\n")[0]
        and "\n✗ $ echo no luck; false: no luck [exit 1]\n· 1 step, " in r.stderr
        and "0.0040" in r.stderr
    )
    assert "It is `one`." in model.text() and model.requests[-1]["messages"][-3]["content"].endswith(
        "\n--json and fix it"
    )
    model.script["run-2"] = ["seen"]
    assert (
        run(input="only this").stdout == "seen\n"
        and model.requests[-1]["messages"][1]["content"] == "only this"
    )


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
    assert {b["session"] for b in blocks} == {"run", "kid"} and not any(
        b.get("state") == "running" for b in blocks
    )
    model.script["*"] = [{"python": "show([{'a': 1}], 'x')\nshow('now a text', 'x')"}, "ok"]
    pane = [b for b in map(json.loads, run("--json", "show").stdout.splitlines()) if "pane" in b]
    assert [(b["kind"], "columns" in b) for b in pane] == [
        ("table", True),
        ("say", False),
    ]  # replaced as a whole
    model.script["*"] = ['{"n": 4}', "no", "no", "no"]
    assert run("--schema", str(schema), "count").stdout == '{"n": 4}\n'
    r = run("--schema", str(schema), "--json", "count")
    assert (
        r.returncode == 1 and json.loads(r.stdout.splitlines()[-1])["ok"] is False and "not JSON" in r.stderr
    )
    model.script["*"] = ["NaN", '{"n": 5}']
    assert run("--schema", schema.read_text(), "count").stdout == '{"n": 5}\n'
    for bad in ("[]", '{"type": "nonsense"}', '{"$ref": "#/nowhere"}', '{"$ref": "#"}', '{"type":\n'):
        r = run("--schema", bad, "count")
        assert r.returncode == 2 and r.stderr.count("\n") == 1, r


@pytest.mark.parametrize(
    "args, code, says",
    [
        (["--cap", "0.001", "x"], 4, "spending cap"),
        (["--timeout", "1s", "x"], 4, "within 1 s"),
        (["-m", "nonsense-9", "x"], 3, "nonsense-9"),
        (["-m", "anthropic/claude-sonnet-5", "x"], 3, "ANTHROPIC_API_KEY"),
        ([], 2, "nothing to do"),
        (["-c", "x"], 2, "no run to continue"),
        (["--cap", "-1", "x"], 2, "dollars"),
        (["--timeout", "soon", "x"], 2, "10m"),
        (["-C", "nowhere", "x"], 2, "no folder nowhere"),
        (["--schema", "nofile", "x"], 2, "nofile"),
        (["--schema", "", "x"], 2, "--schema"),
        (["--colour", "x"], 2, "--help"),
        (["--port", "1", "x"], 2, "`lane serve`"),
    ],
)
def test_run_exit_codes(model, run, args, code, says):
    model.script["run"] = [{"bash": "sleep 50", "wait": 50}]
    r = run(*args)
    assert r.returncode == code and says in r.stderr and r.stderr.count("\n") == 1 and r.stdout == "", r


def test_a_model_of_the_settings_that_there_is_not(model, run, tmp_path):
    f = tmp_path / "home/settings.json"
    f.write_text(json.dumps(json.loads(f.read_text()) | {"defaultModel": "nonsense-9"}))
    r = run("x")
    assert r.returncode == 3 and "nonsense-9" in r.stderr and r.stderr.count("\n") == 1, r


@pytest.mark.parametrize("how, code", [("--timeout=3", 4), (signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_an_answer_that_is_there_is_not_lost(model, tmp_path, how, code):
    """The agent has left a server running, so the command does not end by itself."""
    model.script["run"] = [
        {"python": "bg(bash, 'sleep 45679', name='server'), bg(bash, 'sleep 0.2', name='tests')"},
        "The server is up.",
        "The tests pass.",
    ]
    model.script["run-2"] = [*model.script["run"]]
    normal = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
    for more in ([], ["--json"]):
        args = [*more, *[how] * isinstance(how, str)]
        p = subprocess.Popen(
            [sys.executable, "-P", "-m", "lane.cli", "run", *args, "x"],
            cwd=tmp_path / "project",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=normal,
        )
        kept((tmp_path / "project",), "run-2" if more else "run", "The tests pass.")
        if not isinstance(how, str):
            p.send_signal(how)
        out, err = p.communicate(timeout=20)
        assert p.returncode == code and err.count("\n") <= 3, (
            err
        )  # what it waits for, first also the tests, and why it ends
        if more:
            last = json.loads(out.splitlines()[-1])
            assert (
                (last["kind"], last["ok"], last["cost"] > 0) == ("result", False, True)
                and last["answer"].startswith("The server is up.")
                and last["error"] in err
            )
        else:
            assert out.startswith("The server is up.\n")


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


def test_run_begins_a_new_line_after_a_broken_connection(model, tmp_path):
    patient(tmp_path)
    model.script["run"] = [
        {"say": "The slowest tests are test_a and test_b.", "finish": "drop"},
        "Something else.",
    ]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = ""
    while "$0.0" not in out:
        out += os.read(t.fd, 9999).decode()
    assert t.end() == 0
    half, note, rest = re.fullmatch(
        r"(?s).*(The slowest[^\r\n]*)\r\n(.*)\r\n(Something else\.\r\n.*)",
        re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out),
    ).groups()
    assert "Trying again" in note and "Something" not in half


def test_run_says_that_not_all_of_the_input_was_read(model, run):
    r = run("count", input="\n".join(map(str, range(90_000))))
    assert (r.returncode, r.stdout) == (0, "done\n") and "shortened" in r.stderr and r.stderr.count("\n") == 1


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


def test_run_says_what_is_wrong_with_the_settings(model, run, tmp_path):
    (tmp_path / "home/trust.json").write_text(json.dumps({"projects": [str(tmp_path / "project")]}))
    (tmp_path / "project/.lane").mkdir()
    for wrong in ("{ broken", '{"httpIdleTimeoutMs": "long"}'):
        (tmp_path / "project/.lane/settings.json").write_text(wrong)
        r = run("x")
        assert (
            (r.returncode, r.stdout) == (0, "done\n")
            and "settings.json" in r.stderr
            and "not used" in r.stderr
            and r.stderr.count("\n") == 1
        ), r


def test_run_with_blocks_of_any_kind(model, run):
    code = "from lane.live.display import block, state\nblock('notice', text=5), block('notice', title=['a']), block('tool', tool=['x'], args='no', seconds='2 s')\nblock('tool', tool='x', args=[1]), state.send('block', block={'id': 'mine', 'text': 'x'})"
    model.script["run"] = [{"python": code}, "the answer"]
    r = run("-v", "x")
    assert (r.returncode, r.stdout) == (0, "the answer\n") and "✓ ['x'] no\n✓ x [1]\n" in r.stderr, r


def test_run_in_a_terminal(model, tmp_path):
    model.script["run"] = [{"python": "import time\ntime.sleep(0.5)"}, "Fine\x1b[31m.\n\nThe end"]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = ""
    while "$0.0040" not in out:
        out += os.read(t.fd, 9999).decode()
    assert t.end() == 0
    assert (
        "… > import time" in out and "✓ > import time" in out and "\x1b[KFine[31m.\r\n\r\nThe end\r\n" in out
    )


def test_run_shows_a_step_with_wide_characters_in_one_line(model, tmp_path):
    model.script["run"] = [{"python": "x = '" + "日本語" * 30 + "'"}, "The end"]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = b""
    while b"The end" not in out:
        out += os.read(t.fd, 9999)
    assert t.end() == 0
    line = re.search(r"… > x = '[日本語]+…", out.decode())
    assert line and cell_len(line[0]) < 120


def test_steps_of_others_do_not_tear_the_answer(model, tmp_path):
    text = "They are at work and I go on when they report, which can take a while."
    model.script["run"] = [{"python": "agent('look', name='kid')"}, {"say": text, "pace": 50}, "All done."]
    model.script["kid"] = [{"python": "1 + 1"}, {"python": "%%bash\nsleep 0.2"}, {"python": "2 + 2"}, "found"]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = ""
    while "$0.0" not in out:
        out += os.read(t.fd, 9999).decode()
    assert t.end() == 0
    assert out.count(text) == 1 and out.index(text) < out.index("✓ kid: $ sleep 0.2") < out.index("All done.")


def test_run_says_that_the_model_is_at_work(model, tmp_path):
    model.script["run"] = [{"after": 0.7, "say": "slow"}]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    t.until("… starting"), t.until("… thinking"), t.until("slow")
    assert t.end() == 0


def test_json_that_goes_through_another_program_stands_alone(model, tmp_path):
    command = f"'{sys.executable}' -P -m lane.cli run --json go | cat"
    t = Term([], tmp_path / "project", os.environ, ("-c", f"import os; os.system({command!r})"))
    out = ""
    while '"result"' not in out:
        out += os.read(t.fd, 9999).decode()
    assert t.end() == 0 and all(x.startswith('{"') for x in out.split("\r\n")[:-1])


def test_run_says_what_it_waits_for(model, tmp_path):
    model.script["run"] = [{"python": "bg(bash, 'sleep 3', name='server')"}, "It runs.", "It has ended."]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    t.until("It runs."), t.until("… waiting for server"), t.until("It has ended.")
    assert t.end() == 0


def test_run_can_be_interrupted(model, tmp_path):
    model.script["run"] = [{"bash": "sleep 45678", "wait": 100}]
    # a shell ignores this signal for what it runs in the background, and that is inherited
    normal = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
    p = subprocess.Popen(
        [sys.executable, "-P", "-m", "lane.cli", "run", "x"],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=normal,
    )
    sleeping = lambda: subprocess.run(["pgrep", "-f", "^sleep 45678"], capture_output=True).stdout
    try:
        while not sleeping():
            assert p.poll() is None
            time.sleep(0.05)
        p.send_signal(signal.SIGINT)
        assert p.wait(20) == 130 and "interrupted" in p.stderr.read() and not sleeping()
    finally:
        p.kill(), p.wait(), p.stderr.close()


def test_run_ends_when_nobody_reads_the_answer(model, tmp_path):
    r, w = os.pipe()
    os.close(r)
    p = subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", "run", "--json", "x"],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        stdout=w,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    os.close(w)
    assert p.returncode == 1 and p.stderr == b""


@linux
def test_run_when_the_answer_cannot_be_written(model, tmp_path):
    sh = lambda script: subprocess.run(
        ["sh", "-c", script, sys.executable],
        cwd=tmp_path / "project",
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    r = sh('"$0" -P -m lane.cli run x > /dev/full')
    assert r.returncode == 1 and r.stderr == "lane: cannot write the answer: No space left on device\n"
    r = sh('"$0" -P -m lane.cli run x >&-')
    assert r.returncode == 0 and r.stderr == ""


@pytest.mark.parametrize("where", ["2>/dev/full", "2>&-", "2> >(head -1)"])
def test_steps_that_cannot_be_shown_cost_nothing(model, tmp_path, where):
    if where == "2>/dev/full" and sys.platform != "linux":
        pytest.skip("only Linux has it")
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
    go = tmp_path / "project/go"
    slow = [{"bash": f"touch begun; until test -e '{go}'; do sleep 0.05; done", "wait": 60}, "answer one"]
    model.script["*"] = [lambda body: slow.pop(0) if "slow" in str(body) else "answer two"] * 3
    two = f"import os, subprocess, sys, time\nrun = lambda x: subprocess.Popen([sys.executable, '-P', '-m', 'lane.cli', 'run', x])\na = run('slow')\nwhile not os.path.exists('begun'): time.sleep(0.02)\nrun('fast').wait(), open({str(go)!r}, 'w'), a.wait()"
    t, out = Term([], tmp_path / "project", os.environ, ("-c", two)), ""
    while out.count("$0.0") < 2:
        out += os.read(t.fd, 9999).decode()
        if "answer two" in out:
            go.touch()
    assert t.end() == 0
    for answer in ("answer one", "answer two"):
        assert out.count(answer) == 1 and "\x1b[K" not in out.partition(answer)[2].partition("\n")[0], out


def test_a_run_while_another_lane_is_ending(model, run, tmp_path):
    socket = cli.start(tmp_path / "project", {}, None)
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
    assert cli.start(tmp_path / "project", {}, None) != socket  # and a window waits until the old one is gone
    lane((tmp_path / "project", os.environ), "stop")


def test_run_beside_a_running_lane(model, run, tmp_path):
    """It is used, unless a sandbox was asked for; going on at once works too."""
    socket = cli.start(tmp_path / "project", {}, None)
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
def test_going_on_keeps_the_sandbox_that_was_asked_for(model, tmp_path):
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

    kinds = [
        asyncio.run(one(*x))
        for x in (
            ({"sandbox": "on"}, None),
            ({}, True),
            ({}, True),
            ({"sandbox": "off"}, True),
            ({}, True),
            ({"sandbox": "on"}, True),
            ({}, None),
        )
    ]
    assert kinds == ["on", "on", "on", "off", "off", "on", "off"]
    kinds = [
        asyncio.run(one(*x))
        for x in (({"sandbox": "on"}, None, False), ({}, None, False), ({}, True), ({}, None), ({}, True))
    ]
    assert kinds == [
        "on",
        "off",
        "on",
        "off",
        "off",
    ]  # also if nothing was done; a lane in which nothing was done changes nothing
    asyncio.run(one({"sandbox": "on"}, None))
    socket = cli.start(root, {}, None)  # as an editor does
    try:
        t = Term(["-c"], root, os.environ)
        t.until("does not have the sandbox `on`")
        assert t.end() == 2 and cli.find(root) == socket
    finally:
        asyncio.run(cli.tell(socket, "quit"))


def test_a_session_folder_that_an_agent_made_elsewhere_is_not_yours(tmp_path, monkeypatch):
    """It can read the mark of its own project, and write in a folder below, which is a project of its own if there is a .lane."""
    from lane.core import config

    monkeypatch.setenv("LANE_HOME", str(tmp_path / "home"))
    sub = tmp_path / "project/sub"
    (sub / ".lane/s").mkdir(parents=True)
    config.sessions(tmp_path / "project")
    assert not config.foreign(tmp_path / "project")
    (sub / ".lane/s/.mark").write_text((tmp_path / "project/.lane/s/.mark").read_text())
    (sub / ".lane/s/open.json").write_text('{"open": ["main"], "last": "main", "sandbox": "off"}')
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


def test_it_says_in_one_line_why_it_does_not_start(model, tmp_path):
    (tmp_path / "home/settings.json").write_text("{nonsense")
    r = subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", "acp"],
        cwd=tmp_path / "project",
        capture_output=True,
        text=True,
        input="",
        timeout=30,
    )
    assert (
        r.returncode == 1
        and r.stderr.startswith("lane: lane does not start: ")
        and "settings.json" in r.stderr
        and r.stderr.count("\n") == 1
    )


def test_an_editor_talks_through_pipes(model, tmp_path):
    lane = f"'{sys.executable}' -P -m lane.cli acp"
    for script in (f"{lane} < /dev/null", f"echo '{{}}' > in; {lane} < in", f"true | {lane} > out"):
        r = subprocess.run(
            ["bash", "-c", script],
            cwd=tmp_path / "project",
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert r.returncode == 2 and "pipes" in r.stderr and r.stderr.count("\n") == 1, r
    assert cli.running() == []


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
    def sh(script):
        r = subprocess.run(
            ["bash", "-c", script],
            cwd=tmp_path / "project",
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert r.stderr.count("\n") <= 1, r
        return r.returncode, r.stderr

    lane = f"'{sys.executable}' -P -m lane.cli"
    assert sh(f"mkdir gone; cd gone; rmdir ../gone; {lane} ls")[0] == 1
    assert sh(f"{lane} --help | true; exit ${{PIPESTATUS[0]}}") == (1, "")
    assert sys.platform != "linux" or "No space" in sh(f"{lane} --help > /dev/full")[1]
    (tmp_path / "home/settings.json").write_text("{nonsense")
    code, says = sh(f"{lane} models")
    assert code == 1 and "settings.json" in says


def test_which_lanes_run(model, tmp_path):
    """One that is just ending has no socket any more and cannot be joined; the name of a folder can be any bytes."""
    ending, odd = str(tmp_path / "project"), f"{tmp_path}/caf\udce9"
    cli.run_dir().mkdir()
    ps = [
        subprocess.Popen(
            [sys.executable, "-c", "input()", "_serve", root, "{}"],
            stdin=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        for root in (ending, odd)
    ]
    try:
        for p, root, socket in zip(ps, (ending, odd), ("gone", "home")):
            (cli.run_dir() / f"{p.pid}.json").write_text(
                json.dumps({"root": root, "pid": p.pid, "socket": str(tmp_path / socket)})
            )
        end = time.time() + 10
        while len(cli.running()) < 2 and time.time() < end:  # not there at once
            time.sleep(0.01)
        assert {d["root"] for d in cli.running()} == {ending, odd}
        assert cli.find(ending) is None and cli.find(odd) == str(tmp_path / "home")
    finally:
        [p.communicate() for p in ps]
    assert cli.running() == []


@pytest.mark.parametrize(
    "args, says",
    [
        (["--cap", "1", "spend it"], "/cap"),
        (["stop", "/some/where"], "-C DIR"),
        (["-m", "nonsense-9", "hello"], "no model 'nonsense-9'"),
    ],
)
def test_what_lane_cannot_do_reaches_no_model(model, tmp_path, args, says):
    """--cap counts only when lane starts, `lane stop` takes no words, and there is no such model."""
    if args[0] != "-m":
        cli.start(tmp_path / "project", {})
    t = Term(args, tmp_path / "project", os.environ)
    t.until(says)
    assert t.end() and not model.requests
    assert bool(cli.find(tmp_path / "project")) == (args[0] != "-m")
    lane((tmp_path / "project", os.environ), "stop")


def test_a_folder_whose_name_clears_the_screen(model, tmp_path):
    odd = tmp_path / "\x1b[2J\x1b[Hsafe\nfolder"
    (odd / ".lane/plugins").mkdir(parents=True)
    (odd / ".lane/plugins/a\x1b[2J.py").touch()
    t = Term([], odd, os.environ, trust=False)
    out = ""
    while "Use them?" not in out:
        out += os.read(t.fd, 9999).decode()
    assert "\x1b[2J" not in out and "\\x1b[2J\\x1b[Hsafe\\nfolder" in out
    t.type("\x04")
    assert t.end() == 130


@pytest.mark.parametrize("how", ["ctrl+z", "from outside"])
def test_stopped_and_brought_back(model, tmp_path, how):
    model.script["main"] = ["the answer"]
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle"), t.type("go\r"), t.until("the answer")
    ui = min(p for p in procs.of_session({t.pid: 0}) if p != t.pid)
    t.type("\x1a") if how == "ctrl+z" else os.kill(ui, signal.SIGSTOP)
    end = time.time() + 10
    while {procs.look(p)[0] for p in (t.pid, ui)} != {"T"}:
        assert time.time() < end
        time.sleep(0.02)
    while select.select([t.fd], [], [], 0.1)[0]:
        os.read(t.fd, 65536)
    t.out = ""
    if how != "ctrl+z":  # the shell sets the terminal up for itself
        attrs = termios.tcgetattr(t.fd)
        attrs[3] |= termios.ICANON | termios.ECHO
        termios.tcsetattr(t.fd, termios.TCSANOW, attrs)
    os.killpg(t.pid, signal.SIGCONT)
    t.until("? keys", 5)  # all is drawn again, also what had not changed
    t.type("/quit\r")
    assert t.end(6) == 0


def test_a_model_for_a_lane_that_runs(model, tmp_path):
    """It is that of the conversation that you come to, before your message is answered; one that there is not, reaches nobody."""
    file = tmp_path / "home/models.json"
    models = json.loads(file.read_text())
    its = models["providers"]["fake"]["models"]
    its[:] = [{**its[0], "id": id} for id in ("m", "small")]
    file.write_text(json.dumps(models))
    cli.start(tmp_path / "project", {})
    model.script["*"] = ["the answer"]
    t = Term(["-m", "nonsense-9", "hello"], tmp_path / "project", os.environ)
    t.until("no model 'nonsense-9'")
    assert t.end() and not model.requests
    t = Term(["-m", "fake/small", "hello"], tmp_path / "project", os.environ)
    t.until("the answer")
    assert model.requests[0]["model"] == "small"
    t.type("/quit\r")
    assert t.end() == 0


@pytest.mark.parametrize("words", [["fix it"], []])
def test_beside_the_lane_of_an_editor(model, tmp_path, words):
    """It has no agent `main` yet."""
    cli.start(tmp_path / "project", {}, None)
    model.script["main"] = ["the answer"]
    t = Term(words, tmp_path / "project", os.environ)
    if not words:
        t.until("main idle"), t.type("hello\r")
    t.until("the answer"), t.type("/quit\r")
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


def test_after_a_command_that_hung_the_box_is_as_you_left_it(model, tmp_path):
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/hang.py").write_text(
        "import time\nfrom lane.ui.api import command\n@command('hang')\ndef hang(args): time.sleep(99)\n"
    )
    t = Term([], tmp_path / "project", os.environ, ("-c", "from lane import cli; cli.HUNG = 2; cli.main()"))
    t.until("main idle"), t.type("not for Bob")
    time.sleep(1.2)  # by now it is noted
    t.type("\x15"), t.until("? keys")
    t.type("/hang\r"), t.until("stopped answering at hang.py:4")
    t.until("main idle"), t.type("hello\r")
    while not model.requests:
        time.sleep(0.05)
    assert "Bob" not in model.text() and "/hang" not in model.text() and "hello" in model.text()
    t.type("/quit\r"), t.end()


def test_the_line_of_what_hangs_is_known_on_a_busy_computer():
    """The calls come in pieces, and the plugin is not in the first one."""
    r, w = os.pipe()
    signs = cli.Signs(r)
    os.write(w, b"+/p/ui/slow.py\n")
    signs.hear(0)

    def tell():
        for x in (
            "Stack (most recent call first):\n",
            '  File "/usr/lib/x.py", line 1 in x\n',
            '  File "/p/ui/sl',
            'ow.py", line 4 in p\n',
        ):
            while select.select([r], [], [], 0)[0]:
                time.sleep(0.01)
            time.sleep(0.05)
            os.write(w, x.encode())

    threading.Thread(target=tell, daemon=True).start()
    signs.hear_all()
    assert (
        signs.fault(True)["text"] == "stopped answering at slow.py:4"
        and signs.fault(True)["file"] == "/p/ui/slow.py"
    )
    os.close(r), os.close(w)


def test_a_plugin_that_hangs_while_the_interface_starts(model, tmp_path):
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/loop.py").write_text("import time\nwhile True:\n    time.sleep(0.1)\n")
    t = Term([], tmp_path / "project", os.environ, ("-c", "from lane import cli; cli.HUNG = 2; cli.main()"))
    t.until(
        "stopped answering at loop.py:3. Starting it again without this plugin", 15
    )  # and not after the 20 s that a slow computer has to start it
    (
        t.until("main idle"),
        t.type("/reload\r"),
        t.until("New here", 15),
        t.until("main idle"),
    )  # it did not hang once more
    t.type("/quit\r"), t.end()


@pytest.mark.parametrize("pause", [0, 0.02, 0.05, 0.1, 0.2, 0.4])
def test_what_you_type_while_the_interface_starts_again(model, tmp_path, pause):
    """No key is lost, whichever of the two gets it."""
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle")
    t.type("/reload\r")
    for key in "/quit\r":
        time.sleep(pause)
        t.type(key)
    t.end(20)


def test_ended_while_the_interface_starts_again(model, tmp_path):
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/bad.py").write_text(
        "import os\nfrom lane.ui.api import command\n@command('die')\ndef die(args): os._exit(1)\n"
    )
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle"), t.type("/die\r"), t.until("Starting it again")
    time.sleep(0.2)
    os.kill(t.pid, signal.SIGTERM)
    assert t.end(5) == 256 - signal.SIGTERM
    os.kill(cli.running()[0]["pid"], signal.SIGTERM)


def test_what_died_says_how_to_go_on(model, tmp_path):
    for what, says in ("interface", "`lane` returns"), ("lane", "`lane -c` goes on"):
        t = Term([], tmp_path / "project", os.environ)
        t.until("main idle"), t.type(">1000 + 1\r"), t.until("1001")
        ui = min(p for p in procs.of_session({t.pid: 0}) if p != t.pid)
        os.kill(ui if what == "interface" else cli.running()[0]["pid"], signal.SIGKILL)
        t.until(says)
        t.end()


def test_two_windows_at_once(model, tmp_path):
    ts = [Term([], tmp_path / "project", os.environ) for _ in range(2)]
    for t in ts:
        t.until("main idle")
    ts[0].type("/quit\r")
    assert ts[0].end() == 0 and cli.running()
    ts[1].type("still here?\r"), ts[1].until("done"), ts[1].type("\x03\x03")
    assert ts[1].end() == 0 and not cli.running()


@pytest.mark.parametrize("wait", [0.2, 0.6, 1.0, 1.5])
def test_a_window_that_starts_while_the_only_other_one_quits(model, tmp_path, wait):
    a = Term([], tmp_path / "project", os.environ)
    a.until("main idle")
    b = Term([], tmp_path / "project", os.environ)
    time.sleep(wait)
    a.type("/quit\r")
    assert a.end() == 0
    b.until("main idle"), b.type("hello?\r"), b.until("done")
    b.type("\x03\x03")
    assert b.end() == 0 and not cli.running()


def test_writing_to_one_that_runs(model, tmp_path):
    root = tmp_path / "project"
    say = lambda *words: subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", *words],
        cwd=root,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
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
    r = say("@main", "and", "this")
    assert r.returncode == 0 and "main" in r.stdout
    t.until("and this"), t.until("as you say")
    model.script["main-2"] = ["the second one"]
    u = Term(["something else"], root, os.environ)  # beside it, not into it
    u.until("the second one")
    t.type("\x03\x03"), u.type("\x03\x03")
    assert t.end() == u.end() == 0 and not cli.running()
    (root / "notes.md").write_text("x")
    model.script["main"] = ["I have read it"]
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


def test_a_message_for_a_lane_that_is_ending(model, tmp_path, monkeypatch, capsys):
    async def ending(*a):
        raise RuntimeError("agent main was ended (closed)")

    monkeypatch.chdir(tmp_path / "project")
    monkeypatch.setattr(cli, "find", lambda root: "socket")
    monkeypatch.setattr(cli, "first", ending)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    with pytest.raises(SystemExit):
        cli.main(["go on"])
    assert capsys.readouterr().err == "lane: agent main was ended (closed)\n"


def test_ctrl_c_while_the_interface_starts(model, tmp_path):
    t = Term([], tmp_path / "project", os.environ)
    while not subprocess.run(["pgrep", "-P", str(t.pid), "-f", "lane.ui.app"], capture_output=True).stdout:
        time.sleep(0.02)
    time.sleep(0.15)
    os.write(t.fd, b"\x03")
    out, end = "", time.time() + 15
    with contextlib.suppress(OSError):
        while time.time() < end:
            if select.select([t.fd], [], [], 0.5)[0]:
                out += os.read(t.fd, 9999).decode(errors="replace")
            elif "idle" in out:  # it was faster than this
                t.type("/quit\r")
    code = t.end()
    if socket := cli.find(tmp_path / "project"):  # it had begun already and waits for somebody to join it
        asyncio.run(cli.tell(socket, "quit"))
    assert code in (0, 130) and "Traceback" not in out, out


def test_no_answer_to_a_question_ends_it(model, tmp_path):
    (tmp_path / "project/.lane/s/main").mkdir(parents=True)
    t = Term([], tmp_path / "project", os.environ)
    t.until("Use them?")
    t.type(
        "fix the tests\r"
    )  # typed before the question was there: neither lost in silence nor taken for a no
    t.until("Use them?")
    assert (tmp_path / "project/.lane/s/main").exists()
    t.type("\x04")
    assert t.end() == 130


def test_nothing_is_imported_from_the_project(model, tmp_path):
    for name in ("json", "asyncio", "lane", "textual"):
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


def test_help_fits_one_screen(run, tmp_path):
    lines = lane((tmp_path, os.environ), "--help").stdout.splitlines()
    assert len(lines) <= 24 and max(map(len, lines)) <= 80
    assert lane((tmp_path, os.environ), "help").stdout.splitlines() == lines and lane(
        (tmp_path, os.environ), "--version"
    ).stdout.startswith("lane ")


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
        assert lane((tmp_path, os.environ), "serve", "-C", "nowhere").returncode == 2
        r = lane((tmp_path / "project", os.environ), "serve", "--port", url.split(":")[2].strip("/"))
        assert r.returncode == 1 and "Address already in use; --port" in r.stderr
        p.send_signal(signal.SIGINT)
        assert p.wait(20) == 0
        (tmp_path / "home/settings.json").write_text("{nonsense")
        r = lane((tmp_path / "project", os.environ), "serve", "--port", "0", "-m", "m")
        assert r.returncode == 1 and "settings.json" in r.stderr and r.stderr.count("\n") == 1
    finally:
        p.kill(), p.wait(), p.stdout.close()


def test_the_size_is_that_of_the_window(place):
    cwd, env = place
    t = Term([], cwd, env | {"COLUMNS": "60", "LINES": "20"})
    t.until("─" * 110)
    t.type("\x03")
    t.type("\x03")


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
    t.until("idle", 60)
    if answer == "n":
        t.until("not used, as this project is not trusted")
    t.type("\x04\x04")
    t.end()
    (p / "ran").unlink(missing_ok=True)
    run = [sys.executable, "-P", "-m", "lane.cli", "run", "hello"]
    subprocess.run(run, cwd=p, env=env, capture_output=True, timeout=60)
    assert (p / "ran").exists() == (answer == "y")


def test_a_run_says_what_it_leaves_out(place):
    """It may be a guard."""
    p, env = place
    (p / ".lane/plugins").mkdir(parents=True)
    (p / ".lane/plugins/guard.py").touch()
    r = subprocess.run(
        [sys.executable, "-P", "-m", "lane.cli", "run", "hello"],
        cwd=p,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ".lane/plugins/guard.py; /trust in lane to use it" in r.stderr


def serves(root: Path) -> tuple[subprocess.Popen, str]:
    """A lane that ends after a second in which nobody uses it, and its socket."""
    r, w = os.pipe()
    run = f"import asyncio, pathlib; from lane import cli; cli.ALONE = 1; asyncio.run(cli.serve(pathlib.Path({str(root)!r}), {{'given': {{}}, 'resume': False, 'fd': {w}}}))"
    p = subprocess.Popen([sys.executable, "-P", "-c", run], cwd=root, pass_fds=[w])
    os.close(w)
    with os.fdopen(r) as f:
        return p, f.readline().strip()


def test_a_lane_that_nobody_uses_ends(model, tmp_path):
    p, socket = serves(tmp_path / "project")
    assert socket and cli.running() and p.wait(20) == 0 and not cli.running()


def test_a_lane_stays_for_a_conversation_until_it_is_ended(model, tmp_path):
    """Also without a window and with nothing to do, as its variables are there."""
    p, socket = serves(tmp_path / "project")
    assert asyncio.run(cli.write(socket, "@main hello"))
    with pytest.raises(subprocess.TimeoutExpired):
        p.wait(15)
    asyncio.run(cli.tell(socket, "quit"))
    assert p.wait(20) == 0


def test_a_lane_ends_when_its_folder_is_gone(model, tmp_path):
    p, socket = serves(tmp_path / "project")
    assert asyncio.run(cli.write(socket, "@main hello"))
    (tmp_path / "project").rename(tmp_path / "gone")
    assert p.wait(40) == 0
