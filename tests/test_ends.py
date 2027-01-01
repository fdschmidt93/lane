"""Whoever waits for a command, a function or a cell hears that it ended, also if lane itself has trouble."""

from test_review_supervisor import texts
from test_supervisor import Ui, start, until  # noqa: F401

BREAK = "from lane.live import jobs as J, cells as C\ndef full(*a): raise OSError(28, 'No space left on device')\n"


def test_bash_returns_when_its_result_cannot_be_kept(lane):
    s = lane()
    s.py(BREAK + "real, J.Shell._reap = J.Shell._reap, full")
    out = s.py("x = bash('echo hi; exit 3'); str(x), x.returncode, x.ok", 20)
    assert out.startswith("('hi', 3, False)")
    assert "No space left" in s.py("print(bash('echo hi').shown())", 20)
    s.py("J.Shell._reap = real")
    assert s.py("bash('echo hi').ok") == "True"


def test_a_job_ends_when_its_output_cannot_be_merged(lane):
    s = lane()
    s.py(BREAK + "real, J.Shell._merge = J.Shell._merge, full")
    assert "No space left" in s.py("j = bg(bash, 'sleep 0.3; echo hi'); j.wait(10); j", 20)
    assert s.py("j.running") == "False"


def test_a_command_that_fills_the_disk(lane):
    """You hear what is missing; the folder and the variables stay as they were, and the next command runs."""
    s = lane()
    s.run("bash", "export A=1; mkdir sub; cd sub")
    s.py(
        BREAK
        + """from pathlib import Path
real, opened = {n: getattr(Path, n) for n in ("write_text", "write_bytes")}, J.open_own
for n in real: setattr(Path, n, lambda p, *a, n=n, **k: full() if p.name[0] == "b" else real[n](p, *a, **k))
J.open_own = full"""
    )
    out = s.run("bash", "trap '' XFSZ; ulimit -f 0; export A=2; cd ..; echo RESULT 42")
    assert (
        "output may be missing: No space left" in out
        and "folder and variables stay as they were before it" in out
    )
    assert "No space left" in s.py("print(bash(\"trap '' XFSZ; ulimit -f 0; echo RESULT 42\").shown())")
    assert (
        s.run("bash", 'touch ../x; rm ../x; echo "$A ${PWD##*/} ${HOME:+home}"') == "1 sub home"
    )  # the script itself had no file
    s.py("for n in real: setattr(Path, n, real[n])\nJ.open_own = opened")
    assert (
        s.run("bash", "cd ..; export A=3") == "[ok, no output]"
        and s.run("bash", 'echo "$A ${PWD##*/}"') == f"3 {s.tmp.name}"
    )
    assert (s.dir / "jobs.jsonl").read_text().count(
        "RESULT 42"
    ) == 2  # so that lane can end what they have left behind


def test_a_function_ends_when_its_output_has_no_file(lane):
    s = lane()
    out = s.py(
        """
import builtins, threading, lane.live.cells as C
def few(*a, **k): raise OSError(24, 'Too many open files')
C.open = few
j = bg(len, 'ab'); r = j.done.wait(5); del C.open
r, str(j.error)""",
        20,
    )
    assert out == "(True, '[Errno 24] Too many open files')"


def test_a_job_of_an_earlier_process_ends_when_its_output_cannot_be_merged(lane, tmp_path):
    s = lane()
    s.py("bg(bash, 'sleep 1.5; echo built; exit 2', name='build')")
    s.proc.kill(), s.proc.wait()
    s = lane(["ok"], tmp=tmp_path, restarted="test")
    s.py(
        "import resource as r\nold = r.getrlimit(r.RLIMIT_FSIZE); r.setrlimit(r.RLIMIT_FSIZE, (0, old[1]))\nme.jobs['build'].done.wait(5); r.setrlimit(r.RLIMIT_FSIZE, old)"
    )
    assert "lane could not keep all of its result" in s.py("me.jobs['build']")


def test_a_command_or_function_that_cannot_begin_is_no_job(lane):
    s = lane()
    assert "TypeError" in s.py("bg(bash, 'true', cwd=5)")
    assert "No space left" in s.py(
        BREAK
        + "from pathlib import Path\nreal, Path.write_text = Path.write_text, full\ntry: bg(len, 'ab')\nfinally: Path.write_text = real"
    )
    assert (
        s.py(
            "from lane.live import turn\n[j for j in me.jobs if j.kind == 'shell' or j.name == 'len'], turn.waiting()"
        )
        == "([], 0)"
    )


async def test_a_fork_knows_who_and_where_it_is(start):  # noqa: F811
    seen = []
    sup = await start(
        {
            "main": [{"python": "x = 41; f = agent('look at it', name='twin', fork=True)"}, "started", "ok"],
            "twin": [
                lambda b: (
                    seen.append(b["messages"])
                    or {"python": "edit(me.folder / 'kit.py', 'def bash(', 'mine = x + 1\\n\\n\\ndef bash(')"}
                ),
                "done",
            ],
        }
    )
    s, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "ok" in texts(s))
    told = next(m["content"] for m in seen[0] if m["role"] == "user" and "You are now twin" in m["content"])
    assert "me.folder is a folder of your own now" in told and "'main'" in told
    assert seen[0][-1]["content"].endswith("look at it")
    assert (
        "mine = x + 1" in (sup.sessions["twin"].dir / "kit.py").read_text()
        and "mine = x" not in (s.dir / "kit.py").read_text()
    )
    assert "Traceback" not in str(sup.sessions["twin"].blocks)
