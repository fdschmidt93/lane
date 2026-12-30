"""Skills: folders with a SKILL.md. You hear of them only when the user says so, wherever the message comes from:
/skill name words brings the text of one, /skill words the list of all, of which you read what you need. What is in the folder lib of a
skill can be imported at any time, but only the text of the skill says so."""
import os
import re
from pathlib import Path

import lane
from lane.core import packages

from . import hooks, state

ONE = '<skill name="{name}" location="{path}">\nReferences are relative to {folder}.\n\n{text}{lib}\n</skill>\n\n{said}'
ALL = "<skills>\nRead the file of a skill before you use it. References in it are relative to its folder.\n{rows}\n</skills>\n\n{said}"


def folders():
    """Where skills are, the most important first."""
    for d in [*reversed(state.upward()), Path.home()]:
        yield from (d / ".agents/skills", d / ".claude/skills")
    yield from (state.home / "skills", *packages.folders(state.config.get("userDir"), "skills"))
    yield from (Path(os.path.expanduser(p)) for p in state.config.get("skills") or [])
    yield Path(lane.__file__).with_name("skills")  # lane's own


def find():
    """{name: its header, text and path}"""
    out = {}
    for p in (p for d in folders() for p in sorted(d.glob("*/SKILL.md"))):
        try:
            text = p.read_text(errors="replace")
        except OSError as e:  # one bad file must not hide the others
            text = f"(could not be read: {e.strerror})"
        m = re.match(r"---\n(.*?)\n---\n?", text, re.S)
        head = {k: _scalar(v) for k, v in re.findall(r"^([\w-]+):(.*(?:\n[ \t]+.*|\n(?=\n))*)", m[1], re.M)} if m else {}
        name = "-".join((head.get("name") or p.parent.name).split())  # it is typed as one word
        out.setdefault(name, {"description": "", **head, "path": p, "text": text[m.end() if m else 0 :].strip()})
    return out


def _scalar(v):
    """A YAML text on one line: plain, quoted, or a block after > or |."""
    v = " ".join(re.sub(r"^\s*[>|][+-]?\d*\s*\n", "", v).split())
    return v[1:-1] if v[:1] in ("'", '"') and v[-1:] == v[:1] and len(v) > 1 else v


def expand(said):
    """A message that begins with /skill, with the text of the skill that comes next before it, or else with the list."""
    if not (m := re.match(r"/skill\s+(\S+)", said)):
        return said
    if not (s := find().get(m[1])):
        return ALL.format(rows=rows(), said=said)
    from . import libs

    index = libs.index([s["path"].parent / "lib"])
    lib = f"\n\nIts library, to import:\n{index}" if index else ""
    return ONE.format(name=m[1], path=state.rel(s["path"]), folder=state.rel(s["path"].parent), text=s["text"], lib=lib, said=said)


def rows():
    """One line for each skill."""
    return "\n".join(f"- {n}: {s['description']} ({state.rel(s['path'])})" for n, s in find().items()) or "There are none. One is a file .agents/skills/NAME/SKILL.md."


def refresh():
    """Tell the user's /skill which there are, and let their libraries be imported, last of all."""
    now = find()
    for s in now.values():
        if (lib := s["path"].parent / "lib").is_dir():
            state.live.add_root(lib, own=True)
    words = {n: {"takes": "your task", "help": s["description"]} for n, s in now.items()}
    if words != next((c["words"] for c in hooks.commands if c["do"] is _send), None):
        hooks.commands.drop(lambda c: c["do"] is _send)
        hooks.commands.add({"name": "skill", "do": _send, "help": "work with a skill: /skill name task; if you name none, the agent reads those it needs", "words": words})
        hooks.announce()


def _send(args):
    from . import turn

    if not args.strip():
        return rows()
    turn.user(f"/skill {args}")
