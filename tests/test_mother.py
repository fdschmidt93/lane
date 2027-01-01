"""Agents that share memory: forked from one process that has loaded everything, see core/mother.py."""

import asyncio
import os
import resource
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_supervisor import start, texts, until  # noqa: F401

from lane.core.mother import Child, Mother


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # it may end while it is read
        return False


async def several(start, n=3, scripts=None, **settings):  # noqa: F811
    """main, and n agents below it that have finished their first turn."""
    sup = await start(scripts, **settings)
    main = sup.new()
    await until(lambda: main.proc)
    kids = [sup.new(f"k{i}", "x", "main") for i in range(n)]
    await until(lambda: all(k.status == "done" for k in kids))
    return sup, main, kids


async def mother(sup):
    [task] = sup.mothers.values()
    return await task


async def test_the_second_agent_and_later_ones_are_forked(start):  # noqa: F811
    look = "import os, sys, random, threading, signal\nx = 'mine'\n(os.getppid(), os.getsid(0) == os.getpid(), os.getcwd(), sys.stdin.read(), get_ipython().ipython_dir, signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL, gc.isenabled() if 'gc' in globals() else None, random.random())"
    sup, main, kids = await several(start, scripts={f"k{i}": [{"python": look}, "ok"] for i in range(3)})
    m = await mother(sup)
    assert not isinstance(main.proc, Child) and all(isinstance(k.proc, Child) for k in kids)
    assert {k.proc.pid for k in kids} == set(m.children) and len(sup.mothers) == 1
    outs = [next(b["output"] for b in k.blocks.values() if b["kind"] == "tool") for k in kids]
    for k, out in zip(kids, outs):
        assert f"({m.proc.pid}, True, '{sup.root}', '', '{k.dir}/ipython', True" in " ".join(out.split()), out
    assert len({o.rsplit(",", 1)[1] for o in outs}) == 3  # each has random numbers of its own
    pids = [m.proc.pid, *m.children]
    await sup.close()
    assert not any(map(alive, pids)) and all(k.proc.returncode is not None for k in kids)


async def test_one_that_dies_or_restarts_comes_back(start):  # noqa: F811
    sup, main, [a, b] = await several(start, 2)
    was = a.proc
    os.kill(was.pid, signal.SIGKILL)
    assert await was.wait() == -9
    sup.deliver(a, "main", "again")
    await until(lambda: a.proc is not was and a.status == "done")
    assert isinstance(a.proc, Child) and b.proc.returncode is None and len(sup.mothers) == 1
    was = b.proc
    sup.restart(b)
    await until(lambda: b.proc is not was and b.proc.returncode is None)
    assert isinstance(b.proc, Child) and was.returncode == -9


async def test_a_stopped_one_ends_at_once_and_with_what_it_forked(start):  # noqa: F811
    code = "import os, time\nif not (p := os.fork()): time.sleep(60)\nprint('pid', p)"
    sup, main, [a] = await several(start, 1, {"k0": [{"python": code}, "ok"]})
    pid = int(
        next(b["output"] for b in a.blocks.values() if b["kind"] == "tool").split("pid ")[-1].split()[0]
    )
    assert alive(pid)
    t = time.time()
    await sup.end(a)
    await until(lambda: not alive(pid))
    assert time.time() - t < 4 and a.proc.returncode is not None and not (await mother(sup)).children


async def test_they_survive_the_end_of_the_mother(start):  # noqa: F811
    sup, main, kids = await several(start, 3)
    m, old = await mother(sup), [k.proc for k in kids]
    os.killpg(m.proc.pid, signal.SIGKILL)
    await until(lambda: all(p.returncode == -9 for p in old) and not any(alive(p.pid) for p in old))
    for k in kids:
        sup.deliver(k, "main", "again")
    await until(
        lambda: all(k.proc not in old and k.status == "done" and k.proc.returncode is None for k in kids)
    )
    assert m.ended and (await mother(sup)) is not m and main.proc.returncode is None


async def test_without_a_mother_each_starts_by_itself(start, monkeypatch):  # noqa: F811
    from lane.core import mother as module

    async def fails(*a):
        raise PermissionError("no")

    monkeypatch.setattr(module.Mother, "start", fails)
    sup, main, kids = await several(start, 2)
    assert not any(isinstance(k.proc, Child) for k in kids)
    assert "PermissionError: no" in (sup.home / "s/lane.log").read_text()


async def test_another_or_a_changed_venv_makes_another_mother(start, tmp_path):  # noqa: F811
    venv = tmp_path / "project/.venv"
    sup, main, [a] = await several(start, 1)
    m = await mother(sup)
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("")
    b = sup.new("b", "x", "main")
    await until(lambda: b.status == "done")
    assert b.proc.pid in m.children  # the Python of the agents is another one
    (venv / "bin").mkdir()
    (venv / "bin/python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    (venv / "bin/python").chmod(0o755)
    sup.settings["python"] = str(venv / "bin/python")
    (site := venv / "lib/python3.13/site-packages").mkdir(parents=True)
    for n in 2, 3, 4:
        kids = [sup.new(f"n{n}{i}", "x", "main") for i in range(3)]
        await until(lambda: all(k.status == "done" for k in kids))
        assert len(sup.mothers) == n and any(
            k.proc.pid not in m.children and isinstance(k.proc, Child) for k in kids
        )
        os.utime(venv / "pyvenv.cfg", (n, n)) if n == 2 else (site / "mylib.pth").write_text(
            "/mylib/src\n"
        )  # as after `uv pip install -e`


async def test_many_at_once(start):  # noqa: F811
    sup, main, kids = await several(start, 30, maxAgents=30)
    assert sum(isinstance(k.proc, Child) for k in kids) >= 29
    await asyncio.gather(*(sup.end(k) for k in kids))
    assert not (await mother(sup)).children


async def test_a_caller_that_gives_up_leaves_no_child(start):  # noqa: F811
    sup, main, [a] = await several(start, 1)
    m = await mother(sup)
    r, w = os.pipe()
    task = asyncio.create_task(m.fork([r, w, w]))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await until(lambda: set(m.children) == {a.proc.pid})
    assert isinstance(await m.fork([r, w, w]), Child)
    os.close(r), os.close(w)


async def test_the_sandbox_keeps_processes_of_its_own(start, monkeypatch):  # noqa: F811
    sup = await start()
    sup.boxed = "open"
    s = sup.new()
    assert s is not None
    called = []
    monkeypatch.setattr(sup, "_forked", lambda *a: called.append(a))
    await until(lambda: s.proc or s.status == "failed")
    assert not called


async def test_they_do_not_see_each_others_values(start):  # noqa: F811
    sup, main, [a, b] = await several(
        start, 2, {"k0": [{"python": "y = 1"}, "one"], "k1": [{"python": "'y' in globals()"}, "two"]}
    )
    assert "one" in texts(a) and "two" in texts(b)
    assert any(
        "False" in (x.get("output") or "") for x in b.blocks.values()
    )  # nothing is shared that one of them has made


async def test_without_room_for_a_process_the_others_go_on(start):  # noqa: F811
    sup, main, kids = await several(start, 2)
    resource.prlimit((await mother(sup)).proc.pid, resource.RLIMIT_NPROC, (1, 1))
    new = sup.new("new", "x", "main")
    await until(lambda: new.status == "done")
    assert not isinstance(new.proc, Child) and [k.proc.returncode for k in kids] == [None, None]


async def test_those_that_start_when_the_mother_ends_start_again(start):  # noqa: F811
    sup, main, [a] = await several(start, 1)
    m = await mother(sup)
    kids = [sup.new(f"n{i}", "x", "main") for i in range(8)]
    await until(lambda: len(m.children) >= 5)
    os.killpg(m.proc.pid, signal.SIGKILL)
    await until(lambda: all(k.status in ("done", "failed") for k in kids), 30)
    assert {k.status for k in kids} == {"done"}


async def test_a_mother_that_dies_between_forking_and_saying_so(start, monkeypatch):  # noqa: F811
    """The child that nobody knows of must not read what is meant for the process that takes its place."""
    sup, main, [a] = await several(start, 1)
    m, fork, lost = await mother(sup), Mother.fork, []

    async def dies(self, fds):
        lost.append(await fork(self, fds))
        raise ChildProcessError("it has ended")

    monkeypatch.setattr(Mother, "fork", dies)
    kids = [sup.new(f"n{i}", "x", "main") for i in range(4)]
    await until(lambda: all(k.status in ("done", "failed") for k in kids))
    assert [k.status for k in kids] == ["done"] * 4 and not any(isinstance(k.proc, Child) for k in kids)
    await until(lambda: all(c.returncode is not None for c in lost))
    assert len(lost) == 4 and "crashed" not in (sup.home / "s/lane.log").read_text() and not m.ended


async def test_a_mother_of_a_lane_with_many_open_files(start):  # noqa: F811
    sup, main, [a] = await several(start, 1)
    high = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
    try:
        await (await mother(sup)).end()
        kids = [sup.new(f"b{i}", "x", "main") for i in range(2)]
        await until(lambda: all(k.status == "done" for k in kids))
        assert any(isinstance(k.proc, Child) for k in kids)
    finally:
        for x in high:
            os.close(x)


async def test_stopped_and_told_while_the_mother_starts(start, tmp_path):  # noqa: F811
    """The process that was asked for first must not come after all, beside the new one."""
    slow = tmp_path / "py"
    slow.write_text(f'#!/bin/sh\n[ -n "$LANE_MOTHER" ] && sleep 6.5\nexec {sys.executable} "$@"\n')
    slow.chmod(0o755)
    sup = await start(python=[str(slow)])
    main = sup.new()
    await until(lambda: main.status == "idle")
    k = sup.new("k", "x", "main")
    await until(lambda: sup.mothers)
    ending = asyncio.create_task(sup.stop_agent(k, "you"))
    await asyncio.sleep(0.1)
    sup.steer(k, "come back")
    await ending
    await until(lambda: k.status == "done")
    assert {*(await mother(sup)).children} <= {k.proc.pid}


@pytest.mark.skipif(not shutil.which("uv"), reason="no uv")
async def test_uv_can_tidy_up_when_lane_ends(start, tmp_path, monkeypatch):  # noqa: F811
    root, cache = tmp_path / "project", tmp_path / "cache"
    (root / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0"\n')
    if subprocess.run(["uv", "venv", "-q", "--offline", "--python", sys.executable], cwd=root).returncode:
        pytest.skip("no Python")
    (cache / "builds-v0").mkdir(parents=True)
    if "UV_CACHE_DIR" in os.environ and cache.stat().st_dev != os.stat(os.environ["UV_CACHE_DIR"]).st_dev:
        pytest.skip("uv cannot move its files from one disk to another")
    for d in Path(os.environ["UV_CACHE_DIR"]).iterdir() if "UV_CACHE_DIR" in os.environ else ():
        if d.name != "builds-v0" and d.name[0] != ".":
            (cache / d.name).symlink_to(d)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    sup, main, [a] = await several(start, 1, python=None)
    if not isinstance(a.proc, Child):
        pytest.skip("uv has no packages here")
    await sup.close()
    assert not [p.name for p in (cache / "builds-v0").iterdir() if p.name.startswith(".tmp")]
