"""A desktop notification when a long turn ends. After pi's notify.ts (MIT).

Plugins run in subagents, too; those do not wait for you.
"""
import time

from lane.api import notify, on
from lane_kit import me

started = 0.0


@on("turn.start")
def begin(e):
    global started
    started = time.time()


@on("turn.end")
def done(e):
    if not me.parent and time.time() - started > MINIMUM:
        notify("Ready for input")


MINIMUM = 20
