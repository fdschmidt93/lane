"""An agent and its subagents while anything happens in any order: whatever it was, all ends well."""

import asyncio
import contextlib
import json
import os
import random
import re

import pytest
from test_review_supervisor import log
from test_supervisor import Ui, reply, start  # noqa: F401

STEPS = int(os.environ.get("LANE_WALK_STEPS", 14))
SEEDS = range(*map(int, os.environ.get("LANE_WALKS", "3,6").split(",")))


def story(sup, s):
    """What went on, for whoever has to find out why."""
    return "\n".join(
        f"{x.name}: {x.status} busy={x.busy} halt={x.halt} closing={x.closing} waiting={x.waiting_for} told={x.told} heard={x.heard} reported={x.reported} pending={[p['text'][:30] for p in x.pending]}"
        for x in sup.sessions.values()
    )


@pytest.mark.parametrize("seed", SEEDS)
async def test_whatever_happens(start, seed):  # noqa: F811
    r, n, held, done, begun = random.Random(seed), iter(range(10**6)), [], [], []
    sup = await start(
        freezeSeconds=30,
        idleAgentSeconds=r.choice((0.3, 600)),
        maxAgents=r.choice((1, 2, None)),
        compaction={"keepRecentTokens": 1},
    )
    gone = set()  # numbers of messages that were taken back, or cut when you went back

    async def model(s, body, emit):
        if "about to be shortened" in body["messages"][-1]["content"]:
            await asyncio.sleep(r.choice((0, 0.3)))
            return reply("notes")
        if s.halt:
            held.append(f"{s.name} was asked while it is held back")
        text, k = "", next(n)
        await asyncio.sleep(r.choice((0, 0, 0.05, 0.3)))
        if len(done) < STEPS and r.random() < 0.08:
            raise RuntimeError("no credit")  # an agent below it may still work and wake it
        what = r.random()
        if what < 0.2:
            return reply({"python": f"j = bg(bash, 'sleep {r.choice((0, 0.05, 0.4))}; echo job{k}.')"})
        if what < 0.35 and len(sup.sessions) < 6:
            begun.append(f"kid{k}")
            return reply({"python": f"a = agent('look', name='kid{k}')"})
        if what < 0.45:
            return reply({"bash": f"sleep {r.choice((0.05, 0.3))}; echo ran{k}.; seq 3000"})
        if what < 0.5:
            return reply({"python": f"loop.timer(0.2, lambda: wake('timer{k}.'))"})
        if what < 0.56:
            return reply(
                {
                    "python": f"from lane.api import ask\nask('why{k}?')"
                    if k % 2
                    else f"from lane.api import ask\nj = bg(ask, 'why{k}?')"
                }
            )
        text = f"answer{k}."
        emit("text", text)
        return reply(text)

    sup.fake_model = model
    main, ui, sent = sup.new(), await Ui.open(sup), {}

    def answer(most=None):
        for a in list(sup.asks)[:most]:
            ui.send("answer", id=a, answer=r.choice((None, "yes")))

    for _ in range(STEPS):
        s = r.choice([x for x in sup.sessions.values()])
        what, k = (
            r.choice(
                (
                    "user",
                    "user",
                    "user",
                    "later",
                    "stop",
                    "hold",
                    "bash",
                    "bash later",
                    "kill",
                    "restart",
                    "end",
                    "quick",
                    "take",
                    "back",
                    "tell",
                    "compact",
                    "answer",
                )
            ),
            next(n),
        )
        done.append(f"{what.replace(' ', '-')} {s.name} {k}")
        if what in ("user", "later", "quick"):
            sent[k] = s
            ui.send("user", session=s.name, text=f"word{k}.", later=what == "later")
            if what == "quick":
                ui.send("stop", session=s.name)
        elif what in ("stop", "hold"):
            ui.send("stop", session=s.name, hold=what == "hold")
        elif what.startswith("bash"):
            sent[k] = s
            ui.send("bash", session=s.name, text=f"echo mine{k}.", later=what != "bash")
        elif what == "kill" and s.alive and len(s.starts) < 3:  # after more in a minute lane gives up
            os.kill(s.proc.pid, 9)
        elif what == "compact":
            ui.send("command", session=s.name, line="/compact")
        elif what == "restart":
            ui.send("restart", session=s.name)
        elif what == "take":
            gone |= {
                *map(
                    int,
                    re.findall(
                        r"(?:word|mine)(\d+)\.", (await ui.ask("unqueue", session=s.name)).get("text") or ""
                    ),
                )
            }
        elif what == "back" and (
            its := [b["id"] for b in s.blocks.values() if b["kind"] == "user" and b.get("text")]
        ):
            cut = {i for i, x in sent.items() if x is s}
            with contextlib.suppress(
                RuntimeError
            ):  # you have chosen another place since, or its process ended
                await asyncio.wait_for(ui.ask("back", session=s.name, block=r.choice(its)), 20)
            gone |= cut
        elif what == "answer":
            answer(1)
        elif what == "tell" and s.parent:
            ui.send("python", session="main", text=f"me.agents[{s.name!r}].tell('told{k}.')", quiet=True)
        elif what == "end" and s.parent:
            ui.send("agent.stop", session=s.name)
        await asyncio.sleep(r.choice((0, 0, 0.02, 0.1, 0.5, 1)))
    for s in list(sup.sessions.values()):  # those that were stopped go on
        k = next(n)
        sent[k] = s
        ui.send("user", session=s.name, text=f"word{k}.")
    tale = lambda: f"seed {seed}: {done}\n{story(sup, main)}"
    for _ in range(3):  # at rest, and still so a moment later
        for _ in range(600):
            if all(s.rests for s in sup.sessions.values()):
                break
            answer()
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
    assert all(s.rests and not s.calls and not s.unread for s in sup.sessions.values()), tale()
    assert all(s.status != "failed" for s in sup.sessions.values()), tale()
    assert not held and not sup.asks, (held, tale())
    for k, s in sent.items():
        later = [
            x.split()[0]
            for x in done[next((i for i, x in enumerate(done) if x.endswith(f" {k}")), len(done)) :]
            if x.split()[-2] == s.name
        ]
        said = [
            m
            for m in map(json.loads, log(s).splitlines())
            if re.search(rf"\b(word|mine){k}\.", str(m.get("content"))) and m["role"] in ("user", "tool")
        ]
        waits = [
            p for p in s.pending if p.op == "news" and f"mine{k}." in p.text
        ]  # the agent hears of it with its next step
        assert len(said) + len(waits) == 1 or not said and (k in gone or "end" in later), (
            k,
            len(said),
            tale(),
        )  # what an agent had not read when you ended it
    for s in sup.sessions.values():
        told = re.findall(
            r"^(?:\[wake\(\)\] timer|job)\d+\.",
            "\n".join(m["content"] for m in map(json.loads, log(s).splitlines()) if m.get("role") == "user"),
            re.M,
        )
        assert len(told) == len({*told}), (told, tale())  # the end of a job and a wake(), too
    for name in begun:
        if kid := sup.sessions.get(name):
            assert kid.reported, (name, tale())
