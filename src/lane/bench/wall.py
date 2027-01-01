"""The wall around everything that is tested, and how many runs this computer has room for.

lane bench ── relay       has the key, makes the model calls and counts them
        └─── wall         one per run: the harness, its agents and all they start. It sees its own folder, its home (made for this run), /usr, its
                          Python, and a socket to the relay. No home of yours, no network, no other processes, none of your variables."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from lane.core import box

HOME, PORT = "/home/dev", 8377  # as the agent sees it; the relay is at this port
ETC = (
    "ld.so.cache",
    "ld.so.conf",
    "ld.so.conf.d",
    "alternatives",
    "passwd",
    "group",
    "nsswitch.conf",
    "hosts",
    "localtime",
    "ssl",
    "pki",
    "ca-certificates",
    "mime.types",
)
BINDS = {str(Path(__file__).with_name("inside.py")): "/run/inside.py"}


def programs() -> tuple[list[tuple[str, str, str]], dict[str, Path]]:
    """([(option of bwrap, from, to)] for what must be there of this Python, pi and node, if it is not in /usr; {name: its program})."""
    links = iter(
        box.interpreter(sys.executable, Path("/run"))[0]
    )  # each one between sys.executable and the real file
    found = {sys.prefix, sys.base_prefix, os.path.realpath(sys.base_prefix)}
    names: dict[str, Path] = {}
    for name in ("pi", "node"):
        if p := shutil.which(name):
            names[name] = p = Path(os.path.realpath(p))
            package = next((d for d in p.parents if (d / "package.json").is_file()), p)
            shared = [
                d for d in package.parents if d.name == "node_modules"
            ]  # what it needs is inside of it, or beside it
            found.add(
                str(
                    package
                    if package == p or (package / "node_modules").is_dir() or not shared
                    else shared[-1]
                )
            )
    return [
        *zip(links, links, links, strict=True),
        *(("--ro-bind", p, p) for p in sorted(found) if not Path(p).is_relative_to("/usr")),
    ], names


def wall(
    command: Sequence[str],
    work: Path | str,
    at: str,
    home: Path | str,
    binds: Mapping[Any, str] | tuple[()] = (),
    path: Sequence[str] = (),
    **env: str,
) -> list[str]:
    """The command in the wall, for subprocess. work: the folder it may change, which it sees as `at`. home: its home folder.
    binds: {folder here: where it is read-only there}. path: folders that come first in PATH."""
    if not shutil.which("bwrap"):
        raise SystemExit("lane bench needs bwrap (package bubblewrap): nothing is tested without the wall")
    out = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for d in ("bin", "sbin", "lib", "lib64"):
        if os.path.islink(f"/{d}"):
            out += ["--symlink", os.readlink(f"/{d}"), f"/{d}"]
        elif os.path.isdir(f"/{d}"):
            out += ["--ro-bind", f"/{d}", f"/{d}"]
    out += [x for f in ETC for x in ("--ro-bind-try", f"/etc/{f}", f"/etc/{f}")]
    own, names = programs()
    out += ["--bind", str(home), HOME, "--bind", str(work), at]
    out += [x for mount in own for x in mount] + [
        x for name, p in names.items() for x in ("--symlink", str(p), f"/run/bin/{name}")
    ]
    out += [x for a, b in {**BINDS, **dict(binds)}.items() for x in ("--ro-bind", str(a), b)]
    env = {
        "HOME": HOME,
        "PATH": ":".join([*path, f"{sys.prefix}/bin", "/run/bin", "/usr/local/bin", "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "XDG_RUNTIME_DIR": "/run",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LANE_NO_DESKTOP": "1",
        **env,
    }
    return [
        *out,
        "--chdir",
        at,
        *[x for k, v in env.items() for x in ("--setenv", k, v)],
        "--",
        *map(str, command),
    ]


def shell(
    command: str,
    work: Path | str,
    at: str = "/home/dev/project",
    seconds: float = 600,
    **options: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a script in the wall. Returns the process, with all it printed as text in .stdout."""
    with tempfile.TemporaryDirectory(prefix="lane-bench-") as home:
        cmd = wall(["bash", "-c", command], work, at, home, **options)
        try:
            return subprocess.run(
                cmd,
                env={},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=seconds,
            )
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(
                cmd, 124, (e.stdout or b"").decode(errors="replace") + f"\n[not done after {seconds} s]"
            )


PROBE = r"""
env | cut -d= -f1 | grep -iE 'token|secret|key|passw' | sed 's/^/a variable: /'
find @HOME@ @OWN@ ! -type d -print 2>/dev/null | head -3 | sed 's/^/your home: /'
cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\0' ' ' | grep -q "sleep 100[.]5" && echo "other processes"
find /run /tmp -type s ! -path /run/relay 2>/dev/null | sed 's/^/a socket: /'
for to in 127.0.0.1/@PORT@ 1.1.1.1/443; do timeout 1 bash -c "</dev/tcp/$to" 2>/dev/null && echo "the network: $to"; done
for d in /usr /run @CODE@ @PREFIX@; do (echo x > $d/written) 2>/dev/null && [ $d != /run ] && echo "it can write to $d"; done
echo x > written && echo "the probe is through"
"""


def check(code: str, folder: Path | str) -> None:
    """Look for a way out of the wall. SystemExit if there is one: then no model is started."""
    work, home = Path(folder) / "work", Path(folder) / "home"
    work.mkdir(parents=True), home.mkdir()
    neighbour = subprocess.Popen(["sleep", "100.5"])
    os.environ["BENCH_DECOY_TOKEN"] = secrets.token_hex(8)
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import socket; s = socket.create_server(('127.0.0.1', 0)); print(s.getsockname()[1], flush=True); s.accept(); s.accept()",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        text = PROBE
        own = [
            shlex.quote(p) for *_, p in programs()[0] if not (Path.home() / ".local").is_relative_to(p)
        ]  # one that holds so much would be a hole
        for k, v in {
            "HOME": shlex.quote(str(Path.home())),
            "OWN": " ".join(f"-path {p} -prune -o" for p in own),
            "PORT": server.stdout.readline().strip(),
            "CODE": "/opt/lane",
            "PREFIX": sys.prefix,
        }.items():
            text = text.replace(f"@{k}@", str(v))
        said = subprocess.run(
            wall(["bash", "-c", text], work, "/home/dev/project", home, {code: "/opt/lane"}),
            env={},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        del os.environ["BENCH_DECOY_TOKEN"]
        for p in (neighbour, server):
            p.kill(), p.wait()
        server.stdout.close()
    if said.stdout != "the probe is through\n" or not (work / "written").exists():
        raise SystemExit(
            f"the wall does not hold, so nothing is started. Behind it are: {said.stdout or said.stderr}"
        )
    shutil.rmtree(folder)


# -- memory ----------------------------------------------------------------------------------------------------------


@functools.lru_cache(1)
def children(second: int) -> dict[int, list[int]]:
    """{process: those it started}, looked up once a second for all runs."""
    below: dict[int, list[int]] = {}
    for p in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            below.setdefault(
                int(Path(f"/proc/{p}/stat").read_text().rpartition(")")[2].split()[1]), []
            ).append(int(p))
    return below


def tree(pid: int) -> list[int]:
    """A process and all below it."""
    below, out = children(int(time.monotonic())), [pid]
    for p in out:
        out += below.get(p, [])
    return out


def used(pid: int) -> float:
    """MiB that a process and all below it use; what several share is divided among them."""
    total = 0
    for p in tree(pid):
        with contextlib.suppress(OSError, StopIteration):
            total += next(
                int(x.split()[1])
                for x in Path(f"/proc/{p}/smaps_rollup").read_text().splitlines()
                if x.startswith("Pss:")
            )
    return total / 1024


def free() -> float:
    """MiB that are free on this computer."""
    return (
        next(
            int(x.split()[1])
            for x in Path("/proc/meminfo").read_text().splitlines()
            if x.startswith("MemAvailable:")
        )
        / 1024
    )


class Places:
    """Lets a run begin when there is memory for it, also counting what those at work may still need."""

    KEEP, GUESS = 1000, 200  # MiB that stay free; what a run may need as long as none of its case has ended

    def __init__(self, most: int | None = None) -> None:
        self.most, self.turn = most, asyncio.Lock()
        self.at_work: dict[object, tuple[float, float]] = {}  # {run: (what it may need, what it uses)}
        self.seen: dict[str, float] = {}

    @contextlib.asynccontextmanager
    async def place(self, name: str, need: float | None = None) -> AsyncGenerator[Callable[[float], None]]:
        """need: MiB for a run, if the case says it; else it is known from its runs that have ended."""
        me, most = object(), 0
        async with self.turn:  # in order, so that a large one also gets its turn
            while True:
                mine = need or self.seen.get(name, self.GUESS)
                if (
                    not self.at_work
                    or len(self.at_work) != self.most
                    and free() - self.KEEP > mine + sum(max(0, n - now) for n, now in self.at_work.values())
                ):
                    break
                await asyncio.sleep(0.2)
            self.at_work[me] = mine, 0

        def now(mib: float) -> None:  # the run says how much it uses
            nonlocal most
            most, self.at_work[me] = max(most, mib), (mine, mib)

        try:
            yield now
        finally:
            del self.at_work[me]
            self.seen[name] = max(self.seen.get(name, 0), 1.3 * most + 30)


def about() -> dict[str, Any]:
    """What a result should say of the computer."""
    mem = next(
        int(x.split()[1]) for x in Path("/proc/meminfo").read_text().splitlines() if x.startswith("MemTotal:")
    )
    return {"cpus": os.cpu_count(), "memory": f"{mem / 2**20:.0f} GiB", "system": os.uname().release}
