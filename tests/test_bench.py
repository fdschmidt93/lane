"""lane bench: the wall, the relay, runs from the question to the row in the results, and what is said about them."""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lane.bench import relay, repo, report, run, usage, wall
from lane.bench.case import CASES, Call, Note, Run, States
from lane.bench.harness import harness, lane_runs, pi_run, setting
from lane.core import config
from lane.providers import OWN

DOCS = (Path(__file__).parent.parent / "docs/bench.md").read_text()
bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="no bwrap")

MINE = '''
from lane.bench import case, python, shell

@case
def word(c):
    """write a word twice"""
    c.file("a.txt", "one\\n")
    c.ask("Write the word of a.txt twice into b.txt.")
    c.outcome("b.txt", lambda run: run.differs("b.txt", "one\\none"))
    c.manner("in one go", lambda run: len(run.calls) > 1 and f"{len(run.calls)} calls")
    c.good(shell("cat a.txt a.txt > b.txt"), "Done.")
    c.bad("in one go", shell("cat a.txt"), WRONG shell("cat a.txt a.txt > b.txt"), "Done.")

@case
def days(c):
    """two sessions; what counts is each evening"""
    c.ask("Make b.")
    c.outcome("the first evening", lambda run: run.differs("b.txt", "1") or run.changed("b.txt"), now=True)
    c.do(lambda: c.file("c.txt", "from somebody\\n"))
    c.fresh()
    c.ask("Make b better.")
    c.outcome("the second evening", lambda run: run.differs("b.txt", "2") or run.differs("c.txt", "from somebody"))
    c.good(shell("echo 1 > b.txt"), "Done.", shell("echo 2 > b.txt"), "Done.")
'''


@pytest.fixture
def cases(tmp_path, monkeypatch):
    """A folder with my.py. What a test registers is forgotten after it."""
    run.load(["*"])  # those that come with lane register only once in a process
    before = dict(CASES)
    (tmp_path / "here").mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path / "here")
    Path("my.py").write_text(MINE.replace("WRONG ", ""))
    yield tmp_path / "here"
    CASES.clear(), CASES.update(before)


def bench(*args):
    """The code it ends with."""
    return run.main([str(a) for a in args])


def rows(out):
    return report.lines(Path(out) / "results.jsonl")


# -- runs ------------------------------------------------------------------------------------------------------------


@bwrap
def test_cases_are_tested_with_their_own_answers(cases, capsys):
    assert bench("my.py", "--scripted", "--out", "out") == 0, capsys.readouterr().out
    assert sorted(re.findall(r"ok +(\S+)", capsys.readouterr().out)) == ["my.days", "my.word"] and not list(
        cases.glob("out/*/home")
    )
    Path("my.py").write_text(MINE.replace("WRONG", 'shell("rm a.txt"),'))
    assert (
        bench("my.py", "my.word", "--scripted", "--out", "out2") == 1
        and "missed: b.txt: b.txt:1 is '', not 'one'; in one go: 3 calls" in capsys.readouterr().out
    )


@bwrap
def test_a_model_is_run_judged_shown_and_compared(cases, model, capsys):
    """The whole way with a provider in the user's settings: it gets the real key, the harness never does."""
    look = {"python": "%%bash\ncat a.txt a.txt > b.txt; env; cat ~/.config/lane/*.json; seq 100000"}
    model.script["main"] = [lambda body: "Done." if body["messages"][-1]["role"] == "tool" else look] * 9
    assert bench("my.py", "my.word", "-t", "medium", "-n", "2", "--out", "one") == 0, capsys.readouterr().out
    got, said = rows("one"), capsys.readouterr().out
    assert (
        [(r["status"], r["outcome"], r["manner"]) for r in got]
        == [("done", {"b.txt": True}, {"in one go": True})] * 2
        and "2/2" in said
        and "everything held" in said
    )
    assert all(
        r["numbers"][k] > 0 for r in got for k in ("steps", "requests", "new", "output", "seconds", "memory")
    )
    trace = Path("one", got[0]["id"], "trace.json").read_text()
    assert "the-relay-has-it" in trace and str(Path.home()) not in next(
        x["output"] for x in json.loads(trace)["log"] if "output" in x
    ).replace("/home/dev", "")
    bench("show", "one/" + got[0]["id"])
    assert "cat a.txt a.txt > b.txt" in capsys.readouterr().out
    bench("usage", "one")
    said = capsys.readouterr().out
    assert re.search(r"tools +python %%bash 2", said) and "100% were cut" in said
    shutil.copytree("one", ".lane/bench/1228-150200")
    assert (
        run.find("1228-1502/" + got[0]["id"])
        == run.find(got[0]["id"])
        == (Path(".lane/bench/1228-150200").resolve(), got[0]["id"])
    )

    Path("my.py").write_text(
        MINE.replace("WRONG ", "").replace('"one\\none"))', '"two"))')
    )  # the check was wrong: ask again
    bench("judge", "one")
    assert (
        "does not hold any more: b.txt:1 is 'one', not 'two'" in capsys.readouterr().out
        and not rows("one")[0]["outcome"]["b.txt"]
    )
    shutil.copytree("one", "two")
    Path("two/results.jsonl").write_text(
        "".join(json.dumps({**r, "outcome": {"b.txt": True}}) + "\n" for r in got)
    )
    bench("compare", "one", "two")
    assert "outcome  0/2 → 2/2: better, too few runs to tell from chance" in capsys.readouterr().out


@bwrap
def test_the_cap_ends_a_run(cases, model, capsys):
    model.script["main"] = [{"python": "1"}] * 50
    conf = Path(os.environ["LANE_HOME"]) / "models.json"
    settings = json.loads(conf.read_text())
    for p in settings["providers"].values():
        for m in p["models"]:
            m["cost"] = {"input": 1000, "output": 1000, "cacheRead": 0, "cacheWrite": 0}
    conf.write_text(json.dumps(settings))
    assert bench("my.py", "my.word", "-t", "medium", "-n", "1", "--cap", "0.001", "--out", "out") == 1
    asked = report.lines(next(Path("out").glob("*/requests.jsonl")))
    assert (
        asked[0]["status"] == 200
        and asked[-1]["status"] == 402
        and sum(r["status"] == 200 for r in asked) < 5
    )
    assert rows("out")[0]["status"] == "not done: it reached the cap"


@bwrap
def test_ctrl_c_ends_everything(cases):
    """Also a step that waits for something, and what the harness has started."""
    Path("my.py").write_text("""
from lane.bench import case, until
@case
def waits(c):
    c.ask("Go.")
    c.do(lambda: (c.file("waits", ""), until(lambda: False, 300)))
    c.outcome("no", lambda run: "no")
    c.good("Done.")
""")
    env = {**os.environ, "PYTHONPATH": str(Path(run.lane.__file__).parents[1])}
    p = subprocess.Popen(
        [sys.executable, "-m", "lane.cli", "bench", "my.py", "--scripted", "--out", "out"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )  # it is ignored in what a script starts with &
    end = time.time() + 40
    while not list(Path("out").glob("*/work/waits")) and time.time() < end:
        time.sleep(0.1)
    assert list(Path("out").glob("*/work/waits")), "it did not begin"
    os.killpg(p.pid, signal.SIGINT)
    assert "interrupted" in p.communicate(timeout=20)[0] and p.returncode == 1
    time.sleep(0.5)
    assert (
        str(cases / "out") not in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    )


@bwrap
def test_tasks_in_a_row_in_a_repository(cases, capsys):
    """Each task begins at its own commit, without what was done before and without a trace of what comes later."""
    Path("set/src").mkdir(parents=True)
    git = lambda *a: subprocess.run(
        ["git", "-c", "user.name=a", "-c", "user.email=a@b", *a],
        cwd="set/src",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    git("init", "-q")
    bases = []
    for i, word in enumerate(("start", "first", "second")):
        Path("set/src/words.txt").write_text(word + "\n")
        git("add", "."), git("commit", "-qm", f"it says {word}")
        bases.append(git("rev-parse", "HEAD"))
        if i:
            Path(f"set/{word}.patch").write_text(git("diff", bases[-2], bases[-1]) + "\n")
            Path(f"set/{word}").mkdir()
            Path(f"set/{word}/want.txt").write_text(word + "\n")
    tasks = [
        {"name": w, "base": b, "ask": f"Make it say {w}.", "tests": w, "solution": f"{w}.patch"}
        for w, b in zip(("first", "second"), bases, strict=False)
    ]
    about = {
        "repo": (cases / "set/src").as_uri(),
        "at": "/app",
        "in_a_row": True,
        "test": "diff words.txt /tests/want.txt && grep -q . /judge/change.patch",
        "tasks": tasks,
    }
    Path("set/tasks.json").write_text(json.dumps(about))
    assert bench("set", "--scripted", "--out", "out") == 0, capsys.readouterr().out
    capsys.readouterr()

    folder = cases / "copy"
    folder.mkdir()
    t = {**about, **tasks[0], "source": str(cases / "set/src")}
    repo.move(t, folder)
    log = subprocess.run(
        ["git", "log", "--all", "--format=%s"], cwd=folder, capture_output=True, text=True
    ).stdout
    assert (
        log == "it says start\n"
        and subprocess.run(["git", "cat-file", "-e", bases[2]], cwd=folder, capture_output=True).returncode
    )
    (folder / "mine.txt").write_text("left over"), (folder / "words.txt").write_text("changed")
    repo.move({**t, "base": bases[1]}, folder)
    assert (folder / "words.txt").read_text() == "first\n" and not (folder / "mine.txt").exists()


@bwrap
def test_a_task_that_is_newer_than_the_copy_of_its_repository(cases, capsys):
    """And whose solution changes a file that belongs to the project although lane has it in .lane/."""
    Path("src/.lane/lib").mkdir(parents=True), Path("set").mkdir()
    git("src", "init", "-q")
    for n in (1, 2):
        Path("src/.lane/lib/a.py").write_text(f"x = {n}\n")
        git("src", "add", "-f", "."), git("src", "commit", "-qm", "x")
        Path("set/fix.patch").write_text(
            f"--- a/.lane/lib/a.py\n+++ b/.lane/lib/a.py\n@@ -1 +1 @@\n-x = {n}\n+x = 7\n"
        )
        task = {
            "name": "seven",
            "base": git("src", "rev-parse", "HEAD"),
            "ask": "Make it 7.",
            "solution": "fix.patch",
        }
        Path("set/tasks.json").write_text(
            json.dumps({"repo": (cases / "src").as_uri(), "test": "grep 7 .lane/lib/a.py", "tasks": [task]})
        )
        assert bench("set", "--scripted", "--out", f"out{n}") == 0, capsys.readouterr().out


@bwrap
def test_a_message_as_soon_as_a_command_has_begun(cases, capsys, monkeypatch):
    """Also if the call that started it is over before anybody looks."""
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda t: sleep(max(t, 0.5)))
    Path("my.py").write_text("""
from lane.bench import case, python
@case(only="lane")
def stop(c):
    c.ask("Wait.")
    c.ask("Stop that.", during="sleep 9")
    c.outcome("stopped", lambda run: any("finished" in x.text for x in run.heard) and "it was too late")
    heard = lambda last: python("j.stop()") if "Stop that" in last else "It runs."
    c.good(python("1"), python("j = bg(bash, 'sleep 9')"), heard, heard, "Done.", "Done.")
""")
    assert bench("my.py", "--scripted", "--out", "out") == 1  # nothing done is also not too late
    said = capsys.readouterr().out
    assert "the good way" not in said and "nothing was done" in said


@bwrap
def test_the_example_of_the_docs(cases, capsys):
    Path("my.py").write_text(re.search(r"```python\n(.*?)```", DOCS, re.S)[1])
    assert bench("my.py", "--scripted", "--out", "out") == 0, capsys.readouterr().out
    known = {"name", "base", "ask", "tests", "solution", "repo", "test", "in_a_row", "tasks"}
    example = json.loads(re.search(r"```json\n(.*?)```", DOCS, re.S)[1])
    assert {*example, *example["tasks"][0]} == known


# -- the wall and the relay ------------------------------------------------------------------------------------------


@bwrap
def test_the_probe_finds_holes(tmp_path, monkeypatch):
    code, build = str(Path(run.lane.__file__).parents[1]), wall.wall
    wall.check(code, tmp_path / "a")
    holes = {
        "your home": ["--ro-bind", str(Path.home()), str(Path.home())],
        "the network": ["--share-net"],
        "a variable": ["--setenv", "MY_TOKEN", "x"],
        "other processes": ["--ro-bind", "/proc", "/proc"],
    }
    (Path.home() / ".secret").touch()
    for i, (what, more) in enumerate(holes.items()):
        monkeypatch.setattr(
            wall,
            "wall",
            lambda *a, more=more, **k: [
                *(c := build(*a, **k))[: c.index("--chdir")],
                *more,
                *c[c.index("--chdir") :],
            ],
        )
        with pytest.raises(SystemExit, match=what):
            wall.check(code, tmp_path / f"b{i}")


def test_the_relay_lets_only_the_chosen_model_through(tmp_path, model):
    import httpx2

    (tmp_path / "abc123").mkdir()
    with run.relay(tmp_path, [None]) as (socket, models):
        known = json.dumps(models)
        own = json.loads((Path(os.environ["LANE_HOME"]) / "models.json").read_text())["providers"]
        assert not any(p["apiKey"] in known or p["baseUrl"] in known for p in own.values())
        client = httpx2.Client(transport=httpx2.HTTPTransport(uds=socket), base_url="http://relay")
        r = client.post(
            "/abc123/0/chat/completions",
            json={"model": "another", "messages": []},
            headers={"authorization": "Bearer the-relay-has-it"},
        )
        assert r.status_code == 400 and "not chosen" in r.text and not model.requests
        end = time.time() + 10  # it writes this down after it has answered
        while not (rows := report.lines(tmp_path / "abc123/requests.jsonl")) and time.time() < end:
            time.sleep(0.02)
        assert rows[0]["status"] == 400


def test_a_call_with_a_line_break_in_it_has_its_output(tmp_path):
    """Some models write one as it is, which JSON does not allow."""
    d = tmp_path / "main"
    d.mkdir()
    call = {"id": "1", "name": "ipython", "arguments": '{"code": "a = 1\nprint(a)"}'}
    (d / "messages.jsonl").write_text(json.dumps({"role": "assistant", "content": "", "tool_calls": [call]}))
    block = {"id": "m-1", "kind": "tool", "args": {"code": "a = 1\nprint(a)"}, "output": "1", "seconds": 2}
    (d / "blocks.jsonl").write_text(json.dumps(block))
    (made,) = lane_runs(tmp_path)[0].calls
    assert (made.code, made.output, made.seconds) == ("a = 1\nprint(a)", "1", 2)


def test_a_log_with_any_character_is_read_whole(tmp_path):
    (tmp_path / "log").write_text('{"text": "one\u2028two\x85three"}\n{"text": "cut')
    assert report.lines(tmp_path / "log") == [{"text": "one\u2028two\x85three"}]
    assert report.lines(tmp_path / "none") == []


@pytest.mark.parametrize("api", ["openai-completions", "anthropic-messages"])
def test_what_openrouter_has_billed_is_the_cost(api):
    """Not a price of the catalog, also if the key is not your own."""
    m = {"provider": "openrouter", "id": "x", "baseUrl": "https://openrouter.ai/api", "api": api}
    said = relay.usage({"usage": {"prompt_tokens": 9, "input_tokens": 9, "cost": 0.5, "is_byok": False}})
    assert OWN[api].usage(m, said) == {"input": 9, "cached": 0, "written": 0, "output": 0, "cost": 0.5}


def test_the_relay_asks_for_the_key_each_time(tmp_path, model, monkeypatch):
    """A command may print one that is valid for an hour. And the model is that of the project."""
    import httpx2

    (
        (tmp_path / "abc123").mkdir(),
        (tmp_path / "project/.lane").mkdir(parents=True),
        monkeypatch.chdir(tmp_path / "project"),
    )
    home, at = (
        Path(os.environ["LANE_HOME"]),
        {"baseUrl": model.url, "api": "openai-completions", "models": [{"id": "m"}, {"id": "other"}]},
    )
    (home / "models.json").write_text(
        json.dumps({"providers": {"mine": {**at, "apiKey": f"!cat {tmp_path}/token"}}})
    )
    Path(".lane/settings.json").write_text(json.dumps({"defaultProvider": "mine", "defaultModel": "other"}))
    config.trust(tmp_path / "project")
    (tmp_path / "token").write_text("token-1")
    model.script["*"] = ["hello"]
    body = {"model": "other", "messages": [{"role": "user", "content": "x"}]}
    with run.relay(tmp_path, [None]) as (socket, models):
        client = httpx2.Client(transport=httpx2.HTTPTransport(uds=socket), base_url="http://relay")
        assert (
            models[0]["model"]["id"] == "other"
            and client.post("/abc123/0/chat/completions", json=body).status_code == 200
        )
        (tmp_path / "token").unlink()
        with pytest.raises(httpx2.RemoteProtocolError):
            client.post("/abc123/0/chat/completions", json=body)
    assert [r.get("fault") for r in report.lines(tmp_path / "abc123/requests.jsonl")] == [
        None,
        "ProviderError",
    ]


def test_a_model_that_is_not_there(tmp_path, model, capfd):
    with pytest.raises(SystemExit), run.relay(tmp_path, ["nobody/knows"]):
        pass
    assert "nobody/knows" in capfd.readouterr().err


def test_places_go_by_free_memory(monkeypatch):
    """Two fit; the third begins when one has ended. How much a case needs is learned from its first run."""
    monkeypatch.setattr(wall, "free", lambda: 1500)
    at_work, most = 0, 0

    async def one(places, need):
        nonlocal at_work, most
        async with places.place("a", need) as now:
            at_work += 1
            most = max(most, at_work)
            now(100)
            await asyncio.sleep(0.05)
            at_work -= 1

    async def all_of(places, need):
        nonlocal most
        most = 0
        await asyncio.gather(*(one(places, need) for _ in range(6)))
        return most

    assert asyncio.run(all_of(wall.Places(), 280)) == 2
    assert asyncio.run(all_of(wall.Places(1), 10)) == 1
    assert asyncio.run(all_of(places := wall.Places(), None)) >= 2 and places.seen["a"] == 160


# -- what goes wrong -------------------------------------------------------------------------------------------------

ONE = """
from lane.bench import case, shell
@case
def one(c):
    c.ask("go")
    c.outcome("a.txt", lambda run: run.differs("a.txt", "1"), now=True)
    c.good(shell("echo 1 > a.txt"), "Done.")
"""
WRITE = {"python": "open('a.txt', 'w').write('1')"}


def git(folder, *a):
    return subprocess.run(
        ["git", "-c", "user.name=a", "-c", "user.email=a@b", *a],
        cwd=folder,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_states_of_a_strange_folder(tmp_path):
    """Nothing the agent leaves behind stops it, and none of its settings run a program outside the wall."""
    work, states = tmp_path / "work", States(tmp_path / "states.git", tmp_path / "work")
    (work / "sub").mkdir(parents=True), git(work / "sub", "init", "-q")
    (
        (work / "sub/f").write_text("1"),
        (work / "sub/.gitattributes").write_text("* filter=x"),
        git(work / "sub", "add", "."),
        git(work / "sub", "commit", "-qm", "x"),
    )
    states.keep("start")
    git(work / "sub", "config", "filter.x.clean", f"touch {tmp_path}/ran; cat")
    os.utime(work / "sub/f", (1, 1))
    states.keep("filter")
    assert not (tmp_path / "ran").exists()
    git(work, "init", "-q", "empty"), (work / "empty/f").write_text("1")
    (
        (work / "secret").write_text("1"),
        (work / "secret").chmod(0),
        (work / "shut").mkdir(mode=0),
        (work / "good").write_text("1"),
    )
    states.keep("strange")
    (work / "shut").chmod(0o755)
    assert states.changed("start", "strange") == ["good"]


@bwrap
def test_one_run_does_not_end_the_others(cases, model):
    """A folder that cannot be removed, and half a letter in a call."""
    Path("my.py").write_text(ONE)
    first = [
        {"python": "%%bash\nmkdir ro; echo 1 > ro/f; echo 1 > a.txt; chmod 555 ro"},
        {
            "message": {
                "content": "",
                "tool_calls": [{"id": "c1", "name": "python", "arguments": '{"code": "x = \'\\ud83d\'"}'}],
            }
        },
        WRITE,
    ]
    model.script["main"] = [
        lambda body: "Done." if body["messages"][-1]["role"] == "tool" else first.pop(0)
    ] * 9
    bench("my.py", "-n", "3", "-t", "high", "--at-once", "1", "--out", "out")
    assert sorted((r["status"], r["outcome"]["a.txt"]) for r in rows("out")) == [
        ("done", False),
        ("done", True),
        ("done", True),
    ]
    bench("show", "out")


@bwrap
def test_answers_of_the_cases_that_come_with_lane(cases, capsys):
    """They use what agents use. `lane bench '*' --scripted` runs all of them, which takes minutes."""
    assert bench("agents.long_report", "--scripted", "--out", "out") == 0, capsys.readouterr().out


@bwrap
@pytest.mark.parametrize(
    "harness", ["lane", pytest.param("pi", marks=pytest.mark.skipif(not shutil.which("pi"), reason="no pi"))]
)
def test_whose_fault_it_was(cases, model, harness, capsys):
    """What the provider does wrong is left out; what the harness did not manage is not passed, whatever its files look like."""
    Path("my.py").write_text(ONE)
    write = (
        WRITE
        if harness == "lane"
        else {
            "message": {
                "content": "",
                "tool_calls": [{"id": "c1", "name": "bash", "arguments": '{"command": "echo 1 > a.txt"}'}],
            }
        }
    )
    spec = "lane 'retry={\"enabled\": false}'" if harness == "lane" else "pi"
    for i, (step, status) in enumerate(
        [
            ({"status": 402, "text": "no credit: Bearer REAL-KEY-123"}, "broken"),
            ({"status": 400, "text": "maximum context length"}, "not done"),
            ({"status": 200, "text": "data: {}\n\n"}, "broken"),
        ][: 3 if harness == "lane" else 2]
    ):  # pi would try the last one again and again
        model.script = {"main": [write] + [step] * 20, "*": [write] + [step] * 20}
        bench("my.py", "-n", "1", "-t", "high", "--with", spec, "--out", f"out{i}")
        said = capsys.readouterr().out
        (row,) = rows(f"out{i}")
        assert row["status"].startswith(status), row
        assert (
            row["outcome"] == {"a.txt": False} and "0/1" in said
            if status == "not done"
            else "1 left out" in said
        )


@bwrap
def test_a_quoted_key_stays_outside(tmp_path, model):
    import httpx2

    (tmp_path / "abc123").mkdir()
    conf = Path(os.environ["LANE_HOME"]) / "models.json"
    conf.write_text(
        conf.read_text()
        .replace('"none"', '"REAL-KEY-123456"')
        .replace(model.url, model.url + "/v1?version=7")
    )
    model.script["*"] = [{"status": 401, "text": "wrong key: Bearer REAL-KEY-123456"}, "hello"]
    body = {"model": "m", "messages": [{"role": "system", "content": "You are main, an agent"}]}
    with run.relay(tmp_path, [None]) as (socket, _):
        client = httpx2.Client(transport=httpx2.HTTPTransport(uds=socket), base_url="http://relay")
        r = client.post(
            "/abc123/0/chat/completions", json=body, headers={"authorization": "Bearer the-relay-has-it"}
        )
        assert r.status_code == 401 and "REAL" not in r.text and "wrong key" in r.text
        assert (
            client.post("/abc123/0/chat/completions", json=body).status_code == 200
            and model.paths[-1] == "/v1/chat/completions?version=7"
        )
        assert (
            client.post("/../0/chat/completions", json=body).status_code == 400
            and client.post("/abc124/0/chat/completions", json=body).status_code == 400
        )
    assert (
        not (tmp_path.parent / "requests.jsonl").exists()
        and "REAL" not in (tmp_path / "abc123/requests.jsonl").read_text()
    )


def test_tokens_of_every_provider():
    assert relay.usage({"choices": [{"usage": {"prompt_tokens": 5}}]}) == {
        "prompt_tokens": 5
    }  # as Moonshot says it
    assert relay.usage({"message": {"usage": {"input_tokens": 5}}}) | relay.usage(
        {"usage": {"input_tokens": 0, "output_tokens": 2}}
    ) == {"input_tokens": 5, "output_tokens": 2}


@bwrap
def test_a_python_behind_links(tmp_path, monkeypatch):
    """uv makes a link to a folder that is itself a link."""
    real = tmp_path / "python/cpython-3.13.18"
    (
        (real / "bin").mkdir(parents=True),
        (real / "lib/python3.13").mkdir(parents=True),
        (real / "lib/python3.13/os.py").touch(),
    )
    (real / "bin/python3.13").write_text("it is there"), (tmp_path / "python/cpython-3.13").symlink_to(real)
    (
        (tmp_path / "bin").mkdir(),
        (tmp_path / "bin/python").symlink_to(tmp_path / "python/cpython-3.13/bin/python3.13"),
    )
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bin/python"))
    (tmp_path / "work").mkdir()
    assert wall.shell(f"cat {tmp_path}/bin/python", tmp_path / "work").stdout == "it is there"


@bwrap
def test_programs_in_your_home(tmp_path, monkeypatch):
    """A Python and a pi that are in the home folder are there, and nothing else of it."""
    code, home = str(Path(run.lane.__file__).parents[1]), tmp_path / "home"
    package = home / ".nvm/versions/node/v22/lib/node_modules/pi"
    (
        package.mkdir(parents=True),
        (package / "package.json").write_text("{}"),
        (package / "cli.js").write_text("#!/bin/sh\necho pi runs\n"),
        (package / "cli.js").chmod(0o755),
    )
    (
        (home / ".local/bin").mkdir(parents=True),
        (home / ".local/bin/pi").symlink_to(package / "cli.js"),
        (home / ".local/secret").write_text("x"),
        (home / "notes").write_text("x"),
    )
    (
        monkeypatch.setenv("HOME", str(home)),
        monkeypatch.setenv("PATH", f"{home}/.local/bin:{os.environ['PATH']}"),
    )
    wall.check(code, tmp_path / "a")
    assert (
        wall.shell(f"pi; cat {home}/notes {home}/.local/secret 2>/dev/null", tmp_path).stdout == "pi runs\n"
    )
    if not Path(sys.prefix).is_relative_to("/usr"):
        monkeypatch.setenv("HOME", str(Path(sys.prefix).parent))
        wall.check(code, tmp_path / "b")


@bwrap
def test_no_runs_is_no_success(cases):
    Path("my.py").write_text(ONE.replace("@case", "@case(only='lane')"))
    Path("mine").mkdir(), Path("mine/.gitignore").write_text(".env\n")
    with pytest.raises(SystemExit, match="not empty"):
        bench("my.py", "--scripted", "--out", "mine")
    assert Path("mine/.gitignore").read_text() == ".env\n"
    for args in (["--with", "pi"], ["-n", "0"], ["-t", "hgih"], ["--with", ""]):
        with pytest.raises(SystemExit) as e:
            bench("my.py", *args, "--out", "out")
        assert e.value.code and not Path("out").exists(), args


SET = {"repo": "src", "in_a_row": True, "test": "python3 /tests/look.py"}
LOOK = "text = open('words.txt').read()\nn = sum(w in text for w in ('one', 'two', 'three'))\nprint(f'{3 - n} failed, {n} passed in 0.01s')\nraise SystemExit(n < 3)\n"


@bwrap
def test_a_row_of_tasks_where_much_goes_wrong(cases, model, capsys):
    """Each task has its own time; what was done before and after one that fails counts; also a file that git ignores although it has it."""
    Path("set/src").mkdir(parents=True), Path("set/tests").mkdir(), Path("set/tests/look.py").write_text(LOOK)
    (
        git("set/src", "init", "-q"),
        Path("set/src/.gitignore").write_text("words.txt\n"),
        Path("set/src/words.txt").write_text("\n"),
    )
    git("set/src", "add", "."), git("set/src", "add", "-f", "words.txt"), git("set/src", "commit", "-qm", "x")
    base = git("set/src", "rev-parse", "HEAD")
    tasks = [
        {"name": n, "base": base, "ask": f"TASK {n}", "tests": "tests", "seconds": 3 if n == "slow" else 60}
        for n in ("good", "slow", "part", "last")
    ]
    Path("set/tasks.json").write_text(json.dumps({**SET, "tasks": tasks}))
    do = {
        "good": "echo one two three > words.txt; touch .git/index.lock; git init -q empty; mkdir ro; touch ro/f; chmod 555 ro",
        "slow": "echo one two three > words.txt; sleep 100",
        "part": "echo one two > words.txt",
        "last": "echo one two three > words.txt; git add -A; git commit -qm x",
    }

    def step(body):
        m = body["messages"][-1]
        return (
            "Done."
            if m["role"] == "tool"
            else {"python": "%%bash\n" + do[re.findall(r"TASK (\w+)", str(m["content"]))[-1]]}
        )

    model.script["main"] = [step] * 20
    bench("set", "-n", "1", "-t", "high", "--out", "out")
    said, (row,) = capsys.readouterr().out, rows("out")
    assert row["outcome"] == {"good": True, "slow": False, "part": False, "last": True}, (row, said)
    assert (
        row["tests"] == {"good": [3, 3], "slow": [3, 3], "part": [2, 3], "last": [3, 3]}
        and row["status"] == "not done: slow after 3 s"
    )
    assert "0/1" in said and "tasks 2/4" in said


# -- what is said about runs -----------------------------------------------------------------------------------------


def row(case, ok, steps=5, status="done", **more):
    return {
        "id": "x",
        "case": case,
        "with": "lane",
        "model": "p/m",
        "think": "high",
        "seed": 0,
        "status": status,
        "numbers": {**dict.fromkeys(report.NUMBERS, 1), "steps": steps},
        "outcome": {"right": ok},
        "manner": {},
        "why": {} if ok else {"right": "wrong"},
        **more,
    }


def test_chance():
    better = [([0, 0, 0, 1, 0], [1, 1, 1, 1, 1])] * 3
    assert report.chance(better) < 0.01 and "hardly chance" in report.verdict(better)
    assert report.chance([([0, 1, 1, 0], [1, 0, 1, 0])]) == 1 and "could be chance" in report.verdict(
        [([0, 1, 1, 0], [1, 0, 1, 0])]
    )
    assert "too few" in report.verdict([([0, 0], [1, 1])])


def test_compare_says_what_it_leaves_out():
    """A variant that breaks, does not end, or does nine of ten tasks and not two, is not the same."""
    old = [row("a", True) for _ in range(8)]
    lost, slow = (
        [row("a", True, status="broken: 503") for _ in range(2)],
        [row("a", True, status="not done after 6 s") for _ in range(4)],
    )
    assert (
        "left out 0 → 2" in (said := report.compare(("old", old), ("new", old[:4] + lost + slow)))
        and "outcome  8/8 → 4/8: worse" in said
    ), said
    many = lambda n: [
        {
            **row("a", False),
            "outcome": {f"t{i}": i < n for i in range(10)},
            "tests": {f"t{i}": [5 if i < n else 3, 5] for i in range(10)},
        }
        for _ in range(5)
    ]
    said = report.compare(("old", many(2)), ("new", many(9)))
    assert "tasks    10/50 → 45/50: better, hardly chance" in said and "tests    68% → 96%: better" in said, (
        said
    )


def test_compare_does_not_contradict_itself():
    runs = lambda case, n, of, **k: [row(case, i < n, **k) for i in range(of)]
    said = report.compare(
        ("old", runs("easy", 10, 20) + runs("hard", 0, 6)), ("new", runs("easy", 6, 6) + runs("hard", 3, 20))
    )
    assert "outcome  10/26 → 9/26: better" in said, said
    cost = lambda f: [
        {**r, "numbers": {**r["numbers"], "cost": f * c * (1 + i / 10)}}
        for c in (0.001, 0.01, 10)
        for i, r in enumerate(runs(f"c{c}", 5, 5))
    ]
    assert "×0.75: less" in report.compare(("old", cost(1)), ("new", cost(0.75)))


def test_variants_have_names_that_tell_them_apart():
    assert report.short(["../v1/lane", "../v2/lane", "pi", "lane @x/a.txt"]) == {
        "../v1/lane": "v1/lane",
        "../v2/lane": "v2/lane",
        "pi": "pi",
        "lane @x/a.txt": "a.txt",
    }


def test_compare_pairs_what_is_alike():
    old, new = (
        [row("a", i > 3) for i in range(6)] + [row("b", True)],
        [row("a", True) for _ in range(6)] + [row("a", False, status="broken: no answer")],
    )
    said = report.compare(("old", old), ("new", new))
    assert (
        "outcome  2/6 → 6/6: better" in said and "left out 0 → 1" in said
    )  # the broken run says nothing about the model
    pi = [{**r, "with": "pi", "think": "max"} for r in new]
    assert "2/6 → 6/6" in report.compare(
        ("lane", old), ("pi", pi)
    )  # harness and level differ: that is what is compared
    assert "nothing in common" not in report.compare(("a", old), ("b", old)) and "1 left out" in report.line(
        "all", new
    )


def test_what_a_check_can_ask(tmp_path):
    (tmp_path / "a.json").write_text('{"x": [1, 2], "y": true}')
    (tmp_path / "out").symlink_to("/etc/passwd")
    r = Run(
        "main",
        log=[
            Note(0, "user", "go"),
            Call(1, "python", "j = bg(bash, 'make')"),
            Call(2, "python", "j.running"),
            Note(2, "heard", "[shell make finished]"),
            Note(3, "said", "It is 1,234 euros."),
        ],
        steps=3,
    )
    r.folder = tmp_path
    assert (
        not r.differs("a.json", {"x": [1, 2], "y": True})
        and r.differs("a.json", {"x": [1, 3], "y": 1})
        == "a.json['x'][1] is 2, not 3; a.json['y'] is true, not 1"
    )
    assert r.differs("b.txt", "x") == "there is no b.txt" and not r.differs("b.txt", None)
    assert r.text("out") == "" and r.differs("out", "x") == "there is no out"
    assert (
        [c.step for c in r.polls()] == [2]
        and not r.answer_lacks(1234)
        and r.answer_lacks(123)
        and [c.step for c in r.after("go")] == [1, 2]
    )
    assert Run.load(json.loads(json.dumps(r.dump()))) == r


def test_logs_of_lane_and_pi(tmp_path):
    write = lambda name, *rows: (
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True),
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows)),
    )
    call = lambda id, code: {"id": id, "name": "python", "arguments": json.dumps({"code": code})}
    write(
        "s/main/messages.jsonl",
        {"role": "system", "content": "You are"},
        {"role": "user", "content": "go", "said": True},
        {"role": "assistant", "content": "", "tool_calls": [call("1", "a = agent('x')")]},
        {
            "role": "tool",
            "tool_call_id": "1",
            "name": "python",
            "content": "  cell:1 in <module>: a\nNameError: no",
        },
        {"role": "user", "content": "[agent bob done]\nyes", "said": False},
        {"role": "assistant", "content": "Done."},
    )
    write(
        "s/main/blocks.jsonl",
        {
            "id": "m-1",
            "kind": "tool",
            "args": {"code": "a = agent('x')"},
            "output": "  cell:1 in <module>: a\nNameError: no",
            "time": 10,
            "seconds": 2.5,
            "state": "done",
        },
        {"id": "m-2", "kind": "agent", "name": "bob", "task": "x", "time": 11},
    )
    write(
        "s/bob/messages.jsonl",
        {"role": "user", "content": "x", "said": False},
        {"role": "assistant", "content": "yes"},
    )
    (r,) = lane_runs(tmp_path / "s")
    assert [(type(x).__name__, getattr(x, "kind", "")) for x in r.log] == [
        ("Note", "user"),
        ("Call", ""),
        ("Note", "heard"),
        ("Note", "said"),
    ]
    assert (
        r.calls[0].error == "NameError: no"
        and r.calls[0].seconds == 2.5
        and [a.answer for a in r.agents] == ["yes"]
        and r.agents[0].task == "x"
    )
    said = dict(usage.count(usage.every([r])))
    assert (
        said["sessions"] == "2, 3 steps, 1 calls"
        and said["functions of lane"] == "agent 1"
        and "NameError 1" in said["went wrong"]
    )
    write(
        "pi.jsonl",
        {"type": "session"},
        {
            "type": "message",
            "message": {"role": "user", "content": [{"type": "text", "text": "go"}], "timestamp": 1000},
        },
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "toolCall", "id": "1", "name": "bash", "arguments": {"command": "ls | wc -l"}}
                ],
                "timestamp": 2000,
            },
        },
        {
            "type": "message",
            "message": {
                "role": "toolResult",
                "toolCallId": "1",
                "content": [{"type": "text", "text": "3"}],
                "timestamp": 4000,
            },
        },
    )
    p = pi_run(tmp_path / "pi.jsonl")
    assert (
        (p.calls[0].code, p.calls[0].output, p.calls[0].seconds) == ("ls | wc -l", "3", 2.0)
        and usage.programs(p.calls[0]) == ["ls", "wc"]
        and usage.repeats(["a b " * 20, "a b " * 21]) == (1, 84)
    )


def test_settings_of_a_variant():
    h = harness("lane maxAgents=4 sandbox=closed 'python=[\"a\"]'", None)
    assert dict(map(setting, h.options)) == {"maxAgents": 4, "sandbox": "closed", "python": ["a"]}
    assert type(h)(h.words, h.code).options == h.options  # as cases/speed.py does it


def test_nothing_of_it_is_loaded_by_lane(tmp_path):
    code = "import sys, lane.cli, lane.embed, lane.core.supervisor; print([m for m in sys.modules if m.startswith('lane.bench')])"
    assert (
        subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(Path(run.lane.__file__).parents[1])},
        ).stdout
        == "[]\n"
    )
