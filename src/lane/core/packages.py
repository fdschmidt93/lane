"""Packages: what somebody else, or you in another place, wrote for lane. Each is a folder in ~/.config/lane/packages with the same folders as
~/.config/lane itself, of which it needs only some; a git repository that `lane add` has cloned, or a link to a folder of yours.

Sessions use folders(), too, so this runs in the project's Python 3.10."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ADDED = "refs/lane/added"  # the commit that lane has put there; what comes after it is yours
PARTS = {"plugins": "*.py", "ui": "*.py", "providers": "*.py", "lib": "**/*.py", "skills": "*/SKILL.md"}


def folders(user: Path | str | None, part: str) -> list[Path]:
    """Where the user has plugins, skills, …: their own folder, then those of the packages."""
    return [
        Path(user or "/nonexistent") / part,
        *(p for p in sorted(Path(user or "/nonexistent").glob(f"packages/*/{part}")) if p.is_dir()),
    ]


def roots(user: Path | str | None) -> tuple[str, ...]:
    """Where the packages really are, as some are links: what a path of a file in one begins with."""
    return tuple(f"{os.path.realpath(p)}/" for p in Path(user or "/nonexistent").glob("packages/*"))


def missing(user: Path | str | None) -> dict[Path, str]:
    """{a package: the folder of yours that it was, and that is gone}"""
    return {
        p: os.readlink(p)
        for p in sorted(Path(user or "/nonexistent").glob("packages/*"))
        if p.is_symlink() and not p.is_dir()
    }


def files(folder: Path) -> list[str]:
    """What lane would use of it."""
    return [
        str(p.relative_to(folder))
        for part, names in PARTS.items()
        for p in sorted((folder / part).glob(names))
        if p.is_file()
    ]


def command_name(name: str, taken: set[str]) -> None:
    """An error if a plugin gives a command a name with which it could never run. taken: those that lane keeps for itself."""
    if name in taken:
        raise ValueError(f"lane itself has a command /{name}; take another name")
    if not re.fullmatch(r"[^\s/]+", name):
        raise ValueError(f"the name of a command is one word without a slash, not {name!r}")


def git(*args: str, at: Path | None = None, quiet: bool = True) -> str:
    r = subprocess.run(
        ["git", *(["-C", str(at)] if at else []), *args],
        stdout=subprocess.PIPE if quiet else None,
        stderr=subprocess.PIPE,  # what git asks you comes on the terminal itself
        text=True,
        env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
    )
    print(plain(r.stderr), end="", file=sys.stderr)
    if r.returncode:
        raise SystemExit(f"lane: git {args[0]} failed")  # it has said why
    return (r.stdout or "").strip()


def plain(text: str) -> str:
    """Without the login in an address, which may be a token."""
    return re.sub(r"(https?://)[^/\s@]*(?::[^/\s]*)?@", r"\1", text)


def address(text: str) -> tuple[str, str, str]:
    """("https://github.com/x/y", "v1" or "", "y") of github.com/x/y@v1, as well as of the addresses that git knows. An @ before the path belongs to the login."""
    host, path = re.fullmatch(r"([\w.-]+@[\w.-]+:|(?:\w[\w+.-]*://)?[^/]*)(.*)", text, re.S).groups()
    m = re.fullmatch(r"(.*[^/])@([^@:]+)", path)
    url, ref = (host + m[1], m[2]) if m else (text, "")
    if not re.match(r"\w[\w+.-]*://|[\w.-]+@[\w.-]+:", url):
        url = f"https://{url}"
    return url, ref, re.sub(r"\.git$", "", re.split(r"[/:]", url.rstrip("/"))[-1])


def add(user: Path, text: str) -> int:
    home = user / "packages"
    if text.startswith((".", "/", "~")):
        folder = Path(text).expanduser().resolve()
        if not files(folder):
            raise SystemExit(
                f"lane: {folder} has nothing for lane; it needs one of the folders {', '.join(PARTS)}"
            )
        to = home / folder.name
        if os.path.lexists(to) and to.resolve() != folder:
            raise SystemExit(
                f"lane: there is another package {folder.name}; `lane remove {folder.name}` first"
            )
        home.mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(to):
            to.symlink_to(folder)
        print(*(f"  {x}" for x in files(folder)), sep="\n")
        return done(folder.name, "added; it is used where it is")
    url, ref, name = address(text)
    if not re.fullmatch(r"\w[\w.-]*", name) or not re.search(r"[/:]", url.partition("://")[2] or url):
        raise SystemExit(
            "lane: give an address such as github.com/someone/lane-kubectl, or a folder such as ./my-plugin"
        )
    home.mkdir(parents=True, exist_ok=True)
    to = home / name
    if os.path.lexists(to):
        return update(to, url, ref)
    with tempfile.TemporaryDirectory(dir=home, prefix=".new-") as d:
        new = Path(d) / name
        git("clone", "-q", "--depth", "1", *(["--branch", ref] if ref else []), "--", url, str(new))
        if not (its := files(new)):
            raise SystemExit(
                f"lane: {plain(url)} has nothing for lane; it needs one of the folders {', '.join(PARTS)}"
            )
        print(
            f"{plain(url)} at {git('log', '-1', '--format=%h, %cs: %s', at=new)}",
            *(f"  {x}" for x in its),
            sep="\n",
        )
        git("update-ref", ADDED, "HEAD", at=new)
        new.rename(to)
    return done(name, "added")


def update(to: Path, url: str, ref: str) -> int:
    name = to.name
    had = "" if to.is_symlink() else git("remote", "get-url", "origin", at=to)
    if plain(had) != plain(url):
        raise SystemExit(f"lane: there is another package {name}; `lane remove {name}` first")
    mine(to)
    if url not in (had, plain(had)):  # a new login
        git("remote", "set-url", "origin", url, at=to)
    git("fetch", "-q", "--depth", "1", "origin", ref or "HEAD", at=to)
    if git("rev-parse", "HEAD", at=to) == git("rev-parse", "FETCH_HEAD^{commit}", at=to):
        print(f"{name} is up to date")
        return 0
    git("--no-pager", "diff", "--stat", "HEAD", "FETCH_HEAD", at=to, quiet=False)
    git("reset", "-q", "--hard", "FETCH_HEAD", at=to)
    git("update-ref", ADDED, "HEAD", at=to)
    return done(name, "updated")


def mine(to: Path) -> None:
    added = git("for-each-ref", "--format=%(objectname)", ADDED, at=to)
    if git("status", "--porcelain", at=to) or added and added != git("rev-parse", "HEAD", at=to):
        raise SystemExit(
            f"lane: {to} has changes of yours, which would be lost; move them somewhere or take them back first"
        )


def done(name: str, how: str) -> int:
    # what an agent has loaded it follows, but it looks for folders only when it starts
    late = ", but plugins and libraries of an agent that runs already only after /restart"
    print(f"{name}: {how}. This counts at once{late * (how != 'updated')}.")
    return 0


def remove(user: Path, name: str) -> int:
    to = user / "packages" / name
    if not name or "/" in name or name.startswith(".") or not os.path.lexists(to):
        raise SystemExit(f"lane: there is no package {name!r}; `lane add` lists them")
    if to.is_symlink():
        to.unlink()
    else:
        mine(to)
        shutil.rmtree(to)
    return done(name, "removed")


def show(user: Path) -> int:
    for p in sorted(p for p in (user / "packages").glob("*") if p.is_dir()):
        print(
            f"{p.name}: {p.resolve() if p.is_symlink() else plain(git('remote', 'get-url', 'origin', at=p))}",
            *(f"  {x}" for x in files(p)),
            sep="\n",
        )
    for p, there in missing(user).items():
        print(f"{p.name}: {there} is missing")
    if not any((user / "packages").glob("*")):
        print(
            "lane: no packages yet; lane add github.com/someone/lane-kubectl, or lane add ./folder",
            file=sys.stderr,
        )
    return 0
