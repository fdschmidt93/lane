"""The plan of a long work stays in front of the agent: it brings the file up to date before its conversation is shortened, and finds it again after that.

Save it as plugins/plan.py in the folder of the agent, me.folder; in .lane/plugins all conversations of the project would share the plan. Whoever shortens, the plan is there: the agent, which is asked to once; lane, when the window is full; or you, with /compact."""

from datetime import datetime

from lane.api import compact, hook, me, on, root, wake

PLAN = root / "PLAN.md"
AT = 850_000  # tokens; has to be less than where lane shortens by itself
asked = False


@on("turn.end")
@on("tool.done")  # a turn can take days
def full() -> None:
    """Ask once, until it was shortened."""
    global asked
    if compact.used() < AT:
        asked = False
    elif not asked and me.parent is None:
        asked = True
        wake(
            f"Your conversation has {compact.used():,} tokens. Bring {PLAN.name} up to date now: the goal, what is decided, done, running and next, and which files matter. "
            "Then run `from lane.api import compact; compact.compact()` and go on: you will see the plan and your last steps."
        )


@hook("compact.notes")
def plan(text: str) -> str:
    """The plan as the file has it now, below what the agent has noted."""
    if me.parent is not None:  # its own agents have other work
        return text
    try:
        now, when = PLAN.read_text(), datetime.fromtimestamp(PLAN.stat().st_mtime)
    except OSError as e:
        return f"{text}\n\n[The plan is not there: {e}. Write it again before you go on.]"
    return f"{text}\n\n[{PLAN}, written {when:%Y-%m-%d %H:%M}. It counts more than older notes. Look at what runs now before you begin something new:]\n{now}"
