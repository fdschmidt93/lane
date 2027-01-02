#!/usr/bin/env python3
"""Once, for conversations from before lane 0.3: delete the copies of your environment that lane kept in them, with all keys and tokens that were in it, and
write the folders of agents relative to the project, so that it can be moved and copied.

    python3 port_january.py [PROJECT]         # shows what it would do
    python3 port_january.py [PROJECT] --do    # does it

End lane there first (`lane stop`). Run it where the project was when its agents were started: only there are their folders known."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
from pathlib import Path

KEPT = ("env.sh", "env.json", "cwd")  # shell.json has what is needed of them


def relative(line: str, root: Path) -> str:
    """A row of agents.jsonl, with its folder as lane writes it now."""
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        row = json.loads(line)
        if os.path.isabs(at := row.get("root") or "") and Path(at).is_relative_to(root):
            return json.dumps({**row, "root": os.path.relpath(at, root)}) + "\n"
    return line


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
            old = f.read_text(encoding="utf-8", errors="surrogateescape").splitlines(keepends=True)
            if (new := [relative(x, root) for x in old]) != old:
                print("rewrite", f.relative_to(there))
                n += 1
                if do:
                    (to := f.with_name(".agents.jsonl.port")).write_text(
                        "".join(new), encoding="utf-8", errors="surrogateescape"
                    )
                    os.replace(to, f)
    return n


def main() -> None:
    do = "--do" in sys.argv[1:]
    root = Path(next((a for a in sys.argv[1:] if not a.startswith("-")), ".")).resolve()
    if not (root / ".lane/s").is_dir():
        sys.exit(f"there are no conversations in {root}")
    with contextlib.suppress(FileNotFoundError), open(root / ".lane/s/.lock") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"lane runs in {root}: `lane stop` ends it")
        n = port(root, do)
        print(f"{n} files" if do else f"{n} files; nothing was done yet, --do does it")


if __name__ == "__main__":
    main()
