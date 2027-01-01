"""A desktop notification when a long turn ends. After pi's notify.ts (MIT).

Plugins run in subagents, too; those do not wait for you.
"""

import time

from lane.api import me, notify, on
from lane.core.loop import Event

started = 0.0


@on("turn.start")
def begin(e: Event) -> None:
    global started
    started = time.time()


@on("turn.end")
def done(e: Event) -> None:
    if not me.parent and time.time() - started > MINIMUM:
        notify("Ready for input")


MINIMUM = 20
