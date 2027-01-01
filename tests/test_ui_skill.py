"""The skill `ui`: its example works as it is, and the agent sees what it has made."""

import json
from pathlib import Path

import pytest
from test_review_ui import seen, settle, ui  # noqa: F401
from test_supervisor import start, until  # noqa: F401
from test_ui import Run

import lane
from lane.core import config

SKILL = Path(lane.__file__).with_name("skills") / "ui"
LOOK = "from lane.api import ui\nprint(ui.look())"


def job(name, **status):
    return {"metadata": {"name": name}, "status": status}


def ended(how):
    return {"conditions": [{"type": how, "status": "True"}]}


@pytest.fixture
def kubectl(tmp_path, monkeypatch):
    """A kubectl that answers from a file."""
    d = tmp_path / "bin"
    d.mkdir()
    (d / "kubectl").write_text(
        f'#!/bin/sh\nif [ "$1" = get ]; then cat {d}/jobs; else echo "log of $2"; fi\n'
    )
    (d / "kubectl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}:/usr/bin:/bin")

    def jobs(*rows):
        (d / "new").write_text(json.dumps({"items": rows}))
        (d / "new").rename(d / "jobs")

    jobs(job("copy", **ended("Complete")), job("train", active=1))
    return jobs


def outputs(sup):
    return [b.get("output", "") for b in sup.sessions["main"].blocks.values() if b["kind"] == "tool"]


async def test_the_example_as_it_is(start, kubectl, tmp_path):  # noqa: F811
    assert "set_interval(5, poll)" in (text := (SKILL / "monitor.py").read_text())
    (tmp_path / "monitor.py").write_text(text.replace("(5, poll)", "(0.2, poll)"))  # nobody waits here
    copy = f"write(me.folder / 'ui/jobs.py', open({str(tmp_path / 'monitor.py')!r}).read())\n"
    all_ = "2 jobs", "◌ train", "● copy"
    look = f"import time\nfrom lane.api import ui\nwhile any(x not in str(ui.look()) for x in {all_}): time.sleep(0.05)\nprint(ui.look())"
    sup = await start({"main": [{"python": copy + look}, "made", "I see it"]})
    config.trust(sup.root)
    sup.read_settings()
    sup.new()
    async with Run(sup) as (app, pilot):
        app.submit("/skill ui a monitor for my kubectl jobs")
        await until(lambda: app.tick() or outputs(sup) and all(x in outputs(sup)[0] for x in all_), 15)
        kubectl(job("copy", **ended("Complete")), job("train", **ended("Failed")))
        await until(lambda: "✗ train" in seen(app), 15)
        told = lambda: [
            b
            for b in sup.sessions["main"].blocks.values()
            if b["kind"] != "tool" and "kubectl: failed: train" in str(b)
        ]
        await until(told, 15)
        assert len(told()) == 1  # once, and not as something the user has typed
        app.submit("/joblogs train")
        await until(lambda: "log of job/train" in seen(app), 9)
        assert not app.told


async def test_it_does_not_see_the_message_box_and_says_so_without_a_screen(start):  # noqa: F811
    sup = await start({"main": [{"python": LOOK}, "ok", {"python": LOOK}, "ok"]})
    sup.steer(sup.new(), "look")
    await until(lambda: outputs(sup) and "None" in outputs(sup)[0], 15)  # nobody is there
    async with Run(sup) as (app, pilot):
        await pilot.press(*"my_draft")
        app.submit("again")
        await until(lambda: len(outputs(sup)) == 2 and "█ look" in outputs(sup)[1], 15)
        assert "my_draft" in seen(app) and "my_draft" not in outputs(sup)[1]


async def test_you_can_show_it_your_screen(start):  # noqa: F811
    asked = []
    sup = await start({"main": ["the first answer", lambda b: asked.append(str(b)) or "I see"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        app.submit("go")
        await until(lambda: "the first answer" in seen(app) and "main idle" in seen(app))
        app.submit("/look")
        await settle(pilot, 8)
        app.submit("what is this?")
        await until(lambda: asked)
        assert "What the user sees" in asked[0] and "main idle" in asked[0]


async def test_a_plugin_that_does_not_load_here(start, tmp_path):  # noqa: F811
    (tmp_path / "project/.lane/ui").mkdir(parents=True)
    (tmp_path / "project/.lane/ui/theirs.py").write_text("x = 1")  # so the project needs your trust
    sup = await start({"main": [{"python": "write(me.folder / 'ui/a.py', 'x = 1')"}, "ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        app.submit("go")
        await until(lambda: app.tick() or any("are not loaded" in n.message for n in app._notifications), 15)


def wakes(fake):
    return [m["session"] for m in fake.of("event") if m["event"] == "ui.wake"]


async def test_the_example_beside_other_agents(ui, kubectl, tmp_path):  # noqa: F811
    """It tells its own agent of a failure, and once, however often the user looks at others and whenever kubectl answers."""
    kubectl(job("train", **ended("Failed")), job("copy", **ended("Complete")))
    ui.fake.add("kid", parent="main")
    fake, app, pilot = await ui(size=(120, 30))
    f = fake.root / ".lane/s/main/ui/jobs.py"
    f.parent.mkdir(parents=True)
    f.write_text((SKILL / "monitor.py").read_text().replace("(5, poll)", "(0.2, poll)"))
    app.tick()
    await until(lambda: wakes(fake) and "2 jobs" in seen(app))
    for name in ("kid", "main") * 2:
        await app.show_session(name)
        await settle(pilot, 2)
    await until(lambda: "2 jobs" in seen(app))
    (tmp_path / "bin/kubectl").write_text(
        f"#!/bin/sh\ntouch {tmp_path}/asked\n(sleep 0.5; touch {tmp_path}/said) >/dev/null 2>&1 &\nsleep 0.4\ncat {tmp_path}/bin/jobs\n"
    )
    await app.show_session("kid")
    app.values.clear()  # so that the failure is new
    await app.show_session("main")
    await until((tmp_path / "asked").exists)
    await app.show_session("kid")
    await until((tmp_path / "said").exists)
    await settle(pilot)
    assert {*wakes(fake)} == {"main"} and len(wakes(fake)) <= 2
