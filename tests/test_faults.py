"""Faults of lane itself: what is written down for a report, and an update while lane runs."""

import shutil

import conftest
import pytest
from test_review_ui import seen
from test_supervisor import start, until  # noqa: F401
from test_ui import Run, say

from lane.core import version


@pytest.mark.faults("main failed")
async def test_a_fault_of_lane_is_written_down(start):  # noqa: F811
    """With the traceback and the version; a mistake of the agent's own code is not one."""
    sup = await start(
        {"main": [{"python": "from lane.live import turn\nturn.engine['now'] = 1\n1 / 0"}, "ok", "ok"]}
    )
    s = sup.new()
    sup.steer(s, "go")
    await until(lambda: s.status == "failed")
    log = (sup.home / "s/lane.log").read_text()
    assert (
        f"lane {version.version()} starts" in log
        and "Traceback" in log
        and "live/turn.py" in log
        and "ZeroDivisionError" not in log
    )
    assert any(b["kind"] == "notice" and "/skill report" in b["text"] for b in s.blocks.values())


async def test_you_see_that_lane_was_updated(start, monkeypatch):  # noqa: F811
    sup = await start({"main": ["ok"]})
    sup.new()
    async with Run(sup) as (app, pilot):
        await say(app, pilot, "go")
        assert "updated" not in seen(app)
        monkeypatch.setattr(version, "FIRST", {})
        await until(lambda: "lane was updated" in seen(app))


def test_an_update_does_not_mix_with_what_runs(lane, tmp_path, monkeypatch):
    """A change of live/ alone counts at once, as when somebody works on lane; with one of core/ all of it waits for the next start."""
    here = tmp_path / "src/lane"
    shutil.copytree(conftest.SRC, here, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(conftest, "SRC", here)
    s = lane()
    turn, has = (
        here / "live/turn.py",
        "from lane.live import turn; [n for n in ('one', 'two') if hasattr(turn, n)]",
    )
    turn.write_text(turn.read_text() + "\none = 1\n")
    s.turn("hi")
    assert s.py(has) == "['one']"
    (here / "core/loop.py").write_text((here / "core/loop.py").read_text() + "\n# new\n")
    turn.write_text(turn.read_text() + "\ntwo = 2\n")
    s.turn("hi")
    assert s.py(has) == "['one']"
