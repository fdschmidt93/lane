"""For plugins and for libraries that need more than kit.py has: `from lane.api import on, command, hook`."""
from lane.live import attention, compact, display, prompt, state, turn
from lane.live.agents import agents, everyone, tell
from lane.live.attention import hold, wake
from lane.live.display import ask, block, notify, render, show, ui
from lane.live.hooks import Block, command, emit, hook, hooks, on
from lane.live.jobs import bash, bg, jobs
from lane.live.mcp import mcp
from lane.live.turn import add_tool, oneshot, think

loop, live = state.loop, state.live

__all__ = [*(n for n in dir() if not n.startswith("_") and n != "state"), "root", "lib"]  # noqa: F822


def __getattr__(name):  # which conversation this is shows only after the import
    if name in ("root", "lib"):
        return state.root if name == "root" else state.dir / "lib"
    raise AttributeError(f"lane.api has no {name!r}")
