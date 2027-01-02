"""What this session is: where it lives and its links to the fixed core. Filled in by core/session.py."""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from lane.core import box

if TYPE_CHECKING:
    from IPython.core.interactiveshell import InteractiveShell

    from lane.core.live import Live
    from lane.core.loop import Loop
    from lane.core.wire import Wire

id: str = "main"  # this agent's name
ids = "main"  # what the ids of its blocks begin with, also when the user has given it another name
root = Path.cwd()  # the project
home = Path.cwd() / ".lane"  # lib/, notes/, ui/
dir = home / "s" / "main"  # this session's own files
# these four are there before anything of the session runs
loop: Loop = None  # ty: ignore[invalid-assignment]
live: Live = None  # ty: ignore[invalid-assignment]
shell: InteractiveShell = None  # ty: ignore[invalid-assignment]
wire: Wire = None  # ty: ignore[invalid-assignment]
config: dict[str, Any] = {}
# jobs that have ended in the processes before this one: {"name", "ended", "how", …}
ended: list[dict[str, Any]] = []
# {hook: why nothing passes it}, as a plugin that guards there cannot be loaded, see Session.guarded()
broken: dict[str, str] = {}
followed: list[str] = []  # names of events that other agents want to hear of this one, see Agent.on()
plugins: dict[str, ModuleType] = {}  # plugin modules with something for the agent (__all__)
parent: str | None = None  # the agent that has started this one
python_source: str = ""  # what chose the Python of this session
# the setting that brings back a tool of its own for bash, as it was when the session started
kit: str = "kit"  # the module name of kit.py
send: Callable[..., Any] = lambda op, **kw: None
hold: Callable[[str], None] = lambda text: None
# from here on they are there only in a session
call: Callable[..., Any]  # ask the supervisor and wait for its answer
request: Callable[..., Callable[..., Any]]  # ask it; what this returns waits for the answer
run: str  # the id of this process
given: set[str]  # the names that lane has put into the namespace
ui_changed: Callable[[], object]  # sync() calls it


def standing(path: Path) -> Path:
    """This path, but an error if the project or the worktree that it is in is gone: then the work stops, and does not go on in another place."""
    path = Path(path)
    for place in (dir.parent.parent.parent, home.parent, root):
        if (place == path or place in path.parents) and (why := box.gone(place, home)):
            raise FileNotFoundError(f"{why}. Nothing was done")
    return path


def make(folder: Path) -> Path:
    """This folder, made if it is not there."""
    standing(folder).mkdir(parents=True, exist_ok=True)
    return folder


def store(file: Path, data: bytes, mode: int = 0o666) -> None:
    """Beside the file first, then in its place, so that no half of it is ever there. A link stays a link."""
    standing(file)
    real = Path(os.path.realpath(file))
    real.parent.mkdir(parents=True, exist_ok=True)
    if exists := real.exists():
        old = real.stat()
        if (
            old.st_nlink > 1
            or (old.st_uid, old.st_gid) != (os.geteuid(), os.getegid())
            or not os.access(real, os.W_OK)
            or not os.access(real.parent, os.W_OK)
        ):
            # a new file would have another owner or lose its links; raises if this one is read-only
            return _over(real, data)
    new = real.with_name(f".{real.name[:50]}.{os.getpid()}-{threading.get_ident()}")
    try:
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "wb") as f:
            f.write(data)
        if exists:
            shutil.copystat(real, new)  # and what else the old one had, but not its time
            os.utime(new)
        os.replace(new, real)
    finally:
        new.unlink(missing_ok=True)


def _over(file: Path, data: bytes) -> None:
    """In the file itself. First comes what is longer than the old text, behind it, so that a full disk is met while that is still whole."""

    def put(at: int, data: bytes) -> None:
        while data:
            n = os.pwrite(fd, data, at)
            at, data = at + n, data[n:]

    old, fd = file.read_bytes(), os.open(file, os.O_WRONLY)
    try:
        try:
            put(len(old), data[len(old) :])
            put(0, data[: len(old)])
            os.ftruncate(fd, len(data))
        except BaseException:
            os.ftruncate(fd, len(old))
            put(0, old)
            raise
    finally:
        os.close(fd)


def here() -> Path:
    """The folder that Python is in. Names count from there everywhere, as for open()."""
    standing(root)
    try:
        return root if os.path.samefile(root, ".") else Path.cwd()  # by the name that you know it by
    except FileNotFoundError:
        raise FileNotFoundError(
            f"the folder that Python is in is gone. Nothing was done; os.chdir({str(root)!r}) goes back to the project"
        ) from None


def path(name: str | os.PathLike[str]) -> Path:
    """The file that a name means."""
    p = Path(os.path.expanduser(name))
    return p if p.is_absolute() else here() / p


def rel(p: Path | str) -> str:
    try:
        return os.path.relpath(p, root)
    except ValueError:
        return str(p)


def upward() -> list[Path]:
    """The folders from the top of the repository down to the project."""
    top = next((p for p in [root, *root.parents] if (p / ".git").exists()), root)
    return [p for p in [root, *root.parents] if p == top or top in p.parents][::-1]
