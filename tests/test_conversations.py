"""What .lane/s/conversations.json says of the folders beside it."""

import fcntl
import json
import multiprocessing
import threading
import time
from pathlib import Path

import pytest

from lane.core import config
from lane.core.conversations import FILE, FORMAT, Conversations, NewerError


@pytest.fixture
def its(tmp_path: Path) -> Conversations:
    (tmp_path / "s").mkdir()
    return Conversations(tmp_path / "s")


def test_what_a_newer_lane_has_written_stays_as_it_is(its: Conversations) -> None:
    folder, file = its.make("main"), its.there / FILE
    kept = json.loads(file.read_text())
    assert kept["format"] == FORMAT
    file.write_text(newer := json.dumps({**kept, "format": FORMAT + 1, "more": "of it"}))
    for does in (its.all, lambda: its.note(folder, listed=False), lambda: its.show(folder)):
        with pytest.raises(NewerError, match="uv tool upgrade"):
            does()
    assert file.read_text() == newer


def test_a_name_is_only_a_label(its: Conversations) -> None:
    """Close main, call main-2 main: each keeps its folder, and the name means the one that is listed."""
    one, two = its.make("main"), its.make("main-2")
    day = time.strftime("%Y-%m-%d")
    assert (one, two) == (f"{day}-main", f"{day}-main-2")
    its.note(one, listed=False)
    its.note(two, name="main")
    assert its.find("main") == two and its.find(one) == one
    its.note(two, listed=False, used=1)
    assert its.find("main") == one  # used last
    assert its.make("main") == f"{day}-main-3"  # no folder is used twice
    assert its.find("nobody") is None


def test_it_is_still_there_for_the_next_lane(its: Conversations) -> None:
    a, b = its.make("main"), its.make("docs", agent_of="x")
    its.note(a, first="größer?\nja")
    its.show(b)
    then = Conversations(its.there)
    assert then.all() == its.all() and then.last() == b and then.all()[a]["first"] == "größer?\nja"
    its.note(b, listed=False)
    assert then.last() is None  # it reads what another one has written
    assert [x for x in (its.there / FILE).read_text().splitlines() if "docs" in x and '"listed": false' in x]


@pytest.mark.parametrize(
    "text", ["", "{", "[]", '{"conversations": 3}', '{"conversations": {"2027-01-02-main": 5}}']
)
def test_a_damaged_file_loses_no_conversation(its: Conversations, text: str) -> None:
    (its.there / "2027-01-02-main").mkdir()
    (its.there / FILE).write_text(text)
    assert its.all()["2027-01-02-main"]["name"] == "main" and not its.all()["2027-01-02-main"]["listed"]
    its.note("2027-01-02-main", listed=True)
    assert Conversations(its.there).all()["2027-01-02-main"]["listed"]


@pytest.mark.parametrize("link", [True, False])
def test_what_is_no_file_loses_no_conversation(its: Conversations, tmp_path: Path, link: bool) -> None:
    folder = its.make("main")
    (its.there / FILE).unlink()
    (its.there / FILE).symlink_to(tmp_path) if link else (its.there / FILE).mkdir()
    assert its.all()[folder]["name"] == "main"
    its.note(folder, first="hello")
    assert Conversations(its.there).all()[folder]["first"] == "hello"


def test_it_leads_to_no_other_place(its: Conversations, tmp_path: Path) -> None:
    """An agent without a sandbox could write what it likes there."""
    (tmp_path / "other").mkdir()
    (its.there / "link").symlink_to(tmp_path / "other")
    bad = {"name": "x", "listed": True}
    names = ["..", "../other", str(tmp_path / "other"), "link", "gone"]
    (its.there / FILE).write_text(
        json.dumps({"last": "../other", "conversations": dict.fromkeys(names, bad)})
    )
    assert its.all() == {} and its.last() is None and its.find("x") is None and its.find("..") is None
    (its.there / FILE).unlink()
    (its.there / FILE).symlink_to(tmp_path / "file")
    its.make("main")
    assert not (tmp_path / "file").exists()


def test_a_change_that_fails_changes_nothing(its: Conversations) -> None:
    a = its.make("main")
    with pytest.raises(ZeroDivisionError), its.change() as all_:
        all_[a]["name"] = "other"
        1 / 0
    assert its.all()[a]["name"] == "main"


def _many(there: Path, who: int) -> None:
    its = Conversations(there)
    for n in range(20):
        its.note(its.make("run"), first=f"{who} {n}")


def test_several_lanes_write_at_once(its: Conversations) -> None:
    with multiprocessing.get_context("spawn").Pool(4) as p:
        p.starmap(_many, [(its.there, n) for n in range(4)])
    assert {c["first"] for c in its.all().values()} == {f"{w} {n}" for w in range(4) for n in range(20)}


def test_they_are_not_moved_away_from_a_lane_that_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As one with another home does, in a container with the same project: to it they are not its own."""
    monkeypatch.setenv("LANE_HOME", str(tmp_path / "one"))
    config.sessions(tmp_path)
    there = tmp_path / ".lane/s"
    with open(there / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setenv("LANE_HOME", str(tmp_path / "two"))
        with pytest.raises(RuntimeError, match="another home"):
            config.sessions(tmp_path)
        assert not [*there.parent.glob("s.*")]
    config.sessions(tmp_path)
    assert [*there.parent.glob("s.*")]


def test_a_folder_that_another_lane_makes_just_now_is_yours(tmp_path):
    """Two windows that start at once: none of them asks whether you trust what the other one has begun."""
    roots = [tmp_path / str(n) for n in range(300)]
    for r in roots:
        r.mkdir()

    def begin():
        for r in roots:
            config.sessions(r)
            (r / ".lane/s/2027-01-02-main").mkdir()

    other = threading.Thread(target=begin)
    other.start()
    asked = []
    for r in roots:
        while not (r / ".lane/s/2027-01-02-main").exists():
            asked.append(config.foreign(r))
    other.join()
    assert asked and not any(asked)
