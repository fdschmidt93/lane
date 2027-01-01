"""What lane does without /proc, as on macOS: here ps gives the answers, too."""

import json
import os
import subprocess
import threading
import time

import pytest
from conftest import linux
from test_supervisor import start, until  # noqa: F401

from lane.core import procs


@pytest.fixture(params=[pytest.param(True, marks=linux), False], ids=["proc", "ps"])
def way(request, monkeypatch):
    monkeypatch.setattr(procs, "PROC", request.param)
    return request.param


def test_what_is_known_about_processes(way, tmp_path):
    p = subprocess.Popen(
        ["sh", "-c", "sleep 60 & sleep 60"], start_new_session=True, env={**os.environ, "MARK": "ours"}
    )
    try:
        began = procs.born(p.pid)
        assert began and procs.born(p.pid) == began and procs.look(p.pid)[0] in "SRD"
        end = time.time() + 5
        while len(found := procs.of_session({p.pid})) < 3 and time.time() < end:
            time.sleep(0.05)
        assert len(found) == 3 and {*found.values()} == {p.pid}
        assert all(procs.ours(x, p.pid, "MARK=ours", began) for x in found)
        assert not procs.ours(p.pid, p.pid, "MARK=other", "another time")
    finally:
        os.killpg(p.pid, 9)
    os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
    assert procs.born(p.pid) is None  # it has ended, though nobody has asked for its code yet
    p.wait()
    assert procs.look(p.pid) == ("", None)


def test_what_a_thread_has_started(way):
    ran, stop = [], threading.Event()

    def work():
        ran.append(threading.get_native_id())
        ran.append(subprocess.Popen(["sh", "-c", "sleep 60 & wait"]))
        ran.append(subprocess.Popen(["sleep", "60"], start_new_session=True))  # like a job
        stop.wait(20)

    t = threading.Thread(target=work)
    t.start()
    try:
        end = time.time() + 5
        while (len(ran) < 3 or len(found := procs.below(ran[0], True)) < 2) and time.time() < end:
            time.sleep(0.05)
        assert ran[1].pid in found and ran[2].pid not in found and len(found) == 2
        assert way or not procs.below(ran[0], False)  # it could be that of another
    finally:
        stop.set(), t.join()
        for pid in found:
            os.kill(pid, 9)
        ran[1].wait(), ran[2].kill(), ran[2].wait()


async def test_jobs_and_calls_end(start, monkeypatch):  # noqa: F811
    """In a whole session that knows only ps: a call is stopped with what it started, and jobs end with lane."""
    site = os.path.join(os.path.dirname(__file__), "..", "src")
    code = f"import sys; sys.path.insert(0, {site!r}); from lane.core import procs; procs.PROC = False"
    call = {
        "python": f"{code}\nimport subprocess, os\nj = bg(bash, 'sleep 301 & sleep 302'); subprocess.run('sleep 303 & sleep 304', shell=True)"
    }
    sup = await start({"main": [call, "ok"]})
    s = sup.new()
    sup.steer(s, "go")

    def asleep():
        out = subprocess.run(
            ["ps", "-ax", "-o", "stat=,args="], capture_output=True, text=True
        ).stdout.splitlines()
        return {x.split()[-1] for x in out if " sleep 30" in x and x[0] != "Z"}

    await until(lambda: asleep() == {"301", "302", "303", "304"}, 15)
    assert json.loads((s.dir / "jobs.jsonl").read_text())["born"]
    await sup.stop_turn(s)
    await until(lambda: asleep() == {"301", "302"}, 15)
    if procs.PROC:  # what macOS has for this is not here
        monkeypatch.setattr(procs, "path_of", lambda fd: os.readlink(f"/proc/self/fd/{fd}"))
    monkeypatch.setattr(procs, "PROC", False)
    await sup.close()
    await until(lambda: not asleep(), 10)
