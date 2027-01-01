"""The processes of this computer: from /proc, and where there is none, as on macOS, from ps."""

import contextlib
import fcntl
import os
import subprocess
from collections.abc import Callable, Container, Sequence
from pathlib import Path

PROC = os.path.exists("/proc/self/stat")


def _ps(fields: Sequence[str], *which: str) -> list[list[str]]:
    r = subprocess.run(
        ["ps", *which, *(x for f in fields for x in ("-o", f"{f}="))],
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, "LC_ALL": "C"},
    )
    return [x.split(None, len(fields) - 1) for x in r.stdout.splitlines()]


def look(pid: int | str) -> tuple[str, str | None]:
    """(its state as one letter: "T" is stopped, "Z" has ended; when it began, which tells it from a later one with the same number), or ("", None)."""
    with contextlib.suppress(OSError, IndexError):
        if PROC:
            with open(f"/proc/{pid}/stat", errors="replace") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            return fields[0], fields[19]
        state, began = _ps(("state", "lstart"), "-p", str(pid))[0]
        return state[0], " ".join(began.split())
    return "", None


def born(pid: int | str) -> str | None:
    """When it began, or None if it has ended."""
    state, began = look(pid)
    return None if state == "Z" else began


def ours(pid: int, leader: int, mark: str, began: str | None) -> bool:
    """Did lane start it? By a mark in its environment; macOS does not show that of its own programs, so there by when the first of its session began."""
    if not PROC:
        # while others of a session are there, no new process gets the number of the first
        return born(leader) in (None, began)
    with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", "rb") as f:
        return mark.encode() in f.read().split(b"\0")
    return False


def everyone() -> list[int]:
    """The numbers of all."""
    return (
        [int(p) for p in os.listdir("/proc") if p.isdigit()]
        if PROC
        else [int(p) for (p,) in _ps(("pid",), "-ax")]
    )


def of_session(leaders: Container[int]) -> dict[int, int]:
    """{pid: the leader} of all in the sessions that these processes have begun."""
    out: dict[int, int] = {}
    for pid in everyone():
        with contextlib.suppress(OSError):
            if (leader := os.getsid(pid)) in leaders:
                out[pid] = leader
    return out


def beside(pid: int) -> bool:
    """Is it in our session?"""
    with contextlib.suppress(OSError):
        return os.getsid(pid) == os.getsid(0)
    return False


def children(pid: int) -> list[int]:
    """The processes that it has started itself."""
    if not PROC:
        return [int(p) for p, parent in _ps(("pid", "ppid"), "-ax") if int(parent) == pid]
    with contextlib.suppress(OSError):
        return [
            int(p)
            for t in os.listdir(f"/proc/{pid}/task")
            for p in Path(f"/proc/{pid}/task/{t}/children").read_text().split()
        ]
    return []


def below(thread: int | None, alone: bool) -> list[int]:
    """The processes that this thread of ours has started, and theirs; not those with a session of their own, such as our jobs. ps does not
    tell which thread it was: then those of all threads, if no other is at work (alone)."""
    found: list[int] = []

    def add(pid: int, more: Callable[[int], object]) -> None:
        if beside(pid):
            found.append(pid)
            with contextlib.suppress(OSError):
                more(pid)

    if PROC:

        def children(task: str) -> None:
            with contextlib.suppress(OSError):
                with open(f"{task}/children") as f:
                    pids = f.read().split()
                for pid in map(int, pids):
                    add(
                        pid,
                        lambda pid: [
                            children(f"/proc/{pid}/task/{t}") for t in os.listdir(f"/proc/{pid}/task")
                        ],
                    )

        children(f"/proc/self/task/{thread}")
    elif alone:
        pairs = [(int(p), int(parent)) for p, parent in _ps(("pid", "ppid"), "-ax")]

        def those_of(parent: int) -> None:
            for pid, p in pairs:
                if p == parent:
                    add(pid, those_of)

        those_of(os.getpid())
    return found


def path_of(fd: int) -> str:
    """Where a file that is open here lies now."""
    if PROC:
        return os.readlink(f"/proc/self/fd/{fd}")
    return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))  # ty: ignore[missing-attribute]


def open_files() -> set[str]:
    """The paths of all files that this process has open."""
    out: set[str] = set()
    for n in os.listdir("/proc/self/fd" if PROC else "/dev/fd"):
        with contextlib.suppress(OSError):  # another thread has closed it just now
            out.add(path_of(int(n)))
    return out
