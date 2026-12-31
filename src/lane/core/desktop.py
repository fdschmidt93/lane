"""Notifications of the desktop, for when you look at something else."""

import os
import shutil
import sys


def command(title, text, urgent=False):
    """The command of this machine for it, or None; over ssh the desktop is on another one."""
    if os.environ.get("LANE_NO_DESKTOP"):
        return None
    if "SSH_CONNECTION" in os.environ:  # herdr does not hand on what signal() sends, but takes a command
        return [os.environ.get("HERDR_BIN_PATH") or "herdr", "notification", "show", title[:200], "--body", text[:1000]] if "HERDR_ENV" in os.environ else None
    if sys.platform == "darwin":
        return ["osascript", "-e", "on run a", "-e", "display notification (item 2 of a) with title (item 1 of a)", "-e", "end run", title[:200], text[:1000]]
    if shutil.which("notify-send"):
        return ["notify-send", "-a", "lane", "-u", "critical" if urgent else "normal", "--", title[:200], text[:1000]]
    return None


def signal(title, text):
    """What asks the terminal for one, also through ssh and tmux."""
    code = f"\x1b]9;{''.join(c if c.isprintable() else ' ' for c in f'{title}: {text}'[:400])}\x1b\\"
    return "\x1bPtmux;" + code.replace("\x1b", "\x1b\x1b") + "\x1b\\" if "TMUX" in os.environ else code
