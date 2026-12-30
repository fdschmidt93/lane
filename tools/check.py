#!/usr/bin/env python3
"""Checks this copy of lane. Everything runs without internet and with an empty home, so no test can reach your settings, keys or a provider.

uv run tools/check.py                         ruff, then all tests, several at once
uv run tools/check.py tests/test_mcp.py -k form     these tests, with pytest's options; -n 0 for one process
uv run tools/check.py run SCRIPT.py ARGS …    a script of yours that uses lane's code
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def shut(*command):
    """Run a command in ROOT, shut in: only 127.0.0.1, a home that is empty and gone afterwards. Returns its exit code."""
    with tempfile.TemporaryDirectory(prefix="lt.", dir="/tmp") as tmp:  # short, as paths of sockets must be
        home = Path(tmp) / "home"
        home.mkdir()
        uv = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv", Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "uv/python"
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "TERM", "USER", "LOGNAME", "SHELL")}
        env |= {"HOME": str(home), "TMPDIR": tmp, "PYTHONPATH": str(ROOT / "src"), "UV_OFFLINE": "1",
                "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(uv[0]), "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR") or str(uv[1])}
        inner = f'ip link set lo up && exec unshare -U --map-user={os.getuid()} --map-group={os.getgid()} -- "$@"'
        return subprocess.call(["unshare", "-rn", "--", "sh", "-c", inner, "sh", *map(str, command)], cwd=ROOT, env=env)


def tests(*args):
    some = () if any(a.startswith("-n") for a in args) else ("-n", str(max(1, min(8, (os.cpu_count() or 2) * 2 // 3))))
    short = 'exec "$@" --basetemp="$TMPDIR/t"'  # without the name of the user: lines wrap at the same place for all, and the path of a socket has at most 107 characters
    return shut("sh", "-c", short, "sh", sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", *some, *args)


def main(args):
    if args[:1] in (["-h"], ["--help"]):
        return print(__doc__)
    if missing := [x for x in ("unshare", "ip") if not shutil.which(x)]:
        return f"needs {' and '.join(missing)} (packages util-linux and iproute2)"
    if args[:1] == ["run"]:
        return shut(sys.executable, *args[1:])
    if args:
        return tests(*args)
    return subprocess.call([sys.executable, "-m", "ruff", "check", "."], cwd=ROOT) or tests()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
