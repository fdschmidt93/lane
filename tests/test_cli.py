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
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import linux
from rich.cells import cell_len

from lane import cli



@pytest.fixture
def place(tmp_path):
    run = tempfile.mkdtemp(prefix="lane-", dir="/tmp")  # socket paths must be short
    (tmp_path / "home").mkdir(), (tmp_path / "p/.git").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_KEY") and k not in ("VIRTUAL_ENV",)}
    env |= {"LANE_HOME": str(tmp_path / "home"), "XDG_RUNTIME_DIR": run, "LANE_NO_DESKTOP": "1", "TERM": "xterm-256color"}
    (tmp_path / "home/settings.json").write_text(json.dumps({"python": [sys.executable]}))
    yield tmp_path / "p", env
    subprocess.run([sys.executable, "-m", "lane.cli", "stop"], cwd=tmp_path / "p", env=env, capture_output=True, timeout=15)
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


def lane(place, *args, **kw):
    return subprocess.run([sys.executable, "-P", "-m", "lane.cli", *args], cwd=place[0], env=place[1], capture_output=True, text=True, timeout=30, **kw)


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
    t = Term(["-c"], *place)
    t.until("x = 6*7; x")
    t.type("/new exp\r")
    t.until("exp idle")
    t.type(">z = 5*5; z\r")
    t.until("> z = 5*5; z")
    time.sleep(1)
    t.type("/quit\r")
    t.end()
    t = Term(["-c"], *place)
    t.until("exp idle")
    assert json.loads((place[0] / ".lane/s/open.json").read_text()) == {"open": ["main", "exp"], "last": "exp"}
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
    time.sleep(1)
    t.type("/quit\r")
    t.end()
    t = Term(["-r"], *place)
    t.until("the second one")
    t.type("first")
    t.until("open it")
    t.type("\r")
    t.until("esc back")  # at the message that was found
    assert json.loads((place[0] / ".lane/s/open.json").read_text())["open"] == ["main"]
    t.type("\x1b")  # to the prompt
    t.until("message, /command")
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
    (d / "hang.py").write_text("from lane.ui.api import command\nimport time\n@command('hang')\ndef hang(a): time.sleep(1000)\n")
    t = Term([], *place)
    t.until("no model")
    time.sleep(1.5)
    t.type("/hang\r")
    t.until("without plugins", 20)
    t.until("no model")
    t.type("/quit\r")
    assert t.end() == 0


def test_run_without_a_model_says_what_to_do(place):
    r = lane(place, "run", "hello", stdin=subprocess.DEVNULL)
    assert r.returncode == 3 and "lane models" in r.stderr and r.stderr.count("\n") == 1 and lane(place, "ls").stdout == ""


def test_without_a_terminal(place):
    r = lane(place, stdin=subprocess.DEVNULL)
    assert r.returncode == 2 and "lane run" in r.stderr


# -- lane run, with the fake model ---------------------------------------------------------------------------------

@pytest.fixture
def run(model, tmp_path):
    """run(*args, input="") in the project; the environment is that of the test, see fake.py."""
    def run(*args, input="", **kw):
        return subprocess.run([sys.executable, "-P", "-m", "lane.cli", "run", *args], cwd=tmp_path / "project", capture_output=True, text=True, input=input, timeout=60, **kw)
    return run


def test_run_prints_the_answer_and_nothing_else(model, run):
    model.script["run"] = [{"python": "x = 1"}, "It is `one`."]
    r = run("what", "is $(x)?", input="a\u2028b\n")
    assert (r.returncode, r.stdout, r.stderr) == (0, "It is `one`.\n", "")
    assert model.requests[0]["messages"][1]["content"] == "what is $(x)?\n\n<input>\na\u2028b\n\n</input>"
    model.script["run"] = [{"bash": "false"}, "fixed"]
    r = run("-v", "-c", "--", "--json", "and fix it")
    assert r.stdout == "fixed\n" and "is a new one" in r.stderr.split("\n")[0] and "\n✗ $ false\n· 1 step, " in r.stderr and "0.0040" in r.stderr
    assert "It is `one`." in model.text() and model.requests[-1]["messages"][-3]["content"].endswith("\n--json and fix it")
    model.script["run-2"] = ["seen"]
    assert run(input="only this").stdout == "seen\n" and model.requests[-1]["messages"][1]["content"] == "only this"


def test_run_as_json(model, run, tmp_path):
    model.script["run"] = [{"python": "print(agent('look', name='kid').wait(20))"}, '```json\n{"n": 3}\n```']
    model.script["kid"] = ["found"]
    schema = tmp_path / "s.json"
    schema.write_text('{"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}')
    r = run("--json", "--schema", str(schema), "count")
    *blocks, last = map(json.loads, r.stdout.splitlines())
    assert last == {"kind": "result", "ok": True, "answer": '```json\n{"n": 3}\n```', "data": {"n": 3}, "cost": pytest.approx(0.006), "tokens": {"input": 3000, "cached": 0, "written": 0, "output": 300}, "session": "run"}
    assert {b["session"] for b in blocks} == {"run", "kid"} and not any(b.get("state") == "running" for b in blocks)
    model.script["*"] = [{"python": "show([{'a': 1}], 'x')\nshow('now a text', 'x')"}, "ok"]
    pane = [b for b in map(json.loads, run("--json", "show").stdout.splitlines()) if "pane" in b]
    assert [(b["kind"], "columns" in b) for b in pane] == [("table", True), ("say", False)]  # replaced as a whole
    model.script["*"] = ['{"n": 4}', "no", "no", "no"]
    assert run("--schema", str(schema), "count").stdout == '{"n": 4}\n'
    r = run("--schema", str(schema), "--json", "count")
    assert r.returncode == 1 and json.loads(r.stdout.splitlines()[-1])["ok"] is False and "not JSON" in r.stderr
    model.script["*"] = ["NaN", '{"n": 5}']
    assert run("--schema", schema.read_text(), "count").stdout == '{"n": 5}\n'
    for bad in ('{"type": "nonsense"}', '{"$ref": "#/nowhere"}', '{"$ref": "#"}', '{"type":\n'):
        r = run("--schema", bad, "count")
        assert r.returncode == 2 and r.stderr.count("\n") == 1, r


@pytest.mark.parametrize("args, code, says", [
    (["--cap", "0.001", "x"], 4, "spending cap"), (["--timeout", "2s", "x"], 4, "within 2 s"), (["-m", "nonsense-9", "x"], 3, "nonsense-9"),
    (["-m", "anthropic/claude-sonnet-5", "x"], 3, "ANTHROPIC_API_KEY"), ([], 2, "nothing to do"), (["-c", "x"], 2, "no run to continue"), (["--cap", "-1", "x"], 2, "dollars"),
    (["--timeout", "soon", "x"], 2, "10m"), (["-C", "nowhere", "x"], 2, "no folder nowhere"), (["--schema", "nofile", "x"], 2, "nofile"), (["--schema", "", "x"], 2, "--schema"), (["--colour", "x"], 2, "--help"),
    (["--port", "1", "x"], 2, "`lane serve`"),
])
def test_run_exit_codes(model, run, args, code, says):
    model.script["run"] = [{"bash": "sleep 50", "wait": 50}]
    r = run(*args)
    assert r.returncode == code and says in r.stderr and r.stderr.count("\n") == 1 and r.stdout == "", r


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
    assert "… > import time" in out and "✓ > import time" in out and "\x1b[KFine[31m.\r\n\r\nThe end\r\n" in out


def test_run_shows_a_step_with_wide_characters_in_one_line(model, tmp_path):
    model.script["run"] = [{"python": "x = '" + "日本語" * 30 + "'"}, "The end"]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    out = b""
    while "The end".encode() not in out:
        out += os.read(t.fd, 9999)
    assert t.end() == 0
    line = re.search(r"… > x = '[日本語]+…", out.decode())
    assert line and cell_len(line[0]) < 120


def test_run_says_what_it_waits_for(model, tmp_path):
    model.script["run"] = [{"python": "bg(bash, 'sleep 3', name='server')"}, "It runs.", "It has ended."]
    t = Term(["run", "go"], tmp_path / "project", os.environ)
    t.until("It runs."), t.until("… waiting for server"), t.until("It has ended.")
    assert t.end() == 0


def test_run_can_be_interrupted(model, tmp_path):
    model.script["run"] = [{"bash": "sleep 45678", "wait": 100}]
    # a shell ignores this signal for what it runs in the background, and that is inherited
    normal = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
    p = subprocess.Popen([sys.executable, "-P", "-m", "lane.cli", "run", "x"], cwd=tmp_path / "project", stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, preexec_fn=normal)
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
    p = subprocess.run([sys.executable, "-P", "-m", "lane.cli", "run", "--json", "x"], cwd=tmp_path / "project", stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.PIPE, timeout=30)
    os.close(w)
    assert p.returncode == 1 and p.stderr == b""


@linux
def test_run_when_the_answer_cannot_be_written(model, tmp_path):
    sh = lambda script: subprocess.run(["sh", "-c", script, sys.executable], cwd=tmp_path / "project", stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=30)
    r = sh('"$0" -P -m lane.cli run x > /dev/full')
    assert r.returncode == 1 and r.stderr == "lane: cannot write the answer: No space left on device\n"
    r = sh('"$0" -P -m lane.cli run x >&-')
    assert r.returncode == 0 and r.stderr == ""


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
            t.until("another sandbox")
            assert t.end() == 2
        assert cli.find(tmp_path / "project") == socket
    finally:
        subprocess.run([sys.executable, "-P", "-m", "lane.cli", "stop"], cwd=tmp_path / "project", timeout=20)


def test_it_says_in_one_line_why_it_does_not_start(model, tmp_path):
    (tmp_path / "home/settings.json").write_text("{nonsense")
    r = subprocess.run([sys.executable, "-P", "-m", "lane.cli", "acp"], cwd=tmp_path / "project", capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert r.returncode == 1 and r.stderr.startswith("lane: lane does not start: ") and "settings.json" in r.stderr and r.stderr.count("\n") == 1


def test_after_its_folder_was_renamed_it_says_how_to_end_it(model, tmp_path):
    cli.start(tmp_path / "project", {})
    [d] = cli.running()
    (tmp_path / "project").rename(tmp_path / "renamed")
    r = subprocess.run([sys.executable, "-P", "-m", "lane.cli", "acp"], cwd=tmp_path / "renamed", capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    os.kill(d["pid"], signal.SIGTERM)
    assert f"`kill {d['pid']}`" in r.stderr and r.stderr.count("\n") == 1, r


def test_what_is_wrong_around_it_is_one_line_too(model, tmp_path):
    def sh(script):
        r = subprocess.run(["bash", "-c", script], cwd=tmp_path / "project", capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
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
    ps = [subprocess.Popen([sys.executable, "-c", "input()", "_serve", root, "{}"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) for root in (ending, odd)]
    try:
        for p, root, socket in zip(ps, (ending, odd), ("gone", "home")):
            (cli.run_dir() / f"{p.pid}.json").write_text(json.dumps({"root": root, "pid": p.pid, "socket": str(tmp_path / socket)}))
        end = time.time() + 10
        while len(cli.running()) < 2 and time.time() < end:  # not there at once
            time.sleep(0.01)
        assert {d["root"] for d in cli.running()} == {ending, odd}
        assert cli.find(ending) is None and cli.find(odd) == str(tmp_path / "home")
    finally:
        [p.communicate() for p in ps]
    assert cli.running() == []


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


def test_ended_while_the_interface_starts_again(model, tmp_path):
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/bad.py").write_text("import os\nfrom lane.ui.api import command\n@command('die')\ndef die(args): os._exit(1)\n")
    t = Term([], tmp_path / "project", os.environ)
    t.until("main idle"), t.type("/die\r"), t.until("Starting it again")
    time.sleep(0.2)
    os.kill(t.pid, signal.SIGTERM)
    assert t.end(5) == 256 - signal.SIGTERM
    os.kill(cli.running()[0]["pid"], signal.SIGTERM)


def test_two_windows_at_once(model, tmp_path):
    ts = [Term([], tmp_path / "project", os.environ) for _ in range(2)]
    for t in ts:
        t.until("main idle")
    ts[0].type("/quit\r")
    assert [t.end() for t in ts] == [0, 0]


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
    t.until("Are they yours")
    t.type("fix the tests\r")  # typed before the question was there: neither lost in silence nor taken for a no
    t.until("Are they yours")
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
    assert what("stop") == ("stop", []) and what("stop the server") == (None, ["stop", "the", "server"])
    assert what("-- stop") == (None, ["stop"]) and what("run -v -- run --json") == ("run", ["run", "--json"])
    assert what("models gpt") == ("models", ["gpt"]) and what("models are slow today") == (None, ["models", "are", "slow", "today"])
    assert what("serve --port 1") == ("serve", []) and what("fix it -m x now") == (None, ["fix", "it", "now"])
    kind = lambda *argv: (lambda a, _, words: (a.sandbox, words))(*cli.parse(["run", *argv]))
    assert kind("--sandbox", "fix it") == ("on", ["fix it"]) and kind("fix it", "--sandbox") == ("on", ["fix it"]) and kind("fix it") == (None, ["fix it"])
    assert kind("--sandbox=closed", "x") == kind("--sandbox", "closed", "x") == ("closed", ["x"]) and kind("--sandbox", "--", "closed") == ("on", ["closed"])


def test_help_fits_one_screen(run, tmp_path):
    lines = lane((tmp_path, os.environ), "--help").stdout.splitlines()
    assert len(lines) <= 24 and max(map(len, lines)) <= 80
    assert lane((tmp_path, os.environ), "help").stdout.splitlines() == lines and lane((tmp_path, os.environ), "--version").stdout.startswith("lane ")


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
    p = subprocess.Popen([sys.executable, "-P", "-m", "lane.cli", "serve", "--port", "0", "--sandbox=off", "-C", "sub"], cwd=tmp_path / "project", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, env={**os.environ, "LANE_TOKEN": "abc"})
    try:
        said = p.stdout.readline()
        assert "abc" not in said  # it ends up in logs
        url = re.search(r"http://127\.0\.0\.1:\d+/", said)[0]
        get = lambda token: urllib.request.urlopen(urllib.request.Request(f"{url}chats", headers={"Authorization": f"Bearer {token}"}), timeout=10)
        with get("abc") as r:
            assert json.load(r) == []
        with pytest.raises(urllib.error.HTTPError, match="401"):
            get("abd")
        assert (tmp_path / "project/sub/.lane").exists() and not (tmp_path / "project/.lane").exists()  # not all of the project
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


@pytest.mark.parametrize("answer", ["y", "n"])
def test_a_new_folder_runs_nothing_before_you_trust_it(place, answer):
    """Its .venv can be any program. Without trust agents work, but on lane's own Python; you are asked once."""
    p, env = place
    python = p / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\ntouch {p}/ran\nexec {sys.executable} \"$@\"\n")
    python.chmod(0o755)
    (p / ".lane/plugins").mkdir(parents=True)
    (p / ".lane/plugins/its.py").write_text(f"open('{p}/loaded', 'w')\n")
    Path(env["LANE_HOME"], "settings.json").unlink()  # it names a Python
    t = Term([], p, env, trust=False)
    t.until("Do you trust this folder?")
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
    t.until("Do you trust this folder?" if answer == "n" else "idle", 60)
    t.type("\x04")
    t.end()
