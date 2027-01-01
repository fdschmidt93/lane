"""`?quick question`, `ping` and `time`. After pi's input-transform.ts (MIT)."""

import time

from lane.api import Block, hook


@hook("input")
def shortcuts(text: str) -> str | None:
    if text.startswith("?quick "):
        return f"Respond briefly in 1-2 sentences: {text[7:].strip()}"
    if text.lower() == "ping":
        raise Block("pong")
    if text.lower() == "time":
        raise Block(time.strftime("%c"))
