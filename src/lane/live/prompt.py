"""The system prompt. Built at the start of a session and when the conversation was compacted, so the prompt cache stays valid.

What all agents share comes first, so that providers can cache it for all of them; what only this one has comes last."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

from . import hooks, host, libs, state

# One home per rule: what holds everywhere stands here, what is special to a function stands in its docstring in kit.py.
TEXT = """\
You work in `lane`, a harness with one tool, `ipython`: a stateful IPython interpreter in the project's environment. The functions below are already imported; `Agent?`, `me?` and `loop?` show more.

- Work with small functions, and build new ones from those you have, instead of long one-off scripts. Import and reuse the project's code when appropriate.
- Edited modules reload by themselves. New packages can be imported at once.
- Cells move to the background after 10 s. You get a message when a job is done, or all agents that you have started together, so never sleep or poll.
- The user sees your answers, in Markdown, and what you `show()`, not what cells print. Do not retype what you have shown.
- Only files survive a restart. Functions you will need again go to lib/ in `me.folder`, notes for later agents to `.lane/notes`.
- You can change all of lane while it runs, also these functions and the user's screen: read {readme} first.

```python
{kit}
```
"""

BOX = {  # what an agent would otherwise find out by trying
    "closed": "You are in a sandbox: this project and no network. .git is read-only here: leave your changes in the project for the user to commit, "
    "or if you are to commit, work in `git worktree add -b NAME .lane/trees/NAME`.",
    "readonly": "You are in a sandbox: this project, which you can only read, and no network. /tmp is yours to write.",
}


def build() -> str:
    """The whole system prompt."""
    here, mcp = sys.version_info, _mcp()
    kit = libs.signatures(state.live.units[state.kit].source)
    out = [TEXT.format(kit=kit, readme=libs.HERE / "README.md").strip()]
    if state.kit != "kit":
        out += [f"The project has a module `kit` of its own, so yours is imported as `{state.kit}`."]
    if mcp:
        rows = [
            f"mcp.{k}" + (f" ({s['description'][:250]})" if s.get("description") else "")
            for k, s in mcp.items()
        ]
        out += [
            f"MCP servers: {', '.join(rows)}. Print one for its tools, then mcp.{next(iter(mcp))}.tool(arg=...)."
        ]
    if plugins := _plugins():
        out += ["\n".join(["From plugins:", *plugins])]
    out += [host.about().strip("\n")]
    out += [f"# {state.rel(p)}\n\n{t}" for p, t in context_files()]
    if index := libs.index():
        out += [f"# Your libraries, to import instead of writing the same again\n{index}"]
    if notes := sorted(p.name for p in (state.home / "notes").glob("*") if p.is_file()):
        out += [f"Notes of earlier agents, in {state.rel(state.home / 'notes')}: {', '.join(notes)}"]
    python = f"Python {here[0]}.{here[1]}{f' from {state.python_source}' if state.python_source else ''}"
    me = f"You are {state.id}, an agent working in {state.root} with {python}."
    if state.parent:
        me += f" The agent {state.parent!r} has started you. Your last message, once your jobs, agents and timers have ended, is your report to me.parent: complete and short. Other agents read only what you `tell()` them."
    return hooks.run(
        "prompt", "\n\n".join(x for x in [*out, me, BOX.get(state.config.get("sandbox"), "")] if x)
    )


def _mcp() -> dict[str, dict[str, Any]]:
    try:
        from .mcp import servers

        return servers(_timeout=5)
    except Exception:
        return {}


def _plugins() -> list[str]:
    """One line for each function or class that a plugin has for you."""
    rows = [(name, m, line) for name, m in state.plugins.items() for line in libs.outline(m.__file__)]  # ty: ignore[invalid-argument-type]
    return [
        f"  {name}.{line.removeprefix('class ')}"
        for name, m, line in rows
        if re.match(r"(?:class )?(\w*)", line)[1] in m.__all__
    ]


def _read(p: Path) -> str:
    try:
        return p.read_text(errors="replace")
    except OSError as e:  # one bad file must not keep every agent here from starting
        return f"(could not be read: {e.strerror})"


def context_files() -> list[tuple[Path, str]]:
    """AGENTS.md or CLAUDE.md from the user's folder and from the project root down to here."""
    if state.config.get("contextFiles") is False:
        return []
    out, seen = [], set()
    for d in [Path(state.config.get("userDir") or "/nonexistent"), *state.upward()]:
        for name in ("AGENTS.md", "CLAUDE.md"):
            p = d / name
            if p.is_file() and p.resolve() not in seen:
                seen.add(p.resolve())
                out.append((p, _read(p).strip()))
                break
    return out
