"""Which lane this is, and whether the files of its fixed part are still those that run."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path

LANE = Path(__file__).resolve().parent.parent


def number() -> str:
    """Like 0.2.0, for those that lane talks to."""
    from importlib import metadata

    try:
        return metadata.version("lane")
    except metadata.PackageNotFoundError:
        return "0"


def version() -> str:
    """Like 0.2.0 (ec43bc3), with the commit where it is known."""
    from importlib import metadata

    number, commit = "from its source", ""
    try:
        own = metadata.distribution("lane")
        number = own.version
        commit = (
            json.loads(own.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id", "")[:7]
        )
    except metadata.PackageNotFoundError:
        pass
    if not commit and (LANE.parent.parent / ".git").exists():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            commit = subprocess.run(
                ["git", "-C", str(LANE), "describe", "--always", "--dirty=, changed", "--exclude=*"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
    return f"{number} ({commit})" if commit else number


def _stamps() -> dict[str, tuple[int, int]]:
    try:
        return {
            str(p): ((s := p.stat()).st_mtime_ns, s.st_size)
            for d in ("core", "providers")
            for p in (LANE / d).glob("*.py")
        }
    except OSError:  # one was taken away just now
        return {}


FIRST = _stamps()


def replaced() -> bool:
    """Has lane been updated since this process started? Its new files need not fit to what runs."""
    return _stamps() != FIRST
