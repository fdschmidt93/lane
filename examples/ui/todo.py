"""The todo list beside the conversation, for examples/plugins/todo.py."""

from rich.text import Text

from lane.ui.api import app, panel


@panel("todo", "right")
def todo() -> Text | None:
    items = app.state.get("todo")
    if not items:
        return None
    out = Text(f"Todos {sum(t['done'] for t in items)}/{len(items)}\n", "bold")
    for t in items:
        out.append(f"{'✓' if t['done'] else '○'} {t['text']}\n", "dim" if t["done"] else "")
    return out
