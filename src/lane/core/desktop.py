"""Notifications of the desktop, for when you look at something else."""

import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable

from .wire import SessionInfo


def news(old: SessionInfo | None, new: SessionInfo, last_words: Callable[[], str]) -> tuple[str, str] | None:
    """Return (title, text) if something happened to an agent that you should be told about."""
    if old is None:
        return None
    if "error" in new and "error" not in old:
        return f"{new['name']} failed", new.get("error") or ""
    was_busy = old.get("status") in ("working", "background")
    is_through = new["status"] == "idle" and new.get("rests") and not old.get("rests")
    if was_busy and is_through:
        return f"{new['name']} has finished", last_words()
    return None


def send(title: str, text: str, urgent: bool | None, terminal: Callable[[str], object]) -> None:
    """By a command, or else terminal(codes) hands it to the terminal."""
    text = " ".join(text.split())
    if cmd := command(title, text, urgent):
        with contextlib.suppress(OSError):
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    else:
        terminal(signal(title, text))


def command(title: str, text: str, urgent: bool | None = False) -> list[str] | None:
    """The command of this machine for it, or None; over ssh the desktop is on another one."""
    if os.environ.get("LANE_NO_DESKTOP"):
        return None
    if "SSH_CONNECTION" in os.environ:
        if "HERDR_ENV" not in os.environ:
            return None
        herdr = os.environ.get("HERDR_BIN_PATH") or "herdr"  # it does not hand on what signal() sends
        return [herdr, "notification", "show", title[:200], "--body", text[:1000]]
    if sys.platform == "darwin":
        return [
            "osascript",
            "-e",
            "on run a",
            "-e",
            "display notification (item 2 of a) with title (item 1 of a)",
            "-e",
            "end run",
            title[:200],
            text[:1000],
        ]
    if shutil.which("notify-send"):
        return [
            "notify-send",
            "-a",
            "lane",
            "-u",
            "critical" if urgent else "normal",
            "--",
            title[:200],
            text[:1000],
        ]
    return None


def signal(title: str, text: str) -> str:
    """What asks the terminal for one, also through ssh and tmux."""
    code = f"\x1b]9;{''.join(c if c.isprintable() else ' ' for c in f'{title}: {text}'[:400])}\x1b\\"
    return "\x1bPtmux;" + code.replace("\x1b", "\x1b\x1b") + "\x1b\\" if "TMUX" in os.environ else code
