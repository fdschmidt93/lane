"""Work that agents do and others check before it comes back."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal, TypedDict

from lane.api import agent, bash, me


class Fault(TypedDict):
    """{"where", "what", "shown_by"}"""

    where: str
    what: str
    shown_by: str


class Delivery(TypedDict):
    """{"agent", "rounds", "open"}: open == [] means done and checked."""

    agent: str
    rounds: int
    open: list[Fault]


class Finding(TypedDict):
    """{"severity", "where", "what", "shown_by"}"""

    severity: Literal["high", "medium", "low"]
    where: str
    what: str
    shown_by: str


def asked(n: int = -1) -> str:
    """What the user wrote, word for word, by default last: to hand it on without writing it again."""
    rows = {
        b["id"]: b
        for b in map(json.loads, open(me.folder / "blocks.jsonl"))
        if b.get("kind") == "user" and not b.get("sender")
    }
    return re.sub(
        r"^/skill\s+delegate\s*", "", [b["text"] for b in rows.values() if b.get("state") != "withdrawn"][n]
    )


def faults(goal: str) -> list[Fault]:
    """What is wrong with the changes in this folder, from an agent that knows the goal but not how it was reached."""
    return agent(
        f"""Somebody has worked towards this goal; `git status` and `git diff` show what they changed:

{goal}

Find where the result misses the goal. Look for what the words ask for, cases at the edges, and other callers of what was changed. Run it, with small
tests of your own outside this folder. Report only what you have shown by running something, [] if nothing. Change nothing here.""",
        tags=["check"],
        returns=list[Fault],
    ).wait()


def deliver(goal: str, check: str = "true", rounds: int = 3) -> Delivery:
    """An agent works on `goal` until the shell command `check` passes and faults() finds nothing. Its report: me.agents[name].report"""
    a = agent(goal, tags=["build"])
    open_: list[Fault] = []
    for n in range(1, rounds + 1):
        try:
            a.wait()
        except RuntimeError:
            return Delivery(
                agent=a.name, rounds=n, open=[Fault(where=a.name, what=a.status, shown_by=a.report)]
            )
        ran = bash(check)
        open_ = (
            faults(goal)
            if ran.ok
            else [Fault(where=check, what="fails", shown_by=(ran.stdout + ran.stderr)[-3000:])]
        )
        if not open_:
            break
        if n < rounds:
            a.tell(
                f"Not there yet. Repair the causes and look for the same fault elsewhere:\n{json.dumps(open_, indent=1)}"
            )
    return Delivery(agent=a.name, rounds=n, open=open_)


def survey(brief: str, areas: Mapping[str, str], out: str) -> list[dict]:
    """One agent looks at each area, then a second one tries to refute what it found. What stands goes to the JSON file `out`, worst first."""
    rows: list[dict] = []
    order = ["failed", "high", "medium", "low"]

    def look(area: str, scope: str) -> list[Finding]:
        found = agent(
            f"{brief}\n\nYour area: {scope}\n\nReport only what you have shown by running or reading it, [] if nothing.",
            name=area,
            tags=["look"],
            returns=list[Finding],
        ).wait()
        return (
            found
            and agent(
                f"""Somebody was asked this:

{brief}

They say that they found this:
{json.dumps(found, indent=1)}

Try to refute each one by running or reading it yourself. Return those that stand, with what you have seen in shown_by, and correct the severity.
Change nothing here.""",
                name=f"{area}-check",
                tags=["check"],
                returns=list[Finding],
            ).wait()
        )

    with ThreadPoolExecutor(len(areas)) as pool:
        for done in as_completed(looks := {pool.submit(look, a, scope): a for a, scope in areas.items()}):
            area = looks[done]
            rows += (
                [{"severity": "failed", "area": area, "what": str(e)}]
                if (e := done.exception())
                else [{**f, "area": area} for f in done.result()]
            )
            rows.sort(key=lambda r: order.index(r["severity"]))
            Path(out).write_text(json.dumps(rows, indent=1))
    return rows
