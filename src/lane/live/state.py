"""What this session is: where it lives and its links to the fixed core. Filled in by core/session.py."""
import os
from pathlib import Path

from lane.core import box

id = "main"  # this agent's name
ids = "main"  # what the ids of its blocks begin with, also when the user has given it another name
root = Path.cwd()  # the project
home = Path.cwd() / ".lane"  # lib/, notes/, ui/
dir = home / "s" / "main"  # this session's own files
loop = live = shell = wire = None
config = {}
ended = []  # jobs that have ended in the processes before this one: {"name", "ended", "how", …}
broken = {}  # {hook: why nothing passes it}, as a plugin that guards there cannot be loaded, see Session.guarded()
plugins = {}  # plugin modules with something for the agent (__all__)
parent = None
python_source = ""  # what chose the Python of this session
bash_tool = False  # the setting that brings back a tool of its own for bash, as it was when the session started
kit = "kit"  # the module name of kit.py
send = lambda op, **kw: None  # noqa: E731
hold = lambda text: None  # noqa: E731


def standing(path):
    """This path, but an error if the project or the worktree that it is in is gone: then the work stops, and does not go on in another place."""
    path = Path(path)
    for place in (dir.parent.parent.parent, home.parent, root):
        if (place == path or place in path.parents) and (why := box.gone(place, home)):
            raise FileNotFoundError(f"{why}. Nothing was done")
    return path


def make(folder):
    """This folder, made if it is not there."""
    standing(folder).mkdir(parents=True, exist_ok=True)
    return folder


def here():
    """The folder that Python is in. Names count from there everywhere, as for open()."""
    standing(root)
    try:
        return root if os.path.samefile(root, ".") else Path.cwd()  # by the name that you know it by
    except FileNotFoundError:
        raise FileNotFoundError(f"the folder that Python is in is gone. Nothing was done; os.chdir({str(root)!r}) goes back to the project") from None


def path(name):
    """The file that a name means."""
    p = Path(os.path.expanduser(name))
    return p if p.is_absolute() else here() / p


def rel(p):
    try:
        return os.path.relpath(p, root)
    except ValueError:
        return str(p)


def upward():
    """The folders from the top of the repository down to the project."""
    top = next((p for p in [root, *root.parents] if (p / ".git").exists()), root)
    return [p for p in [root, *root.parents] if p == top or top in p.parents][::-1]
