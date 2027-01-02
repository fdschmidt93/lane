#!/usr/bin/env python3
"""Once, for conversations from before lane 0.3: delete the copies of your environment that lane kept in them, with all keys and tokens that were in it, and
note the folders of agents relative to the project, so that it can be moved and copied.

    python3 port_january.py [PROJECT]         # shows what it would do
    python3 port_january.py [PROJECT] --do    # does it

The new lane may run meanwhile, as it uses none of this. Run it where the project was when its agents were started: only there are their folders known."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Any

KEPT = ("env.sh", "env.json", "cwd")  # shell.json has taken their place


def older(there: Path) -> bool:
    """Does a lane run here that still uses these files? A new one writes the format down when it starts."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if "format" in json.loads((there / "s/conversations.json").read_text(encoding="utf-8")):
            return False
    with contextlib.suppress(FileNotFoundError), open(there / "s/.lock") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def folders(log: bytes, root: Path) -> list[dict[str, str]]:
    """Rows for agents.jsonl, which only gets lines appended: a later one replaces what an earlier one says of an agent."""
    now: dict[str, Any] = {}
    for line in log.splitlines():
        with contextlib.suppress(ValueError, KeyError, TypeError):
            row = json.loads(line)
            if row.get("moved"):  # it has another parent now
                now.pop(row["name"], None)
            elif "root" in row:
                now[row["name"]] = row["root"]
    return [
        {"name": name, "root": os.path.relpath(at, root)}
        for name, at in now.items()
        if os.path.isabs(at or "") and Path(at).is_relative_to(root)
    ]


def port(root: Path, do: bool) -> int:
    """How many files it changes or deletes."""
    n, there = 0, root / ".lane"
    for d in sorted(d for s in there.glob("s*") if s.is_dir() and not s.is_symlink() for d in s.iterdir()):
        if d.is_symlink() or not d.is_dir():
            continue
        for f in [f for at in (d, *d.glob("fork/*")) for name in KEPT if (f := at / name).is_file()]:
            print("delete", f.relative_to(there))
            n += 1
            f.unlink() if do else None
        if (f := d / "agents.jsonl").is_file() and not f.is_symlink():
            log = f.read_bytes()
            if rows := folders(log, root):
                print("append to", f.relative_to(there))
                n += 1
                if do:
                    text = "\n" * (not log.endswith(b"\n")) + "".join(json.dumps(x) + "\n" for x in rows)
                    with open(f, "ab", buffering=0) as to:
                        to.write(text.encode())
    return n


def main() -> None:
    do = "--do" in sys.argv[1:]
    root = Path(next((a for a in sys.argv[1:] if not a.startswith("-")), ".")).resolve()
    if not (root / ".lane/s").is_dir():
        sys.exit(f"there are no conversations in {root}")
    if older(root / ".lane"):
        sys.exit(f"an older lane still runs in {root} and uses these files: start the new one first")
    n = port(root, do)
    print(f"{n} files" if do else f"{n} files; nothing was done yet, --do does it")


if __name__ == "__main__":
    main()
