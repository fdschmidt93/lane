"""Tasks in real repositories with hidden tests, from a folder with a tasks.json; docs/bench.md says what is in it."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any

from .case import NOT_KEPT, Case, Run, case
from .case import shell as step
from .wall import shell

MOVE = """set -e
git() { command git -c core.hooksPath=/dev/null "$@"; }
chmod -R u+rwX . && rm -f .git/index.lock
[ -d .git ] || git init -q -b main
git fetch -q --no-tags /source "$BASE"
git checkout -q -f --ignore-other-worktrees -B main FETCH_HEAD
git reset -q --hard && git clean -ffdq -e .lane
git config user.name dev && git config user.email dev@localhost
printf '\\0' && git ls-files -z -ci --exclude-standard """ + " ".join(
    f"-x {x}" for x in NOT_KEPT.split()
)  # only the history before BASE gets in, so nobody can look up the solution


def load(file: Path) -> None:
    """Makes cases of a tasks.json: one for each task, or one for all with "in_a_row"."""
    here, about = file.parent.resolve(), json.loads(file.read_text())
    tasks: list[dict[str, Any]] = [
        {"at": "/home/dev/project", "binds": {}, "path": [], "settings": {}, **about, **t}
        for t in about.pop("tasks")
    ]
    for t in tasks:
        t["binds"] = {str(here / a): b for a, b in t["binds"].items()}
        t["source"] = source(t["repo"], here, t["base"])
        t["ask"] = (
            (here / t["ask"]).read_text() if len(t["ask"]) < 200 and (here / t["ask"]).is_file() else t["ask"]
        )
        t["solution"] = here / t["solution"] if t.get("solution") else None
        t["tests"] = {str(here / t["tests"]): "/tests"} if t.get("tests") else {}
    if len({t["name"] for t in tasks}) < len(tasks):
        raise SystemExit(f"{file}: two tasks have the same name")
    if about.get("in_a_row") and (
        bad := [k for k in ("at", "binds", "path", "settings") if any(t[k] != tasks[0][k] for t in tasks)]
    ):
        raise SystemExit(
            f"{file}: tasks in a row are one session, so {', '.join(bad)} must be the same for all"
        )
    for some in [tasks] if about.get("in_a_row") else [[t] for t in tasks]:
        f = lambda c, some=some: conversation(c, some)
        f.__module__, f.__name__ = here.name, "in_a_row" if about.get("in_a_row") else some[0]["name"]
        f.__doc__ = (
            " ".join(some[0]["ask"].split())[:100]
            if len(some) == 1
            else f"{len(some)} tasks, one after the other in one session"
        )
        case(
            f,
            seconds=sum(t.get("seconds", 2400) + 60 for t in some),
            memory=max((t["memory"] for t in some if t.get("memory")), default=None),
        )


def source(repo: str, here: Path, base: str) -> str:
    """The folder of a repository; one from the network is fetched once, and then only what is missing of it."""
    if "://" not in repo:
        return str((here / repo).resolve())
    there = (
        Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "lane/bench"
        / hashlib.sha1(repo.encode()).hexdigest()[:12]
    )
    if not there.exists():
        there.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", repo, f"{there}.part"], check=True)
        os.rename(f"{there}.part", there)
    if subprocess.run(
        ["git", "cat-file", "-e", f"{base}^{{commit}}"], cwd=there, capture_output=True
    ).returncode:
        subprocess.run(
            ["git", "fetch", "-q", "origin", base], cwd=there
        )  # if it cannot, the run says that there is no such commit
    return str(there)


def move(t: dict[str, Any], folder: Path) -> None:
    """The project in `folder` at the commit where the task begins; what was done there before is gone."""
    r = shell(MOVE, folder, t["at"], binds={t["source"]: "/source"}, BASE=t["base"])
    if r.returncode:
        raise RuntimeError(f"{t['name']}: the project cannot be made: {r.stdout[-400:]}")
    (Path(folder).parent / "kept").write_text(r.stdout)


def conversation(c: Case, tasks: list[dict[str, Any]]) -> None:
    first = tasks[0]
    c.at, c.binds, c.path, c.settings, c.tasks = (
        first["at"],
        first["binds"],
        first["path"],
        first["settings"],
        True,
    )
    move(first, c.folder)
    for t in tasks:
        if t is not first:
            c.do(lambda t=t: move(t, c.folder))
        c.state(f"{t['name']}, before")
        c.ask(t["ask"], seconds=t.get("seconds", 2400))
        c.outcome(t["name"], lambda run, t=t: hidden(run, t), now=True)
    if all(t["solution"] for t in tasks):
        c.good(*[x for t in tasks for x in (apply(t["solution"].read_bytes()), "Done.")])


def apply(patch: bytes) -> dict[str, str]:
    packed = base64.b64encode(zlib.compress(patch)).decode()
    return step(
        f"echo {packed} | python3 -c 'import sys, base64, zlib; sys.stdout.buffer.write(zlib.decompress(base64.b64decode(sys.stdin.read())))' | git apply --whitespace=nowarn"
    )


def hidden(run: Run, t: dict[str, Any]) -> str:
    """Run the hidden tests on a fresh copy of the project with what the agent changed, committed or not."""
    with tempfile.TemporaryDirectory(dir=run.folder.parent, prefix="judge-") as d:
        work, patch = Path(d) / "work", Path(d) / "change.patch"
        work.mkdir()
        patch.write_bytes(run.states.patch(f"{t['name']}, before", t["name"]))
        move(t, work)
        put = "[ ! -s /judge/change.patch ] || git apply --whitespace=nowarn /judge/change.patch || exit 99\n"
        r = shell(
            put + t["test"],
            work,
            t["at"],
            t.get("test_seconds", 900),
            binds={**t["binds"], **t["tests"], str(patch): "/judge/change.patch"},
            path=t["path"],
        )
    # pytest says it at the end of each of its runs: 3 failed, 57 passed in 0.12s
    n = [
        (int(n), what)
        for x in re.findall(r"^=* ?(\d+ \w+(?:, \d+ \w+)*) in [\d.]+s", r.stdout, re.M)
        for n, what in re.findall(r"(\d+) (passed|failed|error)", x)
    ]
    if n:
        run.tests[t["name"]] = [sum(k for k, what in n if what == "passed"), sum(k for k, _ in n)]  # ty: ignore[invalid-assignment]
    return "" if r.returncode == 0 else f"the hidden tests end with {r.returncode}: …{r.stdout[-350:]}"
