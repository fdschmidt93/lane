"""How fast the harness itself is and what it needs. No model is asked: a script answers."""

import fcntl
import json
import os
import pty
import secrets
import select
import shutil
import struct
import subprocess
import sys
import termios
import time

from lane.core.conversations import Conversations

from .. import measure, shell
from ..harness import Lane, Pi
from ..report import lines
from ..wall import children, used

MARK = "¤"
STEPS = (
    shell("cat calc.py test_calc.py; ls"),
    shell("python3 test_calc.py"),
    shell("sed -i 's/a - b/a + b/' calc.py"),
    shell("python3 test_calc.py && echo fixed"),
    "The sign was wrong; the test passes now.",
)


@measure
def start(h: Lane | Pi) -> dict[str, float]:
    """from the command until a letter you type stands on the screen"""
    known(h)
    return opened(h, h.interface)


@measure
def long_conversation(h: Lane | Pi) -> dict[str, float]:
    """the same with a conversation of 300 questions that is continued"""
    (there := h.folder / "work/.lane/s").mkdir(parents=True)
    s = there / (its := Conversations(there)).make("main")
    its.show(s.name)
    messages, blocks = [{"role": "system", "content": "x"}], []
    for i in range(300):
        question, answer = f"question {i}", f"answer {i} " + "word " * 200
        messages += [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
        blocks += [
            {"id": f"main-1.1-{2 * i + 1}", "kind": "user", "text": question, "state": "done"},
            {"id": f"main-1.1-{2 * i + 2}", "kind": "text", "md": answer, "state": "done"},
        ]
    for name, rows in ("messages", messages), ("blocks", blocks):
        (s / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    known(h)
    return opened(h, [*h.interface, "-c"])


long_conversation.only = "lane"


def known(h: Lane | Pi) -> None:
    """Else lane asks first whether you trust the folder, and whether the conversations are yours."""
    if not isinstance(h, Lane):
        return
    do = "from pathlib import Path; from lane.core import config; config.trust(Path.cwd()); config.sessions(Path.cwd(), own=True)"
    subprocess.run(h.behind([sys.executable, "-P", "-c", do]), env={}, check=True)


def opened(h: Lane | Pi, command: list[str]) -> dict[str, float]:
    """Type until it shows, then look how much memory it needs."""
    began, screen, typed = time.monotonic(), b"", 0
    pid, fd = pty.fork()
    if not pid:
        a = termios.tcgetattr(0)
        a[3] &= ~termios.ECHO  # else the terminal shows it, not the program
        termios.tcsetattr(0, termios.TCSANOW, a)
        os.execvp("bwrap", h.behind(command, COLORTERM="truecolor"))
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    try:
        while MARK.encode() not in screen:
            if time.monotonic() - began > 30:
                raise TimeoutError(f"the letter does not show: {screen[-300:]!r}")
            if time.monotonic() - began > 0.05 + typed * 0.02:
                os.write(fd, MARK.encode())
                typed += 1
            if select.select([fd], [], [], 0.005)[0]:
                screen += os.read(fd, 65536)
        seconds, end = time.monotonic() - began, time.monotonic() + 2
        while time.monotonic() < end:  # until all of it has started
            if select.select([fd], [], [], 0.05)[0]:
                os.read(fd, 65536)
        return {"seconds": round(seconds, 3), "MiB": round(used(pid), 1)}
    finally:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
        os.close(fd)


@measure
def one_session(h: Lane | Pi) -> dict[str, float]:
    """a small task from the command line, with four commands"""
    return sessions(h, 1)


@measure
def ten_sessions(h: Lane | Pi) -> dict[str, float]:
    """ten of them at the same time, each a program of its own"""
    return sessions(h, 10)


def sessions(h: Lane | Pi, n: int) -> dict[str, float]:
    """Seconds until the last of them has made its first request, and until all are done; CPU seconds and memory for each."""
    folders, running, most, began = (
        [h.folder.parent / secrets.token_hex(3) for _ in range(n)],
        [],
        0,
        time.time(),
    )
    try:
        for folder in folders:
            (folder / "work").mkdir(parents=True)
            (folder / "work/calc.py").write_text("def add(a, b):\n    return a - b\n")
            (folder / "work/test_calc.py").write_text("from calc import add\nassert add(2, 2) == 4\n")
            one = type(h)(h.words, h.code).prepare(
                folder.name, None, folder, h.model, h.number, h.think, h.relay
            )
            h.provider.scripts[folder.name] = [], STEPS, {}, one
            with open(folder / "said.txt", "w") as said:
                command = one.behind(
                    [sys.executable, "/run/inside.py", *one.once("Repair the test that fails.")]
                )
                running.append(
                    subprocess.Popen(command, env={}, stdin=subprocess.DEVNULL, stdout=said, stderr=said)
                )
        while any(p.poll() is None for p in running) and time.time() - began < 120:
            children.cache_clear()
            most = max(most, sum(used(p.pid) for p in running))
            time.sleep(0.1)
        seconds = time.time() - began
        for folder in folders:
            if "a + b" not in (folder / "work/calc.py").read_text():
                raise RuntimeError(
                    f"a session did not do its task: {(folder / 'said.txt').read_text()[-300:]}"
                )
        first = max(lines(f / "requests.jsonl")[0]["at"] for f in folders) - began
        cpu = sum(float((f / "home/cpu").read_text()) for f in folders)
        return {
            "first request": round(first, 3),
            "seconds": round(seconds, 2),
            "CPU seconds each": round(cpu / n, 2),
            "MiB each": round(most / n, 1),
        }
    finally:
        for p in running:
            p.kill(), p.wait()
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
