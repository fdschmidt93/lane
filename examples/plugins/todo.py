"""A todo list the agent keeps and you see. After pi's todo.ts (MIT); examples/ui/todo.py draws it.

pi needs a tool with a schema, saved details and a component for this. Here it is three functions and a panel.
"""

import json
from typing import Any

from lane.api import command, lib, ui

__all__ = ["add", "done", "clear", "items"]
FILE = lib.parent / "todo.json"
items: list[dict[str, Any]] = json.loads(FILE.read_text()) if FILE.exists() else []


def _share() -> str:
    FILE.write_text(json.dumps(items))
    ui.set("todo", items)
    return (
        "\n".join(f"{'x' if t['done'] else ' '} {i} {t['text']}" for i, t in enumerate(items, 1))
        or "nothing to do"
    )


def add(*texts: str) -> str:
    """Add todos; returns the list with numbers."""
    items.extend({"text": t, "done": False} for t in texts)
    return _share()


def done(*numbers: int) -> str:
    """Tick off todos by number."""
    for n in numbers:
        items[n - 1]["done"] = True
    return _share()


def clear() -> str:
    """Remove all todos."""
    items.clear()
    return _share()


@command("todos")
def show() -> str:
    """show the todo list"""
    return _share()
