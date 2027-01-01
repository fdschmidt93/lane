"""Long Python in the session, such as an eval or a training: what it loses, holds and says while other cells run."""

import time

import pytest
from conftest import pythons


def beside(s, code, begun):
    """A cell that goes on while the test does something else, once there is what it makes first."""
    s.wire.send("python", text=code, quiet=True)
    s.wait_for(lambda: s.py(f"{begun!r} in globals()") == "True")


def heard(s):
    return "\n".join(str(m["content"]) for m in s.messages if m["role"] == "user")


def test_the_end_of_a_session_loses_no_rows(lane, tmp_path):
    """What is open is written and atexit runs, but what hangs there holds up nobody."""
    s = lane()
    s.py(
        "import atexit, time\nf = open('rows.jsonl', 'w')\nfor i in range(100): n = f.write(f'{i}\\n')\n"
        "atexit.register(time.sleep, 60); atexit.register(lambda: open('bye.txt', 'w').write('x'))"
    )
    begun = time.time()
    s.wire.send("exit"), s.proc.wait(20)
    assert time.time() - begun < 10
    assert len((tmp_path / "rows.jsonl").read_text().split()) == 100 and (tmp_path / "bye.txt").exists()


def test_what_asyncio_leaves_undone_is_said(lane):
    s = lane()
    s.py(
        "import asyncio\ngo = False\nlock = asyncio.Semaphore(1)\nasync def one():\n"
        "    async with lock:\n        while not go: await asyncio.sleep(0.01)"
    )
    assert "have not ended: 1" in s.py("t = asyncio.create_task(one())\nawait asyncio.sleep(0.01)")
    assert "have not ended" not in s.py("go = True\nawait t")
    beside(s, "go = False\nboth = [one(), one()]\nawait asyncio.gather(*both)", "both")
    s.wait_for(lambda: s.py("lock.locked()") == "True")
    assert "an event loop of their own" in s.py("await one()")
    s.py("go = True")


NET = "class Net:\n    def __init__(self): self.w = 1\n    def f(self): return 1\n"
TRAIN = """import copy, pickle, time
from netmod import Net
def train():
    net = Net()
    while not os.path.exists('go'): time.sleep(0.05)
    twin = copy.deepcopy(net)
    with open('net.pickle', 'wb') as f: pickle.dump([net, twin], f)
    return type(twin) is type(net)
job = bg(train)"""


@pytest.mark.parametrize("python", pythons()[:2])
def test_a_training_can_save_after_its_module_was_edited(lane, tmp_path, python):
    (tmp_path / "netmod.py").write_text(NET)
    s = lane(python=python)
    s.py("import os\n" + TRAIN)
    for n in (2, 3):  # twice, as the class is a new one each time
        s.py(f"open('netmod.py', 'a').write('    def g{n}(self): return {n}\\n')")
    (tmp_path / "go").write_text("")
    assert s.py("job.wait(5)") == "True"
    out = s.py("a, b = pickle.load(open('net.pickle', 'rb')); type(a) is type(b) is Net, a.w, a.g3()")
    assert out == "(True, 1, 3)"


@pytest.mark.parametrize("python", pythons()[:2])
def test_what_failed_keeps_nothing_in_memory(lane, python):
    s = lane(python=python)
    s.py(
        "import gc, weakref\nclass Model: pass\nseen = []\ndef inner(m): raise ValueError('no memory')\n"
        "def train():\n    m = Model(); seen.append(weakref.ref(m))\n    try: inner(m)\n    except ValueError as e: raise RuntimeError('failed') from e"
    )
    assert "caused by ValueError" in s.py("train()")
    s.py("job = bg(train); job.done.wait(5)")
    assert s.py("gc.collect(); [m() for m in seen], job.status") == "([None, None], 'exit 1')"
    assert "in train" in s.py("job.wait()")  # where it was is still told


def test_a_failure_is_told_while_the_cell_that_started_it_works(lane):
    code = (
        "import time\nbg(bash, 'sleep 0.5; exit 3', name='server'); bg(bash, 'sleep 0.5', name='fine')\n"
        "bg(bash, 'true').wait()\nwhile not stop: time.sleep(0.1)"
    )
    s = lane([{"python": code, "wait": 0.2}, "waiting", "seen", "end"])
    s.py("stop = False")
    s.turn("go")
    s.wait_for(lambda: "server ended with exit 3" in heard(s))
    assert "fine" not in heard(s)
    s.py("stop = True")
    s.wait_for(lambda: "fine finished" in heard(s))


@pytest.mark.parametrize("python", pythons()[:2])
def test_each_cell_has_its_own_output(lane, tmp_path, python):
    s = lane(python=python)
    wait = "while not os.path.exists('{0}'): time.sleep(0.02)\n"
    beside(
        s,
        "%%capture got\nimport os, threading, time\nprint('mine')\nt = threading.Thread(target=print, args=('thread',)); t.start()\n"
        + wait.format("one")
        + "print('end')\n5",
        "t",
    )
    assert s.py("print('x'); 43") == "x\n43"
    assert s.py("44;") == "[ok, no output]"  # which hides the value of this one only
    (tmp_path / "one").touch()
    s.wait_for(lambda: s.py("'got' in globals()") == "True")
    assert s.py("got.stdout.split(), len(got.outputs)") == "(['mine', 'thread', 'end'], 1)"
    beside(
        s,
        "import contextlib, io, sys\nout, err = io.StringIO(), io.StringIO()\n"
        "with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):\n"
        "    print(1); print('e', file=sys.stderr); inside = True\n    "
        + wait.format("two")
        + "    print(2); print('e', file=sys.stderr)\nover = True",
        "inside",
    )
    assert s.py("print('y')") == "y"
    (tmp_path / "two").touch()
    s.wait_for(lambda: s.py("'over' in globals()") == "True")
    assert s.py("out.getvalue().split(), err.getvalue().split()") == "(['1', '2'], ['e', 'e'])"


def test_what_a_thread_prints_after_its_cell_is_told(lane):
    late = "import os, threading, time\ndef work():\n    while not os.path.exists('go'): time.sleep(0.02)\n    print('step 1'); raise ValueError('boom')\nt = threading.Thread(target=work); t.start()"
    s = lane([{"python": late}, {"python": "open('go', 'w').close(); t.join(); print('other')"}, "ok"])
    s.turn("go")
    results = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert results[1] == "other" and "step 1" in heard(s) and "ValueError: boom" in heard(s)


def test_the_last_function_for_a_pattern_counts(lane):
    s = lane()
    s.py(
        "a, b = [], []\njob = bg(bash, 'echo one; while [ ! -e go ]; do sleep 0.05; done; echo two; sleep 60')"
    )
    s.py("job.on_line('.', a.append)"), s.wait_for(lambda: s.py("a") == "['one']")
    s.py("job.on_line('.', b.append)"), s.wait_for(lambda: s.py("b") == "['one']")
    s.py("open('go', 'w').close()"), s.wait_for(lambda: s.py("b") == "['one', 'two']")
    assert s.py("a") == "['one']"
    s.py("job.on_line('.', None)\njob2 = bg(bash, 'echo x').on_line('x', a.append); job2.wait()")
    assert s.py("job.watches") == "{}"


def test_a_report_that_wait_gives_is_said_to_be_read(lane):
    """Also if wait() returns before lane has done all that the end of an agent brings: else the next process is told of it again."""
    s = lane(["ok"], restarted="it crashed")
    s.wire.send("agent", name="a", status="working", known=True)
    s.py("import threading, time\na = me.agents['a']")
    s.py(
        "class Slow(threading.Event):\n    def set(self): super().set(); time.sleep(0.5)\na.done = Slow()\n"
        "got = []\nt = threading.Thread(target=lambda: got.append(a.wait(9))); t.start()"
    )
    s.wire.send("agent", id="r1", name="a", status="done", report="A")
    s.wait_for(lambda: s.py("got") == "['A']")
    s.wait_for(lambda: any(m["op"] == "forget" and m["ids"] == ["r1"] for m in s.sent))
