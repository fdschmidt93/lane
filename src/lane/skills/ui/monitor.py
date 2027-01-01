"""The jobs of kubectl beside the conversation, failed first. ↓ and Enter show the logs; the agent is told of a new failure."""

import asyncio
import json
from asyncio.subprocess import PIPE
from typing import Any

from rich.text import Text

from lane.ui.api import app, command, dock, panel

LOOK = {"failed": ("✗", "red"), "active": ("◌", "yellow"), "waiting": ("…", "dim"), "done": ("●", "green")}
now: dict[str, Any] = {"jobs": [], "error": ""}  # poll() fills it, the drawing functions only read it
told: set[str] = app.values.setdefault(
    f"{app.current}:jobs.told", set()
)  # there, as this file begins anew each time the user comes back to you


async def kubectl(*args: str) -> str:
    p = await asyncio.create_subprocess_exec("kubectl", *args, stdout=PIPE, stderr=PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), 20)
    except TimeoutError:
        p.kill()
        raise OSError("kubectl does not answer") from None
    if p.returncode:
        raise OSError(err.decode(errors="replace").strip()[-200:])
    return out.decode(errors="replace")


def state(job: dict[str, Any]) -> str:
    s = job.get("status", {})
    ended = {c["type"] for c in s.get("conditions", []) if c["status"] == "True"}
    return (
        "failed"
        if "Failed" in ended
        else "done"
        if "Complete" in ended
        else "active"
        if s.get("active")
        else "waiting"
    )


async def poll() -> None:
    try:
        jobs = [
            (state(j), j["metadata"]["name"])
            for j in json.loads(await kubectl("get", "jobs", "-o", "json"))["items"]
        ]
    except OSError as e:
        now["error"] = str(e)
        return
    now.update(jobs=sorted(jobs, key=lambda j: (list(LOOK).index(j[0]), j[1])), error="")
    failed = {name for s, name in jobs if s == "failed"}
    if new := failed - told:
        app.wake(
            f"kubectl: failed: {', '.join(sorted(new))}. Logs: kubectl logs job/NAME"
        )  # the agent; app.notify(text) tells the user
    told.clear(), told.update(failed)


def line(s: str, name: str) -> Text:
    return Text(f"{LOOK[s][0]} {name}", LOOK[s][1], no_wrap=True, overflow="ellipsis")


@panel("kubectl", "right")
def beside() -> Text:
    if now["error"]:
        return Text(now["error"], "red")
    return Text("\n", no_wrap=True, overflow="ellipsis").join(
        [Text(f"jobs {len(now['jobs'])}", "bold"), *(line(*j) for j in now["jobs"])]
    )


@dock("kubectl")
def below() -> tuple[Text, list[dict[str, Any]]] | None:
    rows = [{"id": n, "text": line(s, n), "do": f"/joblogs {n}"} for s, n in now["jobs"]]
    return (Text(f"{len(rows)} jobs", "dim"), rows) if rows else None


@command("joblogs", "the logs of a job")
async def logs(name: str) -> None:
    app.show(Text(await kubectl("logs", f"job/{name}", "--tail=200")), f"logs of {name}")


app.call(poll)
app.set_interval(5, poll)
