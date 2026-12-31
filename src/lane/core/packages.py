"""Packages: what somebody else, or you in another place, wrote for lane. Each is a folder in ~/.config/lane/packages with the same folders as
~/.config/lane itself, of which it needs only some; a git repository that `lane add` has cloned, or a link to a folder of yours.

Sessions use folders(), too, so this runs in the project's Python 3.10."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ADDED = "refs/lane/added"  # the commit that lane has put there; what comes after it is yours
PARTS = {"plugins": "*.py", "ui": "*.py", "providers": "*.py", "lib": "**/*.py", "skills": "*/SKILL.md"}


def folders(user, part):
    """Where the user has plugins, skills, …: his own folder, then those of the packages."""
    return [Path(user or "/nonexistent") / part, *(p for p in sorted(Path(user or "/nonexistent").glob(f"packages/*/{part}")) if p.is_dir())]


def missing(user):
    """{a package: the folder of yours that it was, and that is gone}"""
    return {p: os.readlink(p) for p in sorted(Path(user or "/nonexistent").glob("packages/*")) if p.is_symlink() and not p.is_dir()}


def files(folder):
    """What lane would use of it."""
    return [str(p.relative_to(folder)) for part, names in PARTS.items() for p in sorted((folder / part).glob(names)) if p.is_file()]


def command_name(name, taken):
    """An error if a plugin gives a command a name with which it could never run. taken: those that lane keeps for itself."""
    if name in taken:
        raise ValueError(f"lane itself has a command /{name}; take another name")
    if not re.fullmatch(r"[^\s/]+", name):
        raise ValueError(f"the name of a command is one word without a slash, not {name!r}")


def git(*args, at=None, quiet=True):
    r = subprocess.run(["git", *(["-C", str(at)] if at else []), *args], stdout=subprocess.PIPE if quiet else None, text=True, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"})
    if r.returncode:
        raise SystemExit(f"lane: git {args[0]} failed")  # it has said why
    return (r.stdout or "").strip()


def address(text):
    """("https://github.com/x/y", "v1" or "", "y") of github.com/x/y@v1, as well as of the addresses that git knows."""
    m = re.fullmatch(r"(.*[:/][^@]*)@([^@:]+)", text)
    url, ref = m.groups() if m else (text, "")
    if not re.match(r"\w[\w+.-]*://|[\w.-]+@[\w.-]+:", url):
        url = f"https://{url}"
    return url, ref, re.sub(r"\.git$", "", re.split(r"[/:]", url.rstrip("/"))[-1])


def yes(question):
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def add(user, text):
    home = user / "packages"
    if text.startswith((".", "/", "~")):
        folder = Path(text).expanduser().resolve()
        if not files(folder):
            raise SystemExit(f"lane: {folder} has nothing for lane; it needs one of the folders {', '.join(PARTS)}")
        to = home / folder.name
        if os.path.lexists(to) and to.resolve() != folder:
            raise SystemExit(f"lane: there is another package {folder.name}; `lane remove {folder.name}` first")
        home.mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(to):
            to.symlink_to(folder)
        return done(folder.name, "added; it is used where it is")
    url, ref, name = address(text)
    if not re.fullmatch(r"\w[\w.-]*", name) or not re.search(r"[/:]", url.partition("://")[2] or url):
        raise SystemExit("lane: give an address such as github.com/someone/lane-kubectl, or a folder such as ./my-plugin")
    home.mkdir(parents=True, exist_ok=True)
    to = home / name
    if os.path.lexists(to):
        return update(to, url, ref)
    with tempfile.TemporaryDirectory(dir=home, prefix=".new-") as d:
        new = Path(d) / name
        git("clone", "-q", "--depth", "1", *(["--branch", ref] if ref else []), "--", url, str(new))
        if not (its := files(new)):
            raise SystemExit(f"lane: {url} has nothing for lane; it needs one of the folders {', '.join(PARTS)}")
        print(f"{url} at {git('log', '-1', '--format=%h, %cs: %s', at=new)}", *(f"  {x}" for x in its), sep="\n")
        if not yes("This is code that runs as you, with all that you may do. Add it?"):
            raise SystemExit("lane: nothing was added")
        git("update-ref", ADDED, "HEAD", at=new)
        new.rename(to)
    return done(name, "added")


def update(to, url, ref):
    name = to.name
    if to.is_symlink() or git("remote", "get-url", "origin", at=to) != url:
        raise SystemExit(f"lane: there is another package {name}; `lane remove {name}` first")
    mine(to)
    git("fetch", "-q", "--depth", "1", "origin", ref or "HEAD", at=to)
    if git("rev-parse", "HEAD", at=to) == git("rev-parse", "FETCH_HEAD^{commit}", at=to):
        print(f"{name} is up to date")
        return 0
    git("--no-pager", "diff", "HEAD", "FETCH_HEAD", at=to, quiet=False)
    if not yes(f"These changes run as you. Update {name}?"):
        raise SystemExit("lane: nothing was changed")
    git("reset", "-q", "--hard", "FETCH_HEAD", at=to)
    git("update-ref", ADDED, "HEAD", at=to)
    return done(name, "updated")


def mine(to):
    added = git("for-each-ref", "--format=%(objectname)", ADDED, at=to)
    if git("status", "--porcelain", at=to) or added and added != git("rev-parse", "HEAD", at=to):
        raise SystemExit(f"lane: {to} has changes of yours, which would be lost; move them somewhere or take them back first")


def done(name, how):
    print(f"{name}: {how}. A lane that runs already has it after /restart, its interface after /reload.")
    return 0


def remove(user, name):
    to = user / "packages" / name
    if not name or "/" in name or name.startswith(".") or not os.path.lexists(to):
        raise SystemExit(f"lane: there is no package {name!r}; `lane add` lists them")
    if to.is_symlink():
        to.unlink()
    else:
        mine(to)
        shutil.rmtree(to)
    return done(name, "removed")


def show(user):
    for p in sorted(p for p in (user / "packages").glob("*") if p.is_dir()):
        print(f"{p.name}: {p.resolve() if p.is_symlink() else git('remote', 'get-url', 'origin', at=p)}", *(f"  {x}" for x in files(p)), sep="\n")
    for p, there in missing(user).items():
        print(f"{p.name}: {there} is missing")
    if not any((user / "packages").glob("*")):
        print("lane: no packages yet; lane add github.com/someone/lane-kubectl, or lane add ./folder", file=sys.stderr)
    return 0
