"""What a session may touch: the bwrap command for the sandbox "on" (writes only in the project) and for "closed"
(sees only the project, no network, nothing of the user) and "readonly" (closed, and writes nothing).

An agent can change everything in its project, also while the next session starts. So nothing from there is run outside,
and links there are not followed: what is mounted from inside the project is compared, in the box, with what was there
before any agent ran.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import unicodedata
from importlib.util import find_spec
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import procs

if TYPE_CHECKING:
    from .supervisor import Session, Supervisor

HERE = Path(__file__).resolve().parent.parent
HOME = "/tmp/home"  # in the closed box
SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
ETC = (
    "ld.so.cache",
    "ld.so.conf",
    "ld.so.conf.d",
    "alternatives",
    "localtime",
    "ssl",
    "pki",
    "crypto-policies",
)
OWN = ("s", "lib", "notes", "trees")  # what agents may write in .lane
# and in .git: enough to commit in a worktree. All else there can start programs
GIT = ("objects", "refs", "logs", "worktrees")
KEYCTL = {"x86_64": 250, "aarch64": 219, "riscv64": 219}.get(os.uname().machine)
# the kernel's keyring of the login session is no file and would come along: start with an empty one
NO_KEYS = "import ctypes, os, sys; ctypes.CDLL(None).syscall(int(sys.argv[1]), 1, None); os.execv(sys.argv[2], sys.argv[2:])"
NO_TRUST = "lane's own environment, as the project is not trusted (/trust, then /restart)"
SAFE = ("LANG", "LC_ALL", "LC_CTYPE", "TZ")
NO_UV = "lane's own environment, not the project's .venv: that needs uv, which is not in PATH"
# those that are no letter with a mark
LETTERS = str.maketrans(
    {
        "ß": "ss",
        "æ": "ae",
        "Æ": "Ae",
        "œ": "oe",
        "Œ": "Oe",
        "ø": "o",
        "Ø": "O",
        "đ": "d",
        "Đ": "D",
        "ł": "l",
        "Ł": "L",
    }
)
# what a session in the closed box is told
SETTINGS = ("compaction", "contextFiles", "sandbox", "shellCommandPrefix", "trusted")


def within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def inside(path: Path | str, folder: Path, what: str = "path") -> Path:
    """The real path, which must be in `folder`, also after following links."""
    p = Path(path).resolve()
    if not within(p, folder):
        raise PermissionError(f"the {what} {path} is outside of what the sandbox allows, which is {folder}")
    return p


def worktree(sup: Supervisor, s: Session) -> bool:
    """Does it work in a folder of git's of its own, and not in the project itself?"""
    return any((p / ".git").is_file() for p in (s.root, *s.root.parents) if not within(sup.base(s), p))


def _noted(root: Path) -> Path | None:
    """What git has noted of a worktree, if that leads back to it: not if the project was moved or copied, or if it came with an archive."""
    try:
        with open_own(root / ".git", "r") as f:
            there = Path(root, f.read(4096).removeprefix("gitdir:").strip()).resolve()
        with open_own(there / "gitdir", "r") as f:
            return there if Path(there, f.read(4096).strip()).samefile(root / ".git") else None
    except (OSError, ValueError):
        return None


def worktree_of(root: Path) -> Path | None:
    """The main folder of a git worktree."""
    there = _noted(root)
    return there.parents[2] if there and there.parent.parts[-2:] == (".git", "worktrees") else None


def same_project(root: Path, base: Path) -> tuple[Path, Path] | None:
    """(top of the worktree, top of the repository) if `root` is in a worktree of the one that `base` is in."""
    tops = [
        next((p for p in (x, *x.parents) if (p / ".git").exists()), None)
        for x in (root.resolve(), base.resolve())
    ]
    tree, main = tops
    if not tree or not main or tree == main or (worktree_of(tree) or tree) != (worktree_of(main) or main):
        return None
    return tree, main


def venv_of(base: Path) -> Path | None:
    """The folder whose .venv the project at `base` uses."""
    return next((p for p in (base, *base.parents) if (p / ".venv").exists()), None)


def own_code(root: Path, base: Path) -> str:
    """PYTHONPATH for a worktree that uses the .venv of the project: what is installed there from folders of the repository comes from here."""
    places = [root / "src", root]
    if (tops := same_project(root, base)) and (home := venv_of(base.resolve())):
        for f in sorted(home.glob(".venv/lib/python*/site-packages/*.dist-info/direct_url.json")):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                at = Path(url2pathname(urlsplit(json.loads(f.read_text("utf-8"))["url"]).path))
                here = tops[0] / at.relative_to(tops[1])
                places.append(here / "src" if (here / "src").is_dir() else here)
    return os.pathsep.join(dict.fromkeys(map(str, places)))


def plain(name: str) -> str:
    """The name of an agent, which is also that of a folder and a branch, and typed after @: letters without their marks (ü → u, ß → ss)."""
    name = unicodedata.normalize("NFKD", name.translate(LETTERS)).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "agent"


def gone(folder: Path, home: Path) -> str | None:
    """What to say if a project, a worktree or the folder of an agent is not there any more, else None. Nothing is made, run or written in its place:
    git in a folder that only looks like the worktree finds the project around it. home: the .lane of its project."""
    if home / "trees" in folder.parents:
        tree = home / "trees" / folder.relative_to(home / "trees").parts[0]
        if home.parent.is_dir() and not (tree / ".git").exists():
            return (
                f"the worktree {tree} is gone. What was committed there is on its branch: "
                f"`git worktree prune; git worktree add {tree} lane/{tree.name}` in {home.parent} brings that back"
            )
        if home.parent.is_dir() and not _noted(
            tree
        ):  # a commit in it would go to the project that this was copied from
            return f"the project was moved or copied, and the worktree {tree} does not belong to it yet: `git worktree repair {tree}` in {home.parent} changes that"
    return None if folder.is_dir() else f"the folder {folder} is not there (any more)"


def argv(command: list[str] | str) -> list[str]:
    """A command of the settings, a text or a list, as a list. ~ at its beginning is your home folder."""
    whole = isinstance(command, str) and os.path.isfile(os.path.expanduser(command))  # a path may have spaces
    program, *more = [command] if whole else shlex.split(command) if isinstance(command, str) else command
    return [os.path.expanduser(program), *more]


def open_own(path: str | Path, mode: str, folder: Path | None = None) -> IO[Any]:
    """Open a file that an agent could have replaced by a link or a pipe: neither may lead or hold us elsewhere.
    folder: a real path in which the file must be, also if a folder above it was replaced. "a": what you write begins a new line, also
    if the last one was cut off."""
    how = {
        "r": os.O_RDONLY,
        "w": os.O_WRONLY | os.O_CREAT,
        "a": os.O_RDWR | os.O_CREAT | os.O_APPEND,
        "x": os.O_WRONLY | os.O_CREAT | os.O_EXCL,
    }[mode[0]]
    fd = os.open(path, how | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666)
    try:
        if (
            not stat.S_ISREG(os.fstat(fd).st_mode)
            or folder
            and not within(Path(os.path.realpath(procs.path_of(fd))), folder)
        ):
            raise OSError(f"{path} leads to another place")
        if mode[0] == "w":
            os.ftruncate(fd, 0)  # only now that it is surely ours
        if mode == "a" and (size := os.fstat(fd).st_size) and os.pread(fd, 1, size - 1) != b"\n":
            os.write(fd, b"\n")
    except OSError:
        os.close(fd)
        raise
    return open(  # ty: ignore[no-matching-overload]
        fd, mode.replace("x", "w"), **({} if "b" in mode else {"encoding": "utf-8", "errors": "replace"})
    )


def check(sup: Supervisor) -> None:
    """Before anything runs: can the sandbox that was asked for be had here? Raises RuntimeError if not."""
    closed = sup.boxed == "closed"
    if not sup.boxed:
        return
    if sys.platform != "linux":
        raise RuntimeError("the sandbox needs Linux; nothing was started")
    if not shutil.which("bwrap"):
        raise RuntimeError("the sandbox needs bwrap (install the package bubblewrap); nothing was started")
    try:
        r = subprocess.run(
            [
                "bwrap",
                "--ro-bind",
                "/",
                "/",
                *(["--unshare-all"] if closed else []),
                "--",
                "/bin/sh",
                "-c",
                ":",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        problem = r.returncode and (r.stderr.strip() or f"exit {r.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        problem = str(e)
    if problem:
        raise RuntimeError(
            f"the sandbox does not work here, so nothing was started: {problem}. It needs unprivileged user namespaces: "
            "on Ubuntu `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0`, in Docker `--security-opt seccomp=unconfined`"
        )
    if closed:
        for p, what in (
            (Path.home(), "your home folder"),
            (sup.user, "lane's settings and keys"),
            (sup.socket.parent, "lane's socket"),
        ):
            if within(p.resolve(), sup.root):
                raise RuntimeError(
                    f"the closed sandbox would show everything in {sup.root}, also {what}; choose a smaller project folder"
                )
    for p in (sup.home, *(sup.home / n for n in OWN), *([sup.root / ".git"] if closed else [])):
        if p.is_symlink():
            raise RuntimeError(f"{p} is a link; with a sandbox it must be a folder")


def pin(sup: Supervisor) -> dict[Path, int]:
    """What stays as it is in the project, held open so that it cannot be swapped: {path: descriptor}."""
    out: dict[Path, int] = {}
    for p in {sup.root / ".git", Path(sys.prefix).resolve(), HERE}:
        if within(p, sup.root):
            try:
                out[p] = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:  # there is no .git
                continue
    return out


def submodules(root: Path) -> list[Path]:
    """Folders below `root` in which git looks for another repository, whenever somebody uses it in `root`."""
    if not (root / ".git").exists() or not shutil.which("git"):
        return []
    r = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "ls-files", "-s", "-z"], cwd=root, capture_output=True
    )
    found = [
        root / os.fsdecode(x.partition(b"\t")[2]) for x in r.stdout.split(b"\0") if x.startswith(b"160000 ")
    ]
    found = [p for p in found if p.is_dir() and p.resolve() == p]
    return [y for p in found for y in (p, *submodules(p))]


def lane_folder(sup: Supervisor, s: Session, closed: bool) -> list[str]:
    """.lane as seen by one agent: it cannot be renamed or linked elsewhere, and only its own session folder can be written."""
    home, folder = str(sup.home), str(sup.home / "s")
    if not closed:
        return ["--bind", home, home, "--ro-bind", folder, folder, "--bind", str(s.dir), str(s.dir)]
    out = ["--ro-bind", home, home]
    if sup.readonly:
        out += ["--tmpfs", f"{home}/notes"]
    else:
        out += [x for n in OWN[1:] for x in ("--bind", f"{home}/{n}", f"{home}/{n}")]
    # set aside, see config.sessions
    out += [x for p in sup.home.glob("s.*") if p.is_dir() and not p.is_symlink() for x in ("--tmpfs", str(p))]
    out += ["--tmpfs", folder, "--bind", str(s.dir), str(s.dir)]
    p = sup.sessions.get(s.parent)
    while p:  # a subagent may read what those above it have; other conversations stay unknown to it
        out += ["--ro-bind", str(p.dir), str(p.dir)]
        p = sup.sessions.get(p.parent)
    for k in ("source", "like"):  # what the user or an agent made it a copy of
        if s.conf.get(k) and (its := sup._at(s.conf[k])).is_dir():
            out += ["--ro-bind", str(its), str(its)]
    return out


def writable(sup: Supervisor, s: Session) -> list[str]:
    """The sandbox "on": everything can be read except lane's settings and keys and the sockets of the login session, only the project written."""
    cache = (
        subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, cwd="/").stdout.strip()
        if shutil.which("uv")
        else ""
    )
    # hiding single files would not last: a file that is replaced, as at /login, is a new one
    user = sup.user.resolve()
    user.mkdir(parents=True, exist_ok=True)
    hide = [
        "--tmpfs",
        str(user),
        *[
            x
            for p in ("plugins", "packages", "skills", "AGENTS.md", "CLAUDE.md")
            if (user / p).exists()
            for x in ("--ro-bind", str(user / p), str(user / p))
        ],
    ]
    # the sockets there start programs outside, such as the one of systemd --user
    empty = sorted(
        {
            "/tmp",
            str(sup.socket.parent),
            *[
                p
                for p in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}")
                if p and os.path.isdir(p)
            ],
        }
    )
    # lane itself, if it is there
    keep = [
        str(p)
        for p in (HERE, Path(sys.prefix))
        if any(within(p, Path(e)) for e in empty) and not within(p, sup.root)
    ]
    return [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        *[x for p in empty for x in ("--tmpfs", p)],
        *[x for p in keep for x in ("--ro-bind", p, p)],
        *(["--bind-try", cache, cache] if cache else []),
        "--bind",
        str(sup.root),
        str(sup.root),
        *lane_folder(sup, s, False),
        *hide,
        "--die-with-parent",
        "--chdir",
        str(s.root),
        "--",
    ]


# -- closed ----------------------------------------------------------------------------------------------------


def interpreter(exe: Path | str, root: Path) -> tuple[list[str], str, bool | None]:
    """(bwrap arguments, three for each mount, "3.13", has IPython) for the Python at `exe`, found out without running it."""
    args: list[str] = []
    version: str | None = None
    ipython: bool | None = None
    todo = [Path(os.path.abspath(exe))]
    seen: set[Path] = set()
    while todo:
        p = todo.pop(0)
        base = p.parent.parent
        if p in seen or len(seen) > 40:
            continue
        seen.add(p)
        link = Path(os.path.normpath(p.parent / os.readlink(p))) if p.is_symlink() else None
        todo += [link] if link else []
        cfg = base / "pyvenv.cfg"
        if cfg.is_file():
            conf = dict(re.findall(r"^(\w+)\s*=\s*(.*?)\s*$", cfg.read_text(errors="replace"), re.M))
            todo.append(Path(os.path.normpath(conf.get("home", "/usr/bin"))) / "python3")
        std = list(dict.fromkeys(x.parent.name for x in base.glob("lib*/python3.*/os.py")))
        version = version or (std[0][6:] if len(std) == 1 else p.name[6:] if p.name in std else None)
        # the environment itself, not the Python it is made from
        if ipython is None and (std or cfg.is_file()):
            ipython = any(base.glob("lib*/python3.*/site-packages/IPython/__init__.py"))
        real = base.resolve()
        if within(real, root) or within(base, Path("/usr")) or base == Path("/"):
            continue
        # surely a Python: no agent can make a folder outside of its project look like one
        if std or cfg.is_file():
            for part in ("bin", "lib", "lib64", "include", "pyvenv.cfg"):
                for to in dict.fromkeys((base, real)):
                    args += ["--ro-bind-try", str(real / part), str(to / part)]
        elif link:
            args += ["--symlink", str(link), str(p)]
    if not version or not re.fullmatch(r"3\.\d+", version):
        raise RuntimeError(
            f"no usable Python behind {exe}; the closed sandbox needs the path of an interpreter"
        )
    return args, version, ipython


def python(sup: Supervisor, s: Session) -> tuple[list[str], str, list[str], str | None]:
    """(command, description, bwrap arguments, folder with IPython or None)."""
    given = sup.settings.get("python")
    given = given and argv(given)
    exe, what = sys.executable, "lane's own environment; the project has none"
    venv = next(
        (v for v in (s.root / ".venv/bin/python", sup.root / ".venv/bin/python") if os.path.lexists(v)), None
    )
    if given:
        exe, what = shutil.which(given[0], path=os.environ.get("PATH")) or given[0], "your settings"
    elif venv:
        exe, what = (venv, "the project's .venv") if shutil.which("uv") else (exe, NO_UV)
    args, version, ipython = interpreter(exe, sup.root)
    if ipython:
        site: str | None = None
    elif Path(exe) == Path(sys.executable):  # it is ours, but installed elsewhere, as in Debian
        site = str(Path(find_spec("IPython").origin).parent.parent)  # ty: ignore[invalid-argument-type]
    else:
        site = str(extra(sup.user, version))
    return [str(exe), *(given or [])[1:]], what, args, site


def extra(user: Path, version: str) -> Path:
    """A folder with IPython for that Python version, made once. Only wheels are unpacked, so no foreign code runs."""
    folder = user / "python" / version
    if not folder.exists():
        uv, new = shutil.which("uv"), folder.with_name(f"{version}.{os.getpid()}.{os.urandom(3).hex()}")
        if not uv:
            raise RuntimeError("the project's Python has no IPython, and there is no uv to get it")
        new.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [
                uv,
                "pip",
                "install",
                "-q",
                "--python",
                version,
                "--no-python-downloads",
                "--only-binary",
                ":all:",
                "--target",
                str(new),
                "ipython",
            ],
            cwd="/",
            capture_output=True,
            text=True,
        )
        if r.returncode:
            shutil.rmtree(new, ignore_errors=True)
            raise RuntimeError(f"cannot get IPython for Python {version}: {r.stderr.strip()[-600:]}")
        try:
            new.rename(folder)
        except OSError:  # another lane was faster
            shutil.rmtree(new, ignore_errors=True)
    return folder


def closed(sup: Supervisor, s: Session) -> tuple[list[str], str, dict[str, str], int, str | None]:
    """(command up to and with Python, its description, environment, {descriptor to pass}, folder with IPython)."""
    cmd, what, args, site = python(sup, s)
    root, git = str(sup.root), sup.root / ".git"
    box: list[str] = [  # ty: ignore[invalid-assignment]
        shutil.which("bwrap"),
        "--unshare-all",
        "--die-with-parent",
        "--hostname",
        "lane",
        "--cap-drop",
        "ALL",
    ]
    for p in map(Path, SYSTEM):
        if p.is_symlink():
            box += ["--symlink", os.readlink(p), str(p)]
        elif p.is_dir():
            box += ["--ro-bind", str(p), str(p)]
    for n in ETC:
        box += ["--ro-bind-try", f"/etc/{n}", f"/etc/{n}"]
    r, w = os.pipe()
    os.write(w, f"agent:x:{os.getuid()}:{os.getgid()}::{HOME}:/bin/bash\n".encode())
    os.close(w)
    box += [
        "--file",
        str(r),
        "/etc/passwd",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        HOME,
        *args,
    ]
    box += ["--ro-bind", str(HERE), str(HERE), *(["--ro-bind", site, site] if site else [])]
    box += ["--ro-bind" if sup.readonly else "--bind", root, root, *lane_folder(sup, s, True)]
    # what is mounted cannot be moved away, so the .git of a submodule cannot be replaced either
    if not sup.readonly:
        box += [
            x
            for p in sorted({x for p in sup.submodules for x in (p, *p.parents) if sup.root in x.parents})
            for x in ("--bind", str(p), str(p))
        ]
        box += [
            x
            for p in sup.submodules
            for x in ("--ro-bind", *[str(p / ".git" if (p / ".git").exists() else p)] * 2)
        ]
    same: dict[str, str] = {}
    for p, fd in sup.pinned.items():
        st = os.fstat(fd)
        same[str(p)] = f"{st.st_dev}:{st.st_ino}"
        box += ["--ro-bind", str(p), str(p)]
    if git in sup.pinned and git.is_dir() and not sup.readonly:
        for d in (git / n for n in GIT):
            with contextlib.suppress(OSError):
                d.mkdir()
            box += ["--bind", str(d), str(d)] if d.is_dir() and not d.is_symlink() else []
    tests = "".join(
        f'[ "$(/usr/bin/stat -c %d:%i "${i * 2 + 1}")" = "${i * 2 + 2}" ] || exit 97\n'
        for i in range(len(same))
    )
    pairs = [x for pair in same.items() for x in pair]
    box += [
        "--chdir",
        str(s.root),
        "--",
        "/bin/sh",
        "-c",
        f'{tests}shift {len(pairs)}\nexec "$@"',
        "sh",
        *pairs,
    ]
    env = {k: os.environ[k] for k in (*SAFE, *(sup.settings.get("passEnv") or [])) if k in os.environ}
    env = {"LANG": "C.UTF-8", **env, "HOME": HOME, "USER": "agent", "LOGNAME": "agent", "SHELL": "/bin/bash"}
    env["PATH"] = f"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{Path(cmd[0]).parent}"
    if worktree(sup, s):  # the .venv is that of the project; its own code must still come from here
        env["PYTHONPATH"] = own_code(s.root, sup.base(s))
    keys = [os.path.realpath(sys.executable), "-I", "-S", "-c", NO_KEYS, str(KEYCTL)] if KEYCTL else []
    return [*keys, *box, *cmd], what, env, r, site
