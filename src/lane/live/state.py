"""What this session is: where it lives and its links to the fixed core. Filled in by core/session.py."""
import os
from pathlib import Path

id = "main"  # this agent's name
root = Path.cwd()  # the project
home = Path.cwd() / ".lane"  # lib/, notes/, ui/
dir = home / "s" / "main"  # this session's own files
loop = live = shell = wire = None
config = {}
plugins = {}  # plugin modules with something for the agent (__all__)
parent = None
python_source = ""  # what chose the Python of this session
bash_tool = False  # the setting that brings back a tool of its own for bash, as it was when the session started
kit = "kit"  # the module name of kit.py
send = lambda op, **kw: None  # noqa: E731
hold = lambda text: None  # noqa: E731


def rel(p):
    try:
        return os.path.relpath(p, root)
    except ValueError:
        return str(p)


def upward():
    """The folders from the top of the repository down to the project."""
    top = next((p for p in [root, *root.parents] if (p / ".git").exists()), root)
    return [p for p in [root, *root.parents] if p == top or top in p.parents][::-1]
