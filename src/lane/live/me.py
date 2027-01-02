"""`me` in kit.py: how this session stands, and what it can choose for itself."""

from __future__ import annotations

import contextlib
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from lane.core.loop import name_of, signature
from lane.core.wire import ChatMessage, SessionInfo

from . import hooks, libs, state
from .agents import Agent, agents, plain
from .jobs import jobs

_me: Me | None = None


class Me(Agent):
    """You, as an Agent: what it can do besides, and what is not asked of lane but known here. There is only one.

    Attributes, besides those of Agent?:
        .models: list[dict]  # what me.model can be set to
        .agents.tagged(tag: str) -> list[Agent]
        .jobs.running() -> list[Job]
        .copy_of(module: str) -> Path  # your own copy of a module of lane, used instead of it from then on

    Examples:
        asked = [m["content"] for m in me.history if m["role"] == "user"]
        [c for c in me.cells if "def load" in c][-1].run()
    """

    _status, _said, _value, mine = "working", "", None, True

    def __new__(cls) -> Me:
        global _me
        _me = _me or super().__new__(cls)
        return _me

    def __init__(self) -> None:
        pass

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(getattr(type(self), name, None), "fset", None) is None:
            raise AttributeError(f"me.{name} cannot be set")
        super().__setattr__(name, value)

    def _now(self) -> SessionInfo:
        return state.call("agent.list", own=True)["agents"][0]

    name = property(lambda self: state.id)
    root = property(lambda self: state.root)
    folder = property(lambda self: state.dir, doc="Your folder: kit.py, lib/, live/ and ui/ are in it.")
    jobs = property(
        lambda self: jobs,
        doc="What bg() started and calls that went on in the background: me.jobs['b7'], or for j in me.jobs.",
    )
    agents = property(
        lambda self: agents,
        doc="The agents you started: for a in me.agents; .tagged(tag) gives some. me.agents['name'] is any agent here.",
    )
    models = property(
        lambda self: state.call("models")["models"], doc="All that can be used now, as provider/id."
    )
    task, tags, started = (property(lambda self, k=k: self._now()[k]) for k in ("task", "tags", "began"))
    status = property(lambda self: plain(self._now()["status"], self._now()["parent"]))
    running = True

    @property
    def messages(self) -> list[ChatMessage]:
        """This conversation as you see it: dicts with role ("system", "user", "assistant", "tool"), content, and tool_calls."""
        from .turn import messages

        return messages

    def wait(self, timeout: float | None = None) -> NoReturn:
        raise RuntimeError("this is you: you cannot wait for yourself")

    def stop(self) -> NoReturn:
        raise RuntimeError(
            "this is you: you have finished when your turn ends and nothing of yours runs any more"
        )

    def ask(self, text: str) -> NoReturn:
        raise RuntimeError("this is you: you cannot ask yourself")

    def on(self, event: str, do: object, **fields: object) -> NoReturn:
        raise RuntimeError("this is you: loop.on(event, do) has your own events")

    def tell(self, text: str) -> NoReturn:
        raise RuntimeError(
            "this is you: wake(text) sends yourself a message, me.parent.tell(text) your parent"
        )

    def copy_of(self, module: str) -> Path:
        """The path of your own copy of a module in lane/live, such as "attention". It is made now if there is none yet."""
        return libs.copy_of(module)

    @property
    def parent(self) -> Agent | None:  # ty: ignore[incompatible-property-override]
        """The agent that started you, or None. me.parent.tell(text) reaches it before your report."""
        name = state.parent
        return (agents.get(name) or Agent(name, "", known=False)) if name else None

    @property
    def model(self) -> str | None:
        return self._now()["model"]

    @model.setter
    def model(self, name: str) -> None:
        from .turn import choice

        choice["model"] = state.call("models", choose=name)["model"]

    @property
    def thinking(self) -> str | None:
        return self._now()["thinking"]

    @thinking.setter
    def thinking(self, level: str | None) -> None:
        from .turn import think

        print(think(level))

    def __repr__(self) -> str:
        from .compact import limits

        s, lim = self._now(), {"on": False}
        with contextlib.suppress(ValueError):  # settings that are wrong
            lim = limits()
        full = f" ({s['context'] / s['window']:.0%})" if s["window"] else ""
        full += f", compacted at {lim['at']:,}" if lim["on"] else ""
        rows = [
            f"{s['name']}: {s['context']:,} of {s['window'] or 0:,} tokens{full}, ${s['usage']['cost'] or 0:.2f} so far, model {s['model']}, thinking {s['thinking']}"
        ]
        return "\n".join(rows + [f"{x!r}" for x in (*jobs.beside(), *agents.values())] + made())


def at_work() -> list[str]:
    """The names of the jobs and agents that run now, besides the call that asks."""
    return [
        f"{x.name} ({what})"
        for what, its in (("job", [j for j in jobs if j.backgrounded]), ("agent", agents.values()))
        for x in list(its)
        if x.running
    ]


def set_up() -> dict[str, list[str]]:
    """What your cells have set up, and no file, so that it ends with this process: what `waits`, timers and rules, and `hooks`. The newest 40 of each."""
    here = lambda things: [x for x in list(things) if x["src"][0] in (None, "__main__") and not x.get("off")]
    when = lambda t: (
        f"every {t['every']:g} s" if t["every"] else time.strftime("at %H:%M:%S", time.localtime(t["at"]))
    )
    timers = [f"timer {name_of(t['do'])} ({when(t)})" for t in here(state.loop.timers) if not t.get("fired")]
    of = lambda r: f" of {r['whose']}" if r.get("whose") else ""
    rules = [f"rule {name_of(r['do'])} (on {r['on']}{of(r)})" for r in here(state.loop.rules)]
    guards = [f"hook {name_of(h['do'])} (on {h['on']})" for h in here(hooks.hooks)]
    return {"waits": timers[-40:] + rules[-40:], "hooks": guards[-40:]}


def made() -> list[str]:
    """What you have made yourself besides libraries, which are in the system prompt: the newest 40 of each kind."""
    mine = [
        (k, v)
        for k, v in list(state.shell.user_ns.items())
        if k[:1] != "_" and k not in state.given and not isinstance(v, types.ModuleType)
    ]
    code = {k: v for k, v in mine if isinstance(v, (type, types.FunctionType)) and v.__module__ == "__main__"}
    beside = [x for its in set_up().values() for x in its]
    files = [state.rel(p) for d in ("live", "plugins", "ui") for p in sorted((state.dir / d).glob("*.py"))]
    values = [f"{k}: {_kind(v)}" for k, v in mine if k not in code and not _imported(v)]
    return [
        *(_signature(k, v) for k, v in list(code.items())[-40:]),
        *(
            f"{what}: {', '.join(x[-40:])}"
            for what, x in (("variables", values), ("at work", beside), ("files", files))
            if x
        ),
    ]


def _imported(v: Any) -> bool:
    return (
        isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType))
        and v.__module__ != "__main__"
        or type(v).__module__ == "__future__"
    )


def _signature(name: str, f: Callable[..., Any]) -> str:
    doc = (f.__doc__ or "").strip().split("\n")[0]
    try:
        head = f"class {name}" if isinstance(f, type) else f"{name}{signature(f)}"
        head = head if len(head) <= 200 else f"{head[:200]}…"  # a default value can be a large cache
    except Exception:  # also of a default value that cannot be shown
        head = f"{name}(…)"
    return head + (f"  # {doc}" if doc else "")


def _kind(v: Any) -> str:
    """A value as a type hint, by its first item, with its size: list[dict] (29)"""
    t = type(v)
    if t is int and v.bit_length() > 200:  # Python refuses to write out very long ones
        return f"int ({v.bit_length()} bits)"
    if t in (int, float, bool, type(None)):
        return f"{t.__name__} = {v}" if v is not None else "None"
    if t is str:
        return f"str ({len(v)})"
    if t in (list, tuple, set, frozenset, dict):
        try:
            first = next(iter(v.items() if t is dict else zip(v)), ())
        except RuntimeError:  # another thread changes it just now
            first = ()
        inside = ", ".join(type(x).__name__ for x in first)
        return f"{t.__name__}{f'[{inside}]' if inside else ''} ({len(v)})"
    return t.__name__ + (
        f" {v.shape}"
        if t.__module__.split(".")[0] in ("numpy", "pandas", "polars") and hasattr(v, "shape")
        else ""
    )
