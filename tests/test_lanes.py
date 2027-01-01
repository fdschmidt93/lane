"""`lanes`, one window for all projects: in a real terminal, with real lanes whose model is made up."""

import asyncio
import contextlib
import fcntl
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest
from textual.color import Color

from lane import cli, lanes
from lane.client import Client, find, running
from lane.core import procs
from lane.ui.choices import span
from lane.ui.ground import Ground

pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded")
BASH = shutil.which(
    "bash"
)  # dash, the sh of many, neither ends its jobs when it is ended nor takes the terminal back as it was
LIST, HERE = "close, all go on", "? keys"  # what is on the screen in the list, and in a lane


class Window:
    """A terminal in which a program runs. It answers what a program asks a terminal."""

    def __init__(self, *command, cwd, env=None):
        self.pid, self.fd = pty.fork()
        if not self.pid:
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.chdir(cwd)
            os.execve(command[0], command, {**os.environ, "TERM": "xterm-256color", **(env or {})})
        self.out, self.open = "", True
        self.size(120, 40)
        threading.Thread(target=self.read, daemon=True).start()

    def size(self, width, height):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))

    def read(self):
        while self.open:
            try:
                data = os.read(self.fd, 65536).decode(errors="replace")
            except OSError:
                return
            if "\x1b[c" in data:
                os.write(self.fd, b"\x1b[?62c")
            self.out += data

    @property
    def text(self):
        return re.sub(r"\x1b(\[[0-9;?<>=$]*[A-Za-z]|\][^\x1b]*\x1b\\)", "", self.out)

    def until(self, text, timeout=30):
        """Wait until this was drawn since the last time."""
        until(lambda: text in self.text, timeout, lambda: f"no {text!r} in {self.text[-1500:]!r}")
        time.sleep(0.05)  # the rest of the same frame
        said, self.out = self.text, ""
        return said

    def type(self, text):
        self.out = ""
        os.write(self.fd, text.encode())

    def go(self, name):
        """From the list into a lane."""
        self.type(f"{name}\r")
        return self.until(HERE)

    def back(self):
        self.type("\x1b[D")
        return self.until(LIST)

    def delete(self):
        """Stop the chosen lane."""
        self.type("\x1b[3~"), self.until("delete again")
        time.sleep(0.3), self.type("\x1b[3~")

    def ended(self, timeout=20):
        got = []
        until(
            lambda: got.append(os.waitpid(self.pid, os.WNOHANG | os.WUNTRACED)) or got[-1][0],
            timeout,
            lambda: (
                f"still there: {self.text[-1500:]!r}"
                + subprocess.run(
                    ["ps", "-eo", "pid,ppid,pgid,tpgid,stat,wchan:20,args"], capture_output=True, text=True
                ).stdout.replace("import signal; ", "UI ")[-6000:]
            ),
        )
        return "stopped" if os.WIFSTOPPED(got[-1][1]) else os.waitstatus_to_exitcode(got[-1][1])


def until(test, timeout=20, says=lambda: "timeout"):
    end = time.time() + timeout
    while not test():
        assert time.time() < end, says()
        time.sleep(0.03)


@pytest.fixture
def desk(model, tmp_path):
    """Three projects that you trust, and `desk.open()` for a window with `lanes`."""

    class Desk:
        projects, windows, home = (
            {n: tmp_path / f"home/repos/{n}" for n in ("alpha", "bravo", "carol")},
            [],
            tmp_path / "home",
        )

        def open(self, *command, cwd=tmp_path, **env):
            w = Window(*(command or (sys.executable, "-P", "-m", "lane.lanes")), cwd=cwd, env=env)
            self.windows.append(w)
            if not command:
                w.until(LIST)
            return w

        def lane(self, name, *args):
            """A window with `lane`, started elsewhere."""
            w = self.open(sys.executable, "-P", "-m", "lane.cli", *args, cwd=self.projects[name])
            w.until(HERE)
            return w

        def interfaces(self):
            """The processes of all windows that were opened from `lanes`."""
            return [
                p for w in self.windows for p in procs.of_session({w.pid: 0}) if p != w.pid and procs.born(p)
            ]

        def runs(self, name):
            return bool(find(self.projects[name]))

    for p in Desk.projects.values():
        (p / ".git").mkdir(parents=True)
    os.environ["HOME"], was = str(tmp_path / "home"), os.environ.get("HOME")
    (tmp_path / "home/trust.json").write_text(
        json.dumps({"projects": [str(p) for p in Desk.projects.values()]})
    )
    d = Desk()
    yield d
    os.environ["HOME"] = was
    for w in d.windows:
        w.open = False
        for p in [*d.interfaces(), w.pid]:
            with contextlib.suppress(ProcessLookupError):
                os.kill(p, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(w.pid, 0)
    for x in running():
        with contextlib.suppress(ProcessLookupError):  # it was just ending
            os.kill(x["pid"], signal.SIGCONT)
        subprocess.run(
            [sys.executable, "-P", "-m", "lane.cli", "-C", x["root"], "stop"], capture_output=True, timeout=20
        )
        until(lambda: not procs.born(x["pid"]))


async def ask(root, op, **fields):
    c = await Client.open(find(root))
    state = await anext(c)
    try:
        return await c.ask(op, **fields) if op != "state" else state
    finally:
        await c.close()


def test_there_and_back(desk, model):
    """What was said while you were away is there when you come back, in a window that has another size by then, and what you were writing, too."""
    gate = desk.home / "go"
    model.script["main"] = [{"bash": f"until [ -e {gate} ]; do sleep 0.05; done"}, "the long answer"]
    w = desk.open()
    w.go("alpha")
    w.type("work\r"), w.until("until ["), w.back()
    w.until("working")
    w.go("bravo"), w.back()
    w.go("alpha"), w.back()
    time.sleep(1.5)
    assert not [
        c for c in asyncio.run(ask(desk.projects["alpha"], "state"))["sessions"] if c["status"] != "working"
    ]
    gate.touch()
    w.until("has finished")
    w.size(100, 30)
    said = w.go("alpha")
    assert "the long answer" in said or w.until("the long answer")
    w.type("half a tho\x1a")  # ctrl+z goes back, too, also from a message
    w.until(LIST), w.type("\r"), w.until("half a tho"), w.type("ught\r")
    until(lambda: "half a thought" in model.text())


def test_what_happens_elsewhere(desk, model):
    """A lane that is started elsewhere shows up, one that ends goes, and it ends as if nobody had listed it."""
    model.script["main"] = [{"python": "from lane.api import ask; ask('Blue or red?')"}, "fine"]
    w = desk.open()
    other = desk.lane("bravo")
    w.until("idle")
    other.type("go\r")
    w.until("asks: Blue or red?")
    w.go("bravo")
    w.type("blue\r")
    w.until("fine"), w.back()
    other.type("/quit\r")
    assert other.ended() == 0 and desk.runs("bravo")  # we still have it open
    other = desk.lane("carol")
    w.until("carol  idle")
    other.type("/quit\r")
    assert other.ended() == 0
    until(lambda: not desk.runs("carol"), 5)


def test_a_conversation_that_is_paused_has_not_finished(desk, model):
    model.script["main"] = [{"bash": "sleep 60", "wait": 100}]
    w = desk.open()
    w.go("alpha"), w.type("go\r"), w.until("sleep 60"), w.type("/pause\r"), w.until("paused")
    w.back(), w.until("‖ paused")
    assert "has finished" not in w.text


@pytest.mark.parametrize("where", ["here", "ssh"])
def test_news_of_a_lane_while_you_are_in_another_one(desk, model, tmp_path, where):
    """The desktop tells you once, and from which project; over ssh the terminal does."""
    (tmp_path / "bin").mkdir()
    (
        (tmp_path / "bin/notify-send").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/told\n'),
        (tmp_path / "bin/notify-send").chmod(0o755),
    )
    gate = desk.home / "go"
    model.script["main"] = [
        {
            "python": f"import time, os\nfrom lane.api import ask\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.05)\nask('Blue or red?')"
        },
        "Thanks.",
        {"bash": "sleep 2", "wait": 100},
        "All is painted.",
    ]
    env = {k: v for k, v in os.environ.items() if k not in ("LANE_NO_DESKTOP", "SSH_CONNECTION")}
    w = Window(
        "/usr/bin/env",
        "-u",
        "LANE_NO_DESKTOP",
        "-u",
        "HERDR_ENV",
        "-u",
        "TMUX",
        *(["SSH_CONNECTION=x"] if where == "ssh" else ["-u", "SSH_CONNECTION"]),
        sys.executable,
        "-P",
        "-m",
        "lane.lanes",
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}/bin:{env['PATH']}"},
    )
    desk.windows.append(w)
    w.until(LIST)
    w.go("alpha"), w.type("go\r"), w.until("no output yet"), w.back(), w.go("bravo")
    gate.touch()
    if where == "ssh":
        return until(lambda: "\x1b]9;main asks · alpha: Blue or red?\x1b\\" in w.out)
    until((tmp_path / "told").exists)
    assert "main asks · alpha Blue or red?" in (tmp_path / "told").read_text()
    w.type("\x1b[D")
    assert "asks: Blue or red?" in w.until(LIST) + w.text
    asks = asyncio.run(ask(desk.projects["alpha"], "state"))["asks"]
    asyncio.run(ask(desk.projects["alpha"], "answer", id=asks[0]["id"], answer="blue"))
    time.sleep(1)
    assert "finished" not in (tmp_path / "told").read_text()  # you see it in the list
    w.go("alpha"), w.type("again\r"), w.until("sleep 2"), w.back(), w.go("bravo")
    until(lambda: "main has finished · alpha All is painted." in (tmp_path / "told").read_text(), 8)
    assert (tmp_path / "told").read_text().count("Blue or red?") == 1


@pytest.mark.parametrize("how", ["stopped", "killed"])
def test_a_lane_that_ends_while_you_are_in_it(desk, how):
    """You read that and why, with what you were writing, before you are in the list again."""
    w = desk.open()
    w.go("alpha"), w.type("half a thought"), w.until("half a thought")
    if how == "stopped":
        cli.main(["-C", str(desk.projects["alpha"]), "stop"])
    else:
        os.kill(running()[0]["pid"], signal.SIGKILL)
    said = w.until("any key: back to the list")
    assert ("as with `lane stop`" if how == "stopped" else "unexpectedly") in said
    assert "half a thought" in said
    w.type(" "), w.until(LIST)


def test_one_that_crashes_and_one_that_hangs(desk):
    w = desk.open()
    w.go("alpha"), w.back(), w.go("bravo"), w.back(), w.go("carol"), w.back()
    pids = {Path(d["root"]).name: d["pid"] for d in running()}
    os.kill(pids["alpha"], signal.SIGKILL)
    until(lambda: not desk.runs("alpha"))
    said = w.go("alpha")  # a new one
    assert "unexpectedly" not in said and desk.runs("alpha")
    w.back()
    os.kill(pids["bravo"], signal.SIGSTOP)
    second = desk.open()
    second.until("does not answer")
    second.go("carol")  # and all else goes on
    w.type("/quit\r")
    assert w.ended(40) == 0 and "~/repos/bravo" in w.text
    os.kill(pids["bravo"], signal.SIGCONT)
    assert all(map(desk.runs, desk.projects))


def test_an_interface_that_was_killed_while_it_slept(desk):
    w = desk.open()
    w.go("alpha"), w.back()
    for p in desk.interfaces():
        os.kill(p, signal.SIGKILL)
    time.sleep(1.5)
    w.go("alpha"), w.back()
    assert desk.runs("alpha")


def test_updated_meanwhile(desk, tmp_path):
    """lane's own files change while one sleeps: it goes on as it was, and says so."""
    shutil.copytree(
        Path(cli.__file__).parent, tmp_path / "code/lane", ignore=shutil.ignore_patterns("__pycache__")
    )
    w = Window(
        sys.executable, "-P", "-m", "lane.lanes", cwd=tmp_path, env={"PYTHONPATH": str(tmp_path / "code")}
    )
    desk.windows.append(w)
    w.until(LIST)
    w.go("alpha"), w.back()
    for f in ("core/supervisor.py", "ui/app.py", "lanes.py"):
        with open(tmp_path / "code/lane" / f, "a") as x:
            x.write("\n# newer\n")
    w.go("alpha"), w.type("hello\r"), w.until("done"), w.back()
    w.go("bravo"), w.back(), w.go("alpha"), w.back()


def test_a_folder_that_is_gone(desk):
    w = desk.open()
    w.go("alpha"), w.back()
    shutil.rmtree(desk.projects["bravo"])
    w.type("bravo\r"), w.until("this folder is gone")
    w.type("\x1b\x1b"), time.sleep(0.3)
    w.go("alpha"), w.back()
    w.type("~/nothing-here\r"), w.until("there is no folder")


def test_a_lane_whose_folder_was_moved_asks_nothing_of_you(desk, model):
    model.script["main"] = [{"python": "from lane.api import ask; ask('Blue or red?')"}, "fine"]
    w = desk.open()
    w.go("alpha"), w.type("go\r"), w.until("Blue or red?"), w.back(), w.until("asks: Blue or red?")
    desk.projects["alpha"].rename(desk.home / "moved")
    w.until("this folder is gone")
    (desk.home / "moved").rename(desk.projects["alpha"])  # for the end of the test


def test_only_lanes_until_you_type(desk):
    (desk.home / "work/python/tools/garmin").mkdir(parents=True)
    w = desk.open()
    time.sleep(1.5)
    assert "work" not in w.text and "bravo" not in w.text
    w.type("garm"), w.until("~/work/python/tools/garmin")
    w.type("\x1b"), w.until("No lane runs")


def test_your_shell(desk):
    """`lane` in it is opened by `lanes`; the shell sleeps meanwhile, and is where it was when you want it again."""
    (desk.home / ".hidden/new").mkdir(parents=True)
    lane = f"{sys.executable} -P -m lane.cli"
    w = desk.open(cwd=desk.home, SHELL="/bin/sh")
    w.type("!"), w.until("$ ")
    w.type("cd .hidden/new; x=still\r"), w.until("$ ")
    w.type(f"{lane} --version\r")
    assert "lane 0" in w.until("$ ")  # this opens nothing
    w.type(f"{lane} 'the first words'\r"), w.until("the first words"), w.back()
    assert find(desk.home / ".hidden/new")
    w.type("!"), time.sleep(0.5), w.type("echo $x $(basename $PWD)\r"), w.until("still new")
    w.type("cd ../../repos/alpha\r"), w.until("$ ")
    w.type(f"{lane}\r"), w.until(HERE), w.back()
    assert desk.runs("alpha")
    w.type("!"), time.sleep(0.5), w.type("exit\r"), w.until(LIST)
    w.type("!"), w.until("$ ")
    w.type("exit\r"), w.until(LIST)


def test_the_preview_shows_bold_and_code():
    said = lanes.marked("it fell to **0.4**, see `a.py` and 2 * 3 * 4")
    assert said.plain == "it fell to 0.4, see a.py and 2 * 3 * 4" and [
        said.plain[s.start : s.end] for s in said.spans
    ] == ["0.4", "a.py"]


def test_closing_the_list_ends_nothing(desk, model):
    model.script["main"] = [{"bash": f"echo $$ > pid; exec sleep {600 + n}", "wait": 100} for n in range(2)]
    w = desk.open()
    for n in ("alpha", "bravo"):
        w.go(n), w.type("work\r"), until((desk.projects[n] / "pid").exists)
        w.back()
    w.go("carol"), w.type("not sent\x1a"), w.until(LIST)
    pids = [int((desk.projects[n] / "pid").read_text()) for n in ("alpha", "bravo")]
    w.type("alp"), w.type("\x03"), w.until("carol")  # that was for what is typed
    w.type("\x03")
    assert w.ended() == 0
    assert "not sent" in w.text and "lane goes on in" in w.text
    assert not desk.interfaces()
    time.sleep(1)
    assert all(map(desk.runs, desk.projects)) and all(map(procs.born, pids))
    w = desk.open()
    w.until("carol"), w.go("alpha")


def test_stopping_one(desk, model):
    """It takes a second press, and a key that is held down is one. The others go on."""
    model.script["main"] = [{"bash": "echo $$ > pid; exec sleep 600", "wait": 100}]
    w = desk.open()
    w.go("alpha"), w.type("work\r"), until((desk.projects["alpha"] / "pid").exists), w.back()
    w.go("bravo"), w.back()
    other = desk.lane("carol")
    w.type("carol"), w.until("carol  idle"), w.delete()
    until(lambda: not desk.runs("carol"), 5)
    assert other.ended() is not None
    w.type("\x1b"), w.until("bravo"), w.type("alpha")
    for _ in range(20):
        w.type("\x1b[3~"), time.sleep(0.03)
    time.sleep(0.5)
    assert desk.runs("alpha")
    w.type("\x1b[3~")
    until(lambda: not desk.runs("alpha"), 10)
    until(lambda: not procs.born(int((desk.projects["alpha"] / "pid").read_text())), 5)
    assert desk.runs("bravo")
    w.type("\x1b"), w.until("bravo"), w.go("alpha"), w.back()  # a new one


def test_the_chosen_one_stays_the_one_you_meant(desk):
    """Also when others come and go; after one was stopped it is the next."""
    other = desk.lane("bravo")
    w = desk.open()
    w.until("bravo"), desk.lane("alpha"), desk.lane("carol"), w.until("carol")
    w.delete()
    until(lambda: not desk.runs("bravo"), 5)
    assert other.ended() is not None and desk.runs("alpha")
    time.sleep(0.5), w.delete()
    until(lambda: not desk.runs("carol"), 5)
    assert desk.runs("alpha")


def test_before_you_stop_one_you_see_that_it_waits_for_a_timer(desk):
    w = desk.open()
    w.go("alpha"), w.type(">loop.timer(300, lambda: 1)\r"), w.until("1 timer")
    w.type("\x1b[D"), w.until("1 timer")
    w.type("\x1b[3~"), w.until("alpha: 1 timer")
    assert desk.runs("alpha")


def test_an_agent_that_is_new_and_already_through():
    """It is only noted: nothing was seen of its work."""
    told = []
    lane = lanes.Lane("/x", "", lambda *a: told.append(a))
    lane.take({"op": "state", "sessions": [], "asks": [], "blocks": {}})
    lane.take({"op": "session", "session": {"name": "main", "status": "idle", "rests": True}})
    assert not told and "main" in lane.sessions


def test_a_conversation_that_has_another_name():
    lane = lanes.Lane("/x", "")
    says = {"main": [{"id": "a", "kind": "text", "md": "hello"}]}
    lane.take(
        {"op": "state", "sessions": [{"name": "main", "status": "working"}], "asks": [], "blocks": says}
    )
    for _ in range(2):  # it says so each time
        lane.take({"op": "session", "session": {"name": "paper", "status": "working", "was": ["main"]}})
    assert [*lane.sessions] == ["paper"] and lane.last == "paper" and lane.said["paper"]
    lane.take({"op": "gone", "name": "paper"})
    assert not lane.sessions


def test_delete_within_what_is_typed(desk):
    desk.lane("alpha")
    w = desk.open()
    w.type("alxpha"), w.until("Nothing found")
    for key in ["\x1b[D"] * 4 + ["\x1b[3~"]:
        time.sleep(0.2), w.type(key)
    time.sleep(0.5)
    assert desk.runs("alpha")
    w.type("\r"), w.until(HERE)


def test_what_is_typed_early(desk):
    """It is not lost, and an Enter too many is no answer to a question that you have not seen."""
    (desk.home / "docs/new/.lane/ui").mkdir(parents=True)
    (desk.home / "docs/new/.lane/ui/its.py").touch()
    w = desk.open("/bin/sh", cwd=desk.home)
    w.type(f"{sys.executable} -P -m lane.lanes\ralp"), w.until("~/repos/alpha"), w.type("\x03")
    w.type("do ne"), w.until("~/docs/new"), w.type("\r\r"), w.until("Use them?")
    time.sleep(1), w.type("y\r"), w.until(HERE)


def test_what_you_have_not_sent_stays(desk):
    """Also when something else takes the place of the window."""
    lane = f"{sys.executable} -P -m lane.cli"
    w = desk.open(SHELL="/bin/sh")
    w.go("alpha"), w.type("first words\x1a"), w.until(LIST)
    w.type("!"), w.until("$ "), w.type(f"cd {desk.projects['alpha']}; {lane} hello\r")
    assert "first words" in w.until("~/repos/alpha")
    w.until("hello"), w.back()


def test_folders_that_have_gone(desk):
    """The one of a lane, and the one where you began."""
    here = desk.home / "here"
    here.mkdir()
    w = desk.open(cwd=here, SHELL="/bin/sh")
    desk.lane("alpha")
    w.until("alpha"), here.rmdir(), desk.projects["alpha"].rename(desk.home / "moved")
    w.type("\r"), w.until("this folder is gone")
    w.type("!"), w.until("$ "), w.type("pwd\r"), w.until(str(desk.home)), w.type("exit\r"), w.until(LIST)
    (desk.home / "moved").rename(desk.projects["alpha"])


def test_how_long_ago():
    hour = 3600
    times = [-1, 59.9, 60, hour - 1, hour, 47 * hour, 48 * hour, 100 * hour]
    assert [*map(span, times)] == ["0s", "59s", "1m", "59m", "1h", "47h", "2d", "4d"]


def test_only_what_you_type_is_opened_here(desk):
    """A lane that a script or another shell starts there is a window as everywhere."""
    lane = f"{sys.executable} -P -m lane.cli"
    w = desk.open(SHELL="/bin/sh")
    w.type("!"), w.until("$ "), w.type(f"cd {desk.projects['alpha']}; (exec sh)\r"), w.until("$ ")
    w.type(f"{lane}; echo now it is over\r"), w.until(HERE)
    time.sleep(0.5)
    assert "now it is over" not in w.text
    w.type("/quit\r"), w.until("now it is over"), w.type("exit\r"), w.type("exit\r"), w.until(LIST)


@pytest.mark.parametrize("shown", ["list", "lane", "shell"])
def test_killing_it_with_a_word(desk, shown):
    w = desk.open(SHELL="/bin/sh")
    w.go("alpha"), w.type("not sent"), w.until("not sent")
    if shown != "lane":
        w.type("\x1a"), w.until(LIST)
    if shown == "shell":
        w.type("!"), w.until("$ ")
    os.kill(w.pid, signal.SIGTERM)
    assert w.ended(8) == 0 and desk.runs("alpha")
    assert re.search(r"you were writing in \S*alpha:\r\nnot sent", w.text)
    assert not desk.interfaces()


def test_jobs_of_your_shell(desk):
    """They end with it, so it takes a second press."""
    w = desk.open(SHELL=BASH)
    (
        w.type("!"),
        w.until("$ "),
        w.type("sleep 300 & echo $! > ~/pid\r"),
        until((desk.home / "pid").exists),
        time.sleep(0.3),
    )
    pid = int((desk.home / "pid").read_text())
    w.type(f"{sys.executable} -P -m lane.cli @nobody hello\r"), w.until("$ ")  # opens nothing
    w.type(f"cd ~/repos/alpha; {sys.executable} -P -m lane.cli\r"), w.until(HERE), w.back()
    w.type("\x03"), w.until("1 job of your shell")
    assert procs.born(pid)
    time.sleep(0.3), w.type("\x03")
    assert w.ended() == 0 and desk.runs("alpha")
    until(lambda: not procs.born(pid), 5)


def test_a_name_that_is_no_text(desk):
    folder = os.fsencode(desk.home) + b"/docs/caf\xe9"
    os.makedirs(folder)
    w = desk.open()
    w.type("caf"), w.until("caf"), time.sleep(1), w.type("\r"), time.sleep(2)
    assert os.waitpid(w.pid, os.WNOHANG) == (0, 0), w.text  # whatever lane makes of it, the list goes on


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGHUP])
def test_no_window_is_left_without_the_list(desk, sig):
    """The terminal belongs to the shell again, also if `lanes` had no time to say goodbye."""
    w = desk.open(BASH, "--norc", cwd=desk.home)
    w.type(f"{sys.executable} -P -m lane.lanes\r"), w.until(LIST), w.go("alpha")
    here = [p for p in desk.interfaces() if b"lane.lanes" in Path(f"/proc/{p}/cmdline").read_bytes()]
    os.kill(here[0], sig)
    until(lambda: not desk.interfaces(), 8)
    w.type("echo still $((40 + 2))\r"), w.until("still 42")
    assert desk.runs("alpha")


def test_one_that_is_frozen_does_not_hold_up_the_list(desk):
    desk.lane("alpha")
    w = desk.open()
    w.until("alpha")
    pid = running()[0]["pid"]
    os.kill(pid, signal.SIGSTOP)
    w.delete(), w.type("zzz"), w.until("Nothing found", 3)
    os.kill(pid, signal.SIGCONT)


def test_the_terminal_turns_light(desk):
    """The list goes along at once, and a lane that slept meanwhile when you come back to it."""
    w, says = (
        desk.open(COLORTERM="truecolor"),
        "\x1b]10;rgb:3c3c/3838/3636\x1b\\\x1b]11;rgb:fbfb/f1f1/c7c7\x1b\\",
    )
    grey = "38;2;{};{};{}".format(*Ground(Color(60, 56, 54), Color(251, 241, 199)).grey.rgb)
    w.go("alpha"), w.back()
    w.type("\x1b[?997;2n"), until(lambda: "\x1b]11;?" in w.out, 5)
    w.type(says[:30]), time.sleep(0.02), w.type(says[30:])
    until(lambda: grey in w.out, 5)
    assert "rgb" not in w.text
    w.type("alpha\r"), until(lambda: "\x1b]11;?" in w.out, 5)
    w.type(says), until(lambda: grey in w.out, 5)
    w.type("mine"), w.until("mine")
    assert "rgb" not in w.text


def test_quitting_in_a_lane_ends_that_one(desk):
    w = desk.open()
    w.go("alpha"), w.back(), w.type("bravo\r"), w.until("idle  ~/repos/bravo")  # you see where you are
    w.type("/quit\r"), w.until(LIST)
    until(lambda: not desk.runs("bravo"), 5)
    assert desk.runs("alpha")


@pytest.mark.parametrize("how", ["closed", "killed", "ended"])
def test_the_terminal_is_closed_while_two_sleep(desk, model, how):
    """Nothing stays but the lanes. A shell has started this one, as usual."""
    w = desk.open("/bin/bash", "--norc", "-i")
    w.type(f"{sys.executable} -P -m lane.lanes\r"), w.until(LIST)
    w.go("alpha"), w.back(), w.go("bravo"), w.back()
    until(lambda: len(desk.interfaces()) == 5)  # for a moment also what one of them runs
    mine = desk.interfaces()
    if how == "closed":
        w.open = False
        w.type("x")  # so that read() ends
        time.sleep(0.2)
        os.close(w.fd)
    else:
        os.kill(
            next(
                p
                for p in mine
                if os.getpgid(p) == p and "lane.lanes" in Path(f"/proc/{p}/cmdline").read_text()
            ),
            signal.SIGKILL if how == "killed" else signal.SIGTERM,
        )
    until(lambda: not [p for p in mine if procs.born(p)], 10)
    time.sleep(0.5)
    assert desk.runs("alpha") and desk.runs("bravo")
    assert "Traceback" not in w.text


def test_the_terminal_is_closed_while_you_are_in_a_lane(desk):
    w = desk.open("/bin/bash", "--norc", "-i")
    w.type(f"{sys.executable} -P -m lane.lanes\r"), w.until(LIST)
    w.go("alpha"), w.back(), w.go("bravo")
    mine = desk.interfaces()
    w.open = False
    w.type("x"), time.sleep(0.2)
    os.close(w.fd)
    until(lambda: not [p for p in mine if procs.born(p)], 10)
    assert desk.runs("alpha") and desk.runs("bravo")


def test_ctrl_z(desk):
    """From a lane to the list, from there to the shell; `fg` is the list again."""
    w = desk.open("/bin/bash", "--norc", "-i")
    w.type(f"{sys.executable} -P -m lane.lanes\r"), w.until(LIST)
    w.go("alpha"), w.type("\x1a"), w.until(LIST)
    w.type("\x1a"), w.until("Stopped")
    w.type("echo it is $((40 + 2))\r"), w.until("it is 42")
    w.type("fg\r"), w.until(LIST)
    w.go("alpha"), w.back()
    alone = desk.open()  # no shell has started this one
    alone.type("\x1a"), alone.until("there is no shell")


def test_what_a_lane_says_when_it_does_not_start_stays_to_be_read(desk):
    w = desk.open()
    (desk.projects["alpha"] / ".lane").write_text("no folder")
    w.type("alpha\r")
    w.until("any key: back to the list")
    assert "\x1b[?1049l" not in w.out  # it would take away what stands there
    w.type("x"), w.until(LIST)
    w.go("bravo"), w.back()


# -- the folders -----------------------------------------------------------------------------------------------
def test_folders(tmp_path, monkeypatch):
    for d in (
        "a/.git",
        "a/src",
        "b/c/.git",
        "b/node_modules/x",
        ".cache/y",
        "d/.lane",
        "away/z",
        "b/deep/er",
    ):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "tree").mkdir(), (tmp_path / "tree/.git").write_text("gitdir: elsewhere")
    (tmp_path / "link").symlink_to(tmp_path)
    monkeypatch.setattr(lanes, "mounts", lambda: {str(tmp_path / "away")})
    got = {os.path.relpath(d, tmp_path): (git, lane) for d, git, lane in lanes.walk(str(tmp_path))}
    assert got == {
        "a": (True, False),
        "tree": (True, False),
        "b/c": (True, False),
        "b": (False, False),
        "d": (False, True),
        "b/deep": (False, False),
        "b/deep/er": (False, False),
    }
    assert [*got][-1] == "b/deep/er"  # the near ones first


def test_mounts():
    assert "/" in lanes.mounts()


def test_searching_folders():
    g = lanes.Group([f"/x/{n}" for n in ("repos/lane", "repos/plane", "docs/lane-notes", "l/a/nxe")])
    assert g.find("lane")[0][0] == "/x/repos/lane" and set(g.find("lane")[0]) == {
        "/x/repos/lane",
        "/x/repos/plane",
        "/x/docs/lane-notes",
    }
    assert g.find("docs lane")[0] == ["/x/docs/lane-notes"]
    many = lanes.Group(f"/x/{i % 97}/{i}/folder{i}" for i in range(30_000))
    began = time.perf_counter()
    for n in range(1, 8):
        many.find("folder2"[:n])
    assert time.perf_counter() - began < 1


def test_how_long_a_project_works_counts_from_when_it_began():
    lane = lanes.Lane("/x", "")
    lane.sessions = {"main": {"name": "main", "status": "working", "since": time.time() - 185}}
    assert lane.state()[-1].startswith("working 3m")


def test_a_failed_conversation_stands_as_failed_until_it_goes_on():
    """Also once you have seen it, as in lane itself; one that you stopped, too."""
    lane = lanes.Lane("/x", "")
    one = {"name": "main", "status": "idle", "done_at": 1, "seen": 1}
    for s, says in (
        (one | {"error": "no key"}, "failed: no key"),
        (one | {"status": "stopped"}, "stopped"),
        (one, "idle"),
    ):
        lane.sessions = {"main": s}
        assert lane.state()[-1] == says


def test_the_preview_says_how_each_conversation_stands_and_who_asks(monkeypatch):
    lane = lanes.Lane("/x", "")
    lane.sessions = {
        "main": {"name": "main", "status": "stopped"},
        "writer": {"name": "writer", "status": "working"},
        "helper": {"name": "helper", "status": "working", "parent": "writer"},
    }
    lane.asks = {"1": {"id": "1", "session": "helper", "question": "Which file?"}}
    board = lanes.Board.__new__(lanes.Board)
    board.lanes = {"/x": lane}
    said = board.about("/x", 60, 20).plain
    assert "? helper asks: Which file?" in said
    assert "■ main stopped" in said and "? writer asks" in said


def test_a_question_is_seen_beside_a_long_name_in_a_narrow_window():
    lane = lanes.Lane("/x", "")
    lane.sessions, lane.asks = {}, {"1": {"question": "Drop the table?"}}
    board = lanes.Board.__new__(lanes.Board)
    board.lanes, board.words = {"/work/an-evaluation-of-the-new-retrieval-model": lane}, ""
    line = board.line("/work/an-evaluation-of-the-new-retrieval-model", True, 40).plain
    assert "asks: Drop the" in line and "an-eval" in line


def test_of_many_conversations_the_preview_lists_those_that_matter_most():
    lane = lanes.Lane("/x", "")
    lane.sessions = {f"c{i}": {"name": f"c{i}", "status": "idle"} for i in range(30)}
    lane.sessions["late"] = {"name": "late", "status": "idle", "error": "no key"}
    board = lanes.Board.__new__(lanes.Board)
    board.lanes = {"/x": lane}
    said = board.about("/x", 60, 20).plain
    assert "late failed" in said and "more" in said and len(said.splitlines()) <= 20


def test_a_pipe_into_lane_at_name_arrives(desk, model):
    desk.lane("alpha")
    to = [sys.executable, "-P", "-m", "lane.cli", "-C", str(desk.projects["alpha"]), "@main", "review this"]
    subprocess.run(to, input="a piped diff", text=True, check=True, timeout=30, capture_output=True)
    until(lambda: model.requests and "a piped diff" in model.text())
