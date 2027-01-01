"""Agents that share memory: forked from one process that has loaded everything, see core/mother.py."""

import asyncio
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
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
    look = """import json, os, sys, signal, random
if not (low := os.fork()): os.execvp('sleep', ['sleep', '60'])
print(json.dumps({'mother': os.getppid(), 'own session': os.getsid(0) == os.getpid(), 'cwd': os.getcwd(), 'input': sys.stdin.read(), 'ipython': get_ipython().ipython_dir,
  'children': signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL, 'random': random.random(), 'low': low}))"""
    sup, main, kids = await several(start, scripts={f"k{i}": [{"python": look}, "ok"] for i in range(3)})
    m = await mother(sup)
    assert not isinstance(main.proc, Child) and all(isinstance(k.proc, Child) for k in kids)
    assert {k.proc.pid for k in kids} == set(m.children) and len(sup.mothers) == 1
    outs = [next(b["output"] for b in k.blocks.values() if b["kind"] == "tool") for k in kids]
    outs = [json.loads(x[x.index('{"mother') :]) for x in outs]  # Python may warn of fork() before
    assert len({o.pop("random") for o in outs}) == 3  # each has random numbers of its own
    low = [o.pop("low") for o in outs]
    for k, out in zip(kids, outs):
        assert out == {
            "mother": m.proc.pid,
            "own session": True,
            "cwd": str(sup.root),
            "input": "",
            "ipython": f"{k.dir}/ipython",
            "children": True,
        }
    assert all(map(alive, low))
    await sup.end(kids[0])  # one ends at once, and with what it has forked
    await until(lambda: not alive(low[0]))
    assert len(m.children) == 2
    pids = [m.proc.pid, *m.children, *low]
    await sup.close()
    await until(lambda: not any(map(alive, pids)))
    assert all(k.proc.returncode is not None for k in kids)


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


async def test_they_survive_the_end_of_the_mother(start):  # noqa: F811
    """Also those that start at that moment."""
    sup, main, kids = await several(start, 3)
    m, old = await mother(sup), [k.proc for k in kids]
    new = [sup.new(f"n{i}", "x", "main") for i in range(8)]
    await until(lambda: len(m.children) >= 7)
    os.killpg(m.proc.pid, signal.SIGKILL)
    await until(lambda: all(p.returncode == -9 for p in old) and not any(alive(p.pid) for p in old))
    for k in kids:
        sup.deliver(k, "main", "again")
    await until(
        lambda: all(k.proc not in old and k.status == "done" and k.proc.returncode is None for k in kids)
    )
    await until(lambda: all(k.status in ("done", "failed") for k in new), 30)
    assert {k.status for k in new} == {"done"}
    assert m.ended and (await mother(sup)) is not m and main.proc.returncode is None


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
    for n in 2, 3:
        kids = [sup.new(f"n{n}{i}", "x", "main") for i in range(2)]
        await until(lambda: all(k.status == "done" for k in kids))
        assert len(sup.mothers) == n and any(
            k.proc.pid not in m.children and isinstance(k.proc, Child) for k in kids
        )
        (site / "mylib.pth").write_text("/mylib/src\n")  # as after `uv pip install -e`


async def test_many_at_once_in_a_lane_with_many_open_files(start):  # noqa: F811
    high = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]  # more than select() can take
    try:
        sup, main, kids = await several(start, 30, maxAgents=30)
        assert sum(isinstance(k.proc, Child) for k in kids) >= 29
        await asyncio.gather(*(sup.end(k) for k in kids))
        assert not (await mother(sup)).children
    finally:
        for x in high:
            os.close(x)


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


async def test_without_room_for_a_process_the_others_go_on(start):  # noqa: F811
    sup, main, kids = await several(start, 2)
    resource.prlimit((await mother(sup)).proc.pid, resource.RLIMIT_NPROC, (1, 1))
    new = sup.new("new", "x", "main")
    await until(lambda: new.status == "done")
    assert not isinstance(new.proc, Child) and [k.proc.returncode for k in kids] == [None, None]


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
