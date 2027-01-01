"""lane in a pseudo terminal, as you start it."""

import contextlib
import os
import pty
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from lane.core import config

LANE = (sys.executable, "-m", "lane.cli")


@pytest.fixture
def terminal(model, tmp_path, request):
    argv = getattr(request, "param", LANE)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "TERM": "xterm"}

    class Terminal:
        project, seen = tmp_path / "project", bytearray()

        def read(self):
            with contextlib.suppress(OSError):
                while data := os.read(self.fd, 65536):
                    self.seen.extend(data)

        def until(self, test, timeout=20):
            end = time.time() + timeout
            while not (test in self.seen if isinstance(test, bytes) else test()):
                assert time.time() < end, f"{test}: {bytes(self.seen[-2000:])!r}"
                time.sleep(0.05)

        def type(self, text):
            os.write(self.fd, text.encode())

    t = Terminal()
    config.trust(t.project)
    t.pid, t.fd = pty.fork()
    if not t.pid:
        os.chdir(t.project)
        os.execvpe(argv[0], argv, env)
    threading.Thread(target=t.read, daemon=True).start()
    try:
        t.until(b"idle")
        yield t
    finally:
        subprocess.run(
            [sys.executable, "-m", "lane.cli", "stop"],
            env=env,
            cwd=t.project,
            capture_output=True,
            timeout=20,
        )
        with contextlib.suppress(OSError):
            os.killpg(t.pid, signal.SIGKILL)
        os.waitpid(t.pid, 0)
        os.close(t.fd)


pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded")


UV = ("uv", "run", "--no-project", "--offline", "--python", sys.executable, *LANE)


@pytest.mark.parametrize(
    "terminal",
    [LANE, pytest.param(UV, marks=pytest.mark.skipif(not shutil.which("uv"), reason="no uv"))],
    indirect=True,
    ids=["lane", "uv run lane"],
)
def test_suspending_stops_all_of_it(terminal, model):
    """With ctrl+z the shell must get the keyboard back; it waits for `lane` itself or for uv, not for the interface below it."""
    terminal.type("\x1a")
    terminal.until(lambda: os.WIFSTOPPED(os.waitpid(terminal.pid, os.WNOHANG | os.WUNTRACED)[1]))
    assert b"\x1b[?1049l" in terminal.seen
    terminal.seen.clear()
    os.killpg(terminal.pid, signal.SIGCONT)
    terminal.until(b"\x1b[?1049h")
    terminal.type("hello\r")
    terminal.until(lambda: model.requests)


GOOD = "from lane.ui.api import panel\n@panel('good', 'bottom')\ndef p(): return 'ALL IS WELL'\n"


def test_a_plugin_that_ends_the_interface_is_left_out(terminal, model, tmp_path):
    """A widget of a plugin may fail where only Textual is around it. What you were writing is still there, and so are the other plugins."""
    terminal.type("half a thought")
    terminal.until(b"thought")
    (tmp_path / "home/ui").mkdir()
    (tmp_path / "home/ui/good.py").write_text(GOOD)
    (tmp_path / "home/ui/bad.py").write_text("""
from textual.widgets import Static
from lane.ui.api import panel
class Bad(Static):
    def on_mount(self): 1 / 0
bad = Bad("x")
@panel("bad", "bottom")
def p(): return bad
""")
    terminal.until(
        b"failed at bad.py:5: ZeroDivisionError: division by zero. Starting it again without this plugin"
    )
    terminal.seen.clear()
    terminal.until(b"ALL IS WELL")
    terminal.until(b"bad.py failed at")
    terminal.type(" and more\r")
    terminal.until(lambda: model.requests)
    assert "half a thought and more" in model.text()
    assert (
        model.text().count("ZeroDivisionError") == 1
        and "interface plugin bad.py failed at bad.py:5: ZeroDivisionError" in model.text()
    )


@pytest.mark.parametrize(
    "terminal",
    [(sys.executable, "-c", "from lane import cli; cli.HUNG = 3; cli.main()")],
    indirect=True,
    ids=["3 s"],
)
def test_the_agent_hears_that_a_plugin_has_hung(terminal, model, tmp_path):
    f = tmp_path / "home/ui/slow.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.with_name("good.py").write_text(GOOD)
    terminal.type("before ")
    terminal.until(b"before")
    f.write_text(
        slow
        := "import time\nfrom lane.ui.api import panel\n@panel('p', 'bottom')\ndef p(): open('hangs', 'w').close(); time.sleep(60)\n"
    )
    terminal.until((terminal.project / "hangs").exists)
    terminal.type("it froze, ")
    terminal.until(b"stopped answering at slow.py:4. Starting it again without this plugin", 40)
    terminal.seen.clear()
    terminal.until(b"ALL IS WELL")
    terminal.type("hello\r")
    terminal.until(lambda: model.requests)
    assert "before it froze, hello" in model.text()
    assert "interface plugin slow.py stopped answering at slow.py:4" in model.text()
    f.write_text(slow.replace("time.sleep(60)", "return 'QUICK NOW'"))
    terminal.until(b"QUICK NOW")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_ended_from_outside_it_leaves_the_terminal_as_it_was(terminal, sig):
    terminal.seen.clear()
    os.kill(terminal.pid, sig)
    terminal.until(b"\x1b[?1049l")
    terminal.until(
        lambda: (
            not subprocess.run(
                ["pgrep", "-g", str(terminal.pid), "-f", "lane.ui.app"], capture_output=True
            ).stdout
        )
    )
    terminal.until(b"\x1b[?7h")
