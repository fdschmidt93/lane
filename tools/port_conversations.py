#!/usr/bin/env python3
"""Once: give the conversations of a project the folders that lane has used since January 2027, `2027-01-02-fix-login`, and write conversations.json.

    python3 port_conversations.py [PROJECT]         # shows what it would do
    python3 port_conversations.py [PROJECT] --do    # does it; what was there is kept in .lane/s.before

End lane there first (`lane stop`), and what its agents have left running."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

HALF = ".porting"  # is there while the folders are renamed
NEW = re.compile(r"\d{4}-\d\d-\d\d-[\w-]+")
ASIDE = re.compile(r"([\w-]+)\.\d{8}-\d{6}\+*")  # main.20261231-180501


def rows(path: Path) -> Iterator[dict[str, Any]]:
    with contextlib.suppress(OSError), open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            with contextlib.suppress(ValueError, RecursionError):
                if isinstance(x := json.loads(line), dict):
                    yield x


def whole(path: Path) -> Any:
    with contextlib.suppress(OSError, ValueError, RecursionError):
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))


def replace(path: Path, data: bytes) -> None:
    new = path.with_name(f".{path.name}.port")
    new.write_bytes(data)
    shutil.copymode(path, new) if path.exists() else None
    os.replace(new, path)


def about(d: Path) -> dict[str, Any]:
    """When the conversation in this folder began, when the user did something in it last, and what they said first."""
    blocks = [*rows(d / "blocks.jsonl")]
    old = [int(m[1]) / 1000 for b in blocks if (m := re.search(r"-(\d{13})[.-]", str(b.get("id"))))]
    times = [b["time"] for b in blocks if isinstance(b.get("time"), (int, float))]
    mine = [b for b in blocks if b.get("kind") == "user" and not b.get("sender") or b.get("by") == "user"]
    last = [b["time"] for b in mine if isinstance(b.get("time"), (int, float))]
    logs = [p.stat().st_mtime for p in (d / "messages.jsonl", d) if p.exists()]
    return {
        "began": min([*old, *times] or logs),
        "used": float(max(last or [*old, *times] or logs)),
        "first": next((str(b["text"])[:200] for b in mine if b.get("text")), ""),
    }


def first_name(folder: str) -> str:
    """What the conversation in it was called when it began."""
    m = ASIDE.fullmatch(folder)
    return m[1] if m else re.sub(r"[^\w-]+", "-", folder)


def plan(s: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """({old folder: new folder}, what conversations.json will say)."""
    opened = whole(s / "open.json")
    opened = opened if isinstance(opened, dict) else {}
    there = {
        d.name: about(d)
        for d in s.iterdir()
        if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")
    }
    names, to, taken = {}, {}, {n for n in there if NEW.fullmatch(n)}
    for old in there:
        with contextlib.suppress(OSError):
            names[old] = (s / f"{old}.name").read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[\w-]+", names.get(old, "")):
            names[old] = first_name(old)
    for old in sorted(there, key=lambda n: there[n]["began"]):
        day = time.strftime("%Y-%m-%d", time.localtime(there[old]["began"]))
        base = f"{day}-{first_name(old)}"
        new, n = base, 2
        while new in taken:
            new, n = f"{base}-{n}", n + 1
        to[old] = old if NEW.fullmatch(old) else new
        taken.add(new)
    above = {}
    for d in there:
        for x in rows(s / d / "agents.jsonl"):
            if (kid := x.get("name")) in there:
                above.pop(kid, None) if x.get("moved") and above.get(kid) == d else None
                if not x.get("moved"):
                    above[kid] = d
    open_ = [n for n in opened.get("open") or () if n in there]
    new = whole(s / "conversations.json")  # lane has been started here since
    new = new if isinstance(new, dict) else {}
    known = {f: c for f, c in (new.get("conversations") or {}).items() if f in there and NEW.fullmatch(f)}
    talks = {
        to[d]: {
            "name": names[d],
            "agent_of": to.get(above.get(d)),
            "first": there[d]["first"],
            "used": there[d]["used"],
            "listed": d in open_,
            "deleted": first_name(d).startswith("chat-") and bool(ASIDE.fullmatch(d)),  # in an editor
        }
        for d in sorted(there, key=to.__getitem__)
    }
    return to, {"last": to.get(opened.get("last")) or new.get("last"), "conversations": talks | known}


def rewrite(d: Path, to: dict[str, str]) -> None:
    """What the files of a conversation say of folders. One that was set aside means itself with the name that it had."""
    to = {**to, first_name(d.name): to[d.name]}

    def moved(m: re.Match[bytes]) -> bytes:
        name = m[2].decode()
        short = name.rstrip(".-")  # the end of a sentence
        return (
            m[1]
            + (to[name] if name in to else to[short] + name[len(short) :] if short in to else name).encode()
        )

    for f in d.rglob("*"):
        if (
            f.suffix in (".json", ".jsonl", ".sh")
            and f.is_file()
            and not f.is_symlink()
            and f.parent.name != "out"
        ):
            data = f.read_bytes()
            new = re.sub(rb"(\.lane/s/)([A-Za-z0-9_.-]+)", moved, data)
            if f.name == "agents.jsonl" and f.parent == d:
                out = []
                for line in new.splitlines():
                    with contextlib.suppress(ValueError, AttributeError):
                        x = json.loads(line)
                        x |= {k: to[x[k]] for k in ("name", "like", "was") if x.get(k) in to}
                        line = json.dumps(x, ensure_ascii=False).encode()
                    out.append(line + b"\n")
                new = b"".join(out)
            if new != data:
                replace(f, new)
    state = whole(d / "state.json")
    state = (
        state
        if isinstance(state, dict)
        else dict.fromkeys(("model", "thinking", "used", "began", "ended", "failed"))
    )
    if not state.get("ids"):  # what the ids of its blocks begin with
        state = {"seen": time.time(), **state, "ids": d.name}
        replace(d / "state.json", json.dumps(state).encode())


def port(root: Path, do: bool) -> None:
    s = root / ".lane" / "s"
    if s.is_symlink() or not s.is_dir():
        sys.exit(f"there are no conversations in {root}")
    with open(s / ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"lane runs in {root}; end it first: lane stop")
        kept = s.with_name("s.before")
        if (s / HALF).exists():
            sys.exit(
                f"an earlier try did not get to its end. {kept} has all as it was: put it in the place of {s}, then start again"
            )
        for d in s.iterdir():  # one that a program has open, as `lane run` does
            if d.is_dir() and not d.is_symlink():
                with contextlib.suppress(OSError):
                    fd = os.open(d, os.O_RDONLY)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        sys.exit(f"a program goes on with the conversation {d.name}; end it first")
                    finally:
                        os.close(fd)
        to, talks = plan(s)
        if all(old == new for old, new in to.items()):
            sys.exit("these conversations have their new folders already")
        for old, new in sorted(to.items(), key=lambda x: x[1]):
            c = talks["conversations"][new]
            print(f"{old:<32} {new:<34} {'listed' if c['listed'] else '':<7}{c['first'][:60]!r}")
        if not do:
            return print(f"\n{len(to)} conversations. Nothing is changed yet; with --do it is")
        if kept.exists():
            sys.exit(f"{kept} is there already, from an earlier try; look at it and move it away first")
        size = sum(f.lstat().st_size for f in s.rglob("*") if not f.is_dir())
        if shutil.disk_usage(s).free < 2 * size:
            sys.exit(f"there is not enough room for a copy of {size / 1e6:.0f} MB")
        half = s.with_name("s.before.half")
        shutil.rmtree(half, ignore_errors=True)
        shutil.copytree(s, half, symlinks=True)
        half.rename(kept)
        (s / HALF).touch()
        for old in to:
            if old != to[old]:
                rewrite(s / old, to)
        for old, new in to.items():
            (s / old).rename(s / new)
        rows_ = ",\n".join(
            f"  {json.dumps(f)}: {json.dumps(c, ensure_ascii=False)}"
            for f, c in talks["conversations"].items()
        )
        last = json.dumps(talks["last"])
        replace(s / "conversations.json", f'{{"last": {last}, "conversations": {{\n{rows_}\n}}}}\n'.encode())
        for f in (s / "open.json", *s.glob("*.name")):
            f.unlink(missing_ok=True)
        (s / HALF).unlink()
    print(
        f"\n{len(to)} conversations have their new folders. What was there is in {kept}; delete it when all is well"
    )


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--do"]
    port(Path(args[0] if args else ".").resolve(), "--do" in sys.argv)
