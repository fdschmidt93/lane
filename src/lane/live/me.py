"""`me` in kit.py: how this session stands, and what it can choose for itself."""
import contextlib
import types

from lane.core.loop import name_of, signature

from . import hooks, libs, state
from .agents import Agent, agents
from .jobs import jobs


class Me:
    """Your own state. print(me) sums it up.

    Attributes, besides those in kit.py:
        .models: list[dict]  # what me.model can be set to
        .parent: Agent | None  # who started you: me.parent.tell("...")
        .agents.tagged(tag: str) -> list[Agent]
        .jobs.running() -> list[Job]
        .history: list[dict]  # as .messages, with what was compacted away
        .context, .window, .tokens: int; .cost: float  # US dollars, without your agents
        .copy_of(module: str) -> Path  # your own copy of a module of lane, used instead of it from then on

    Examples:
        asked = [m["content"] for m in me.history if m["role"] == "user"]
        [c for c in me.cells if "def load" in c][-1].run()
    """

    __slots__ = ()
    name = property(lambda self: state.id)
    folder = property(lambda self: state.dir, doc="Your folder: kit.py, lib/, live/ and ui/ are in it.")
    jobs = property(lambda self: jobs, doc="What bg() started and calls that went on in the background: me.jobs['b7'], or for j in me.jobs.")
    agents = property(lambda self: agents, doc="The agents you started: for a in me.agents; .tagged(tag) gives some. me.agents['name'] is any agent here.")
    context = property(lambda self: _now()["context"], doc="Tokens of this conversation, as of the last step.")
    window = property(lambda self: _now()["window"])
    tokens = property(lambda self: sum(_now()["usage"][k] for k in ("input", "cached", "written", "output")), doc="All that you have used so far.")
    cost = property(lambda self: _now()["usage"]["cost"], doc="US dollars so far, without your agents.")
    models = property(lambda self: state.call("models")["models"], doc="All that can be used now, as provider/id.")

    @property
    def messages(self):
        """This conversation as you see it: dicts with role ("system", "user", "assistant", "tool"), content, and tool_calls."""
        from .turn import messages

        return messages

    @property
    def history(self):
        """All messages of this conversation, also those compacted away since, read from messages.jsonl in your folder."""
        from .compact import history

        return history(state.dir / "messages.jsonl")

    @property
    def cells(self):
        """The texts of your earlier cells in order, also from before a restart; c.run() runs one again. One that failed ends before the line that did."""
        from .cells import past

        return past(state.dir / "cells.jsonl")

    def copy_of(self, module):
        """The path of your own copy of a module in lane/live, such as "attention". It is made now if there is none yet."""
        return libs.copy_of(module)

    @property
    def parent(self):
        """The agent that started you, or None. me.parent.tell(text) reaches it before your report."""
        if not state.parent:
            return None
        try:
            return agents[state.parent]
        except KeyError:
            a = Agent(state.parent, "", known=False)
            a.status = "gone"
            return a

    @property
    def model(self):
        return _now()["model"]

    @model.setter
    def model(self, name):
        from .turn import choice

        choice["model"] = state.call("models", choose=name)["model"]

    @property
    def thinking(self):
        return _now()["thinking"]

    @thinking.setter
    def thinking(self, level):
        from .turn import think

        print(think(level))

    def __repr__(self):
        from .compact import limits

        s, lim = _now(), {"on": False}
        with contextlib.suppress(ValueError):  # settings that are wrong
            lim = limits()
        full = f" ({s['context'] / s['window']:.0%})" if s["window"] else ""
        full += f", compacted at {lim['at']:,}" if lim["on"] else ""
        rows = [f"{s['name']}: {s['context']:,} of {s['window'] or 0:,} tokens{full}, ${s['usage']['cost'] or 0:.2f} so far, model {s['model']}, thinking {s['thinking']}"]
        return "\n".join(rows + [f"{x!r}" for x in (*jobs.running(), *agents.values())] + made())


def _now():
    return next(s for s in state.call("agent.list")["agents"] if s["name"] == state.id)



def at_work():
    """The names of the jobs and agents that run now, besides the call that asks."""
    return [f"{x.name} ({what})" for what, its in (("job", [j for j in jobs if j.backgrounded]), ("agent", agents.values())) for x in list(its) if x.running]


def made():
    """What you have made yourself besides libraries, which are in the system prompt: the newest 40 of each kind."""
    mine = [(k, v) for k, v in list(state.shell.user_ns.items()) if k[:1] != "_" and k not in state.given and not isinstance(v, types.ModuleType)]
    code = {k: v for k, v in mine if isinstance(v, (type, types.FunctionType)) and v.__module__ == "__main__"}
    here = lambda things: [x for x in list(things) if x["src"][0] in (None, "__main__") and not x.get("off")]
    beside = [f"on {r['on']}: {name_of(r['do'])}" for r in here(state.loop.rules)] + [f"timer: {name_of(t['do'])}" for t in here(state.loop.timers)]
    beside += [f"hook {h['on']}: {name_of(h['do'])}" for h in here(hooks.hooks)]
    files = [state.rel(p) for d in ("live", "plugins", "ui") for p in sorted((state.dir / d).glob("*.py"))]
    values = [f"{k}: {_kind(v)}" for k, v in mine if k not in code and not _imported(v)]
    return [*(_signature(k, v) for k, v in list(code.items())[-40:]), *(f"{what}: {', '.join(x[-40:])}" for what, x in (("variables", values), ("at work", beside), ("files", files)) if x)]


def _imported(v):
    return isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType)) and v.__module__ != "__main__" or type(v).__module__ == "__future__"


def _signature(name, f):
    doc = (f.__doc__ or "").strip().split("\n")[0]
    try:
        head = f"class {name}" if isinstance(f, type) else f"{name}{signature(f)}"
        head = head if len(head) <= 200 else f"{head[:200]}…"  # a default value can be a large cache
    except Exception:  # also of a default value that cannot be shown
        head = f"{name}(…)"
    return head + (f"  # {doc}" if doc else "")


def _kind(v):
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
    return t.__name__ + (f" {v.shape}" if t.__module__.split(".")[0] in ("numpy", "pandas", "polars") and hasattr(v, "shape") else "")
