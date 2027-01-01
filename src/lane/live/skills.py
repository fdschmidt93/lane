"""Skills: folders with a SKILL.md. You hear of them only when the user says so, wherever the message comes from:
/skill name words brings the text of one, /skill words the list of all, of which you read what you need. What is in the folder lib of a
skill can be imported at any time, but only the text of the skill says so."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import lane
from lane.core import packages

from . import hooks, state, versions

ONE = '<skill name="{name}" location="{path}">\nReferences are relative to {folder}.\n\n{text}{lib}\n</skill>\n\n{said}'
ALL = "<skills>\nRead the file of a skill before you use it. These paths are relative to {root}, references in a file to its folder.\n{rows}\n</skills>\n\n{said}"


def folders() -> Iterator[Path]:
    """Where skills are, the most important first."""
    for d in [*reversed(state.upward()), Path.home()]:
        yield from (d / ".agents/skills", d / ".claude/skills")
    yield from (state.home / "skills", *packages.folders(state.config.get("userDir"), "skills"))
    yield from (state.root / os.path.expanduser(p) for p in state.config.get("skills") or [])
    yield Path(lane.__file__).with_name("skills")  # lane's own


def files() -> list[Path]:
    return [p for d in folders() for p in sorted(d.glob("*/SKILL.md"))]


def find() -> dict[str, dict[str, Any]]:
    """{name: its header, text and path}"""
    out: dict[str, dict[str, Any]] = {}
    for p in files():
        text = bad = ""
        try:
            with versions.quiet():
                text = p.read_text("utf-8-sig", "replace")
        except OSError as e:  # one bad file must not hide the others
            bad = f"(could not be read: {e.strerror})"
        m = re.match(r"---\n(.*?)\n---\n?", text, re.S)
        head = (
            {k: _scalar(v) for k, v in re.findall(r"^([\w-]+):(.*(?:\n[ \t]+.*|\n(?=\n))*)", m[1], re.M)}
            if m
            else {}
        )
        name = "-".join((head.get("name") or p.parent.name).split())  # it is typed as one word
        out.setdefault(
            name, {"description": bad, **head, "path": p, "text": bad or text[m.end() if m else 0 :].strip()}
        )
    return out


def _scalar(v: str) -> str:
    """A YAML text on one line: plain, quoted, or a block after > or |."""
    text, block = re.subn(r"^\s*[>|][+-]?\d*\s*\n", "", v)
    text = " ".join(text.split())
    if block:
        return text
    if m := re.fullmatch(r"""(?:'((?:[^']|'')*)'|"((?:[^"\\]|\\.)*)")(?: #.*)?""", text):
        return m[2].replace('\\"', '"') if m[1] is None else m[1].replace("''", "'")
    return re.sub(r"(^| )#.*", "", text)


def expand(said: str) -> str:
    """A message that begins with /skill, with the text of the skill that comes next before it, or else with the list."""
    if not (m := re.match(r"/skill\s+(\S+)", said)):
        return said
    from . import display, libs

    if not (s := refresh().get(m[1])):
        display.block("notice", text=f"no skill is called {m[1]}: the agent gets the list of all")
        return ALL.format(root=state.root, rows=rows(), said=said)
    index = libs.index([s["path"].parent / "lib"])
    lib = f"\n\nIts library, to import:\n{index}" if index else ""
    return ONE.format(name=m[1], path=s["path"], folder=s["path"].parent, text=s["text"], lib=lib, said=said)


def rows() -> str:
    """One line for each skill."""
    return (
        "\n".join(f"- {n}: {s['description']} ({state.rel(s['path'])})" for n, s in find().items())
        or "There are none. One is a file .agents/skills/NAME/SKILL.md."
    )


def refresh() -> dict[str, dict[str, Any]]:
    """find(), and tell the user's /skill of them, and let their libraries be imported, last of all."""
    now = find()
    for s in now.values():
        if (lib := s["path"].parent / "lib").is_dir():
            state.live.add_root(lib, own=True)
    words = {n: {"takes": "your task", "help": s["description"]} for n, s in now.items()}
    if words != next((c["words"] for c in hooks.commands if c["do"] is _send), None):
        hooks.commands.drop(lambda c: c["do"] is _send)
        hooks.commands.add(
            {
                "name": "skill",
                "do": _send,
                "help": "work with a skill: /skill name task; if you name none, the agent reads those it needs",
                "words": words,
            }
        )
        hooks.announce()
    return now


_seen: list[tuple[Path, tuple[int, ...]]] | None = None  # the files as they were at the last follow()


def follow() -> None:
    """refresh() if a file has changed, as this comes every few seconds."""
    global _seen
    now = [(p, state.live._stamp(p)) for p in files()]
    if now != _seen:
        refresh()
        _seen = now


def _send(args: str) -> str | None:
    from . import turn

    if not args.strip():
        return rows()
    turn.user(f"/skill {args}")
