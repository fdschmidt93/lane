"""Changing files: first the ways in which somebody's work could be lost, then edit() and write()."""

import fcntl
import os
import subprocess
import time

import pytest

OLD, THEIRS = "ann\nbob\ncid\n", "ann\nbob\ncid\ndora\n"


@pytest.fixture
def s(lane, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return lane()


def put(path, text):
    """Somebody else writes a file while no cell runs."""
    time.sleep(0.05)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    time.sleep(0.05)
    return path


# -- an old copy must not overwrite what somebody else has changed ------------------------------------------------------

READS = {
    "open": "text = open('f.txt').read()",
    "path": "from pathlib import Path; text = Path('f.txt').read_text()",
    "bytes": "text = open('f.txt', 'rb').read().decode()",
    "lines": "text = ''.join(list(open('f.txt')))",
    "cat": "text = bash('cat f.txt') + '\\n'",
    "cat with a value": "text = bash('cat \"$1\"', 'f.txt') + '\\n'",
    "%%bash cat": "%%bash\ncat f.txt",
    "%%bash sed": "%%bash\nsed -n 1,40p f.txt | head",
    "%%bash cd": "%%bash\ncd sub && cat ../f.txt",
    "quotes": "%%bash\nsed -n '/ann/,/cid/{p;}' f.txt",
    "rg": "%%bash\ngrep -n '' f.txt",
    "loop": "%%bash\nfor f in *.txt; do (cat $f); done",
    "script": "%%bash\npython3 - <<'E'\nprint(open('f.txt').read())\nE",
}
WRITES = {
    "open": "open('f.txt', 'w').write(new)",
    "with": "with open('f.txt', 'w') as f:\n    f.write(new)",
    "path": "from pathlib import Path; Path('f.txt').write_text(new)",
    "absolute": "import os; open(os.path.abspath('f.txt'), 'w').write(new)",
    "replace": "import os; open('f.tmp', 'w').write(new); os.replace('f.tmp', 'f.txt')",
    "copy": "import shutil; open('f.tmp', 'w').write(new); shutil.copy('f.tmp', 'f.txt')",
    "write()": "write('f.txt', new)",
    "lines": "write('f.txt:1-3', new)",
}


@pytest.mark.parametrize("read", READS)
def test_a_text_read_before_is_not_written_over_a_newer_one(s, tmp_path, read):
    put(tmp_path / "f.txt", OLD), (tmp_path / "sub").mkdir()
    s.py(READS[read])
    put(tmp_path / "f.txt", THEIRS)
    out = s.py("open('f.txt', 'w').write('ann\\nBOB\\ncid\\n')")
    assert (
        "FileChanged: f.txt was changed by somebody else (or a job of yours) after you had read it" in out
        and "+dora" in out
    )
    assert (tmp_path / "f.txt").read_text() == THEIRS
    s.py("text = open('f.txt').read(); open('f.txt', 'w').write(text.replace('bob', 'BOB'))")
    assert (tmp_path / "f.txt").read_text() == THEIRS.replace("bob", "BOB")


@pytest.mark.parametrize(
    "command, seen",
    [
        ("cat f.txt", True),
        ("awk 1 f.txt", True),
        ("git diff --no-index /dev/null f.txt", True),
        ("grep -rn . --include=*.txt", True),
        ("head -2 f.txt", False),
        ("wc -l f.txt", False),
        ("sed -i s/ann/ANN/ f.txt", False),
        ("cat f.txt > /dev/null", False),
    ],
)
def test_a_command_reads_a_change_if_it_prints_it(s, tmp_path, command, seen):
    put(tmp_path / "f.txt", OLD), s.py("text = open('f.txt').read()"), put(tmp_path / "f.txt", THEIRS)
    s.run("bash", command)
    assert ("FileChanged" in s.py("open('f.txt', 'w').write('mine')")) != seen


def test_a_change_during_an_own_command_is_told_when_it_is_lost(s, tmp_path):
    """It may be the work of that command, so writing is not refused."""
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    s.wire.send("python", text="x = bash('sleep 0.6')", quiet=True)
    time.sleep(0.3), put(f, THEIRS), time.sleep(0.5)
    out = s.py("write('f.txt', text)")
    assert (
        "took back a change that somebody else (or a job of yours) had made:\n-dora" in out
        and f.read_text() == OLD
    )
    s.py("x = bash('echo dora >> f.txt')")
    assert (
        "took back" not in s.py("edit('f.txt', 'dora\\n', '')") and f.read_text() == OLD
    )  # it knows what it takes out
    s.py("x = bash('echo dora >> f.txt')"), s.py("text = open('f.txt').read()")
    assert "took back" not in s.py("write('f.txt', text.replace('dora\\n', ''))")


def test_a_change_of_another_agent_during_an_own_command_is_refused(s, lane, tmp_path):
    """That agent has noted that it was its work."""
    f, other = put(tmp_path / "f.txt", OLD), lane(id="kid")
    for n, change in enumerate(
        ("edit('f.txt', 'cid\\n', 'cid\\ndora\\n')", "x = open('f.txt', 'a').write('emil\\n')")
    ):
        s.py("text = open('f.txt').read()")
        s.wire.send("python", text="x = bash('sleep 0.6')", quiet=True)
        time.sleep(0.2), other.py(change), time.sleep(0.6)
        assert (
            "FileChanged" in s.py("write('f.txt', text)")
            and f.read_text() == OLD + "dora\nemil\n"[: 5 * (n + 1)]
        )


def test_a_change_while_a_long_job_ran_is_refused(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py(
        "text = open('f.txt').read(); j = bg(bash, 'sleep 0.5'); j.started -= 60"
    )  # as if it ran a minute, in which the user works on the file
    put(f, THEIRS), time.sleep(0.6)
    out = s.py("open('f.txt', 'w').write(text)")
    assert (
        "FileChanged: f.txt was changed by somebody else (or a job of yours)" in out
        and f.read_text() == THEIRS
    )


def test_what_was_read_is_known_after_a_restart(lane, tmp_path):
    for name in ("same", "own", "f", "lines", "both"):
        put(tmp_path / f"{name}.txt", OLD)
    s = lane()
    s.py(
        "text = open('f.txt').read(); open('same.txt').read(); open('own.txt').read(); bash('cat lines.txt')"
    )
    (
        s.py("text = open('both.txt').read()"),
        put(tmp_path / "both.txt", THEIRS),
    )  # theirs, which it has not read, and then its own
    s.py("x = bash('sed -i s/ann/ANN/ own.txt both.txt')"), s.py("1")
    with open(s.dir / "known.jsonl", "a") as f:
        f.write('["half a li')
    s.py("open('late.txt', 'w').write('mine')")
    (s.dir / "messages.jsonl").write_text('{"role": "system", "content": "x"}\n'), s.close()
    (
        put(tmp_path / "f.txt", THEIRS),
        put(tmp_path / "late.txt", THEIRS),
        put(tmp_path / "lines.txt", "zoe\n" + OLD),
    )
    s = lane()
    out = s.py("open('f.txt', 'w').write('mine')")
    assert (
        "FileChanged: f.txt was changed" in out
        and "not known" in out
        and (tmp_path / "f.txt").read_text() == THEIRS
    )
    assert "is not what you have read" in s.py("write('lines.txt:2', 'BOB')") and "FileChanged" in s.py(
        "open('both.txt', 'w').write('mine')"
    )
    assert "FileChanged" in s.py(
        "open('late.txt', 'w').write('mine')"
    )  # also what came after a line that was cut off
    s.py("open('same.txt', 'w').write('mine'); open('own.txt', 'w').write('mine')")
    assert (tmp_path / "same.txt").read_text() == (tmp_path / "own.txt").read_text() == "mine"
    s.py("print(open('f.txt').read())"), s.py("open('f.txt', 'w').write('mine')")
    assert (tmp_path / "f.txt").read_text() == "mine"


def test_agents_that_save_at_the_same_moment(s, tmp_path):
    put(tmp_path / "f.txt", "".join(f"{i}: 0\n" for i in range(6)))
    out = s.py(
        """from concurrent.futures import ThreadPoolExecutor
from lane.live.versions import FileChanged
def work(i):
    n = 0
    while n < 30:
        edit("f.txt", f"{i}: {n}\\n", f"{i}: {n + 1}\\n")  # its text is still there once, so it is no matter what others did
        n += 1
with ThreadPoolExecutor(6) as p: x = list(p.map(work, range(6)))""",
        30,
    )
    assert "Error" not in out and (tmp_path / "f.txt").read_text() == "".join(f"{i}: 30\n" for i in range(6))
    out = s.py(
        """def first(i):  # files that nobody has made yet
    made = 0
    for n in range(20):
        try: write(f"n{n}.md", f"{i}\\n" * 3)
        except FileChanged: continue
        made += 1
    return made
with ThreadPoolExecutor(6) as p: x = list(p.map(first, range(6)))""",
        30,
    )
    texts = [(tmp_path / f"n{n}.md").read_text().split() for n in range(20)]
    assert "Error" not in out and all(len(x) == 3 and len({*x}) == 1 for x in texts), texts
    with open(tmp_path / "f.txt") as f:  # a lock of another program does not stop it
        fcntl.flock(f, fcntl.LOCK_EX)
        assert "+1: 0: x" in s.py("edit('f.txt', '0: 30', '0: x')")


@pytest.mark.parametrize("how", WRITES)
def test_every_way_to_write_in_python_is_covered(s, tmp_path, how):
    put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read(); new = text.replace('bob', 'BOB')")
    put(tmp_path / "f.txt", "zoe\n" + THEIRS)
    assert "FileChanged" in s.py(WRITES[how])
    assert (tmp_path / "f.txt").read_text() == "zoe\n" + THEIRS
    s.py("new = open('f.txt').read().replace('bob', 'BOB')")
    assert "FileChanged" not in s.py(WRITES[how]) and "BOB" in (tmp_path / "f.txt").read_text()


def test_a_change_of_the_same_size_is_seen(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    when = f.stat()
    put(f, OLD.replace("cid", "kim"))
    os.utime(f, ns=(when.st_atime_ns, when.st_mtime_ns))
    assert "FileChanged" in s.py("open('f.txt', 'w').write(text)") and "kim" in f.read_text()


def test_what_this_session_wrote_itself_counts_as_read(s, tmp_path):
    f = tmp_path / "f.txt"
    s.py("open('f.txt', 'w').write('one\\n')"), s.py("open('f.txt', 'w').write('two\\n')")
    assert f.read_text() == "two\n"
    put(f, "two\ntheirs\n")
    assert "+theirs" in s.py("open('f.txt', 'w').write('three\\n')") and "theirs" in f.read_text()


def test_what_a_script_wrote_counts_as_read(s, tmp_path):
    s.run("bash", "cat > f.txt <<'E'\none\n\ntwo\nE")
    put(tmp_path / "f.txt", "one\n\ntwo\ntheirs\n")
    assert "+theirs" in s.py("write('f.txt', 'mine')") and "theirs" in (tmp_path / "f.txt").read_text()


def test_a_change_while_a_cell_waits_for_an_agent_is_not_its_own(lane, tmp_path):
    """If it waits for more than a moment, as here for a minute."""
    f = put(tmp_path / "f.txt", OLD)
    s = lane()
    s.handlers["spawn"] = lambda m: {"name": m["name"], "tags": []}
    s.wire.send(
        "python",
        text="from lane.live import cells; cells.owner().started -= 60; text = open('f.txt').read(); a = agent('t', name='a').wait(); open('f.txt', 'w').write('mine\\n')",
        quiet=True,
    )
    time.sleep(0.6)
    put(f, THEIRS)
    s.wire.send("agent", name="a", status="done", report="ok")
    s.wait_for(
        lambda: any(
            b["kind"] == "tool" and "FileChanged: f.txt was changed" in b.get("output", "")
            for b in s.blocks.values()
        )
    )
    assert f.read_text() == THEIRS


def test_a_range_of_lines_is_the_one_that_was_read(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("print(open('f.txt').read())")
    put(f, "zoe\n" + OLD)  # line 2 is another one now
    assert "is not what you have read" in s.py("write('f.txt:2', 'BOB')") and f.read_text() == "zoe\n" + OLD
    put(f, OLD), s.py("print(open('f.txt').read())"), put(f, THEIRS)  # the change is elsewhere
    s.py("write('f.txt:2', 'BOB')")
    assert f.read_text() == THEIRS.replace("bob", "BOB")


def test_line_numbers_after_an_own_command(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()"), s.py("x = bash('sed -i 1i\\\\zoe f.txt')")
    assert "+zoe" in s.py("write('f.txt:2', 'BOB')") and f.read_text() == "zoe\n" + OLD


def test_line_numbers_do_not_shift_within_a_cell(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    out = s.py("print(open('f.txt').read()); write('f.txt:1', 'x\\ny\\nz'); write('f.txt:2', 'BOB')")
    assert "is not what you have read" in out and f.read_text() == "x\ny\nz\nbob\ncid\n"


@pytest.mark.parametrize(
    "change",
    [
        "edit('f.txt:1', 'ann', 'ann\\nnew')",
        "p.write_text('new\\n' + p.read_text())",
        "x = bash('sed -i 1d f.txt')",
    ],
)
def test_line_numbers_of_a_text_read_before_own_changes(s, tmp_path, change):
    f = put(tmp_path / "f.txt", OLD * 3)
    s.py("from pathlib import Path; p = Path('f.txt'); print(p.read_text())"), s.py(change)
    now = f.read_text()
    assert "is not what you have read" in s.py("write('f.txt:5', 'BOB')") and f.read_text() == now
    s.py("print(p.read_text())"), s.py("write('f.txt:5', 'BOB')")
    assert f.read_text().split("\n")[4] == "BOB"


def test_line_numbers_that_own_changes_leave_as_they_were(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD * 3)
    (
        s.py("print(open('f.txt').read())"),
        s.py("edit('f.txt:1-2', [('ann', 'ANN'), ('bob', 'BOB')])"),
        s.py("edit('f.txt:9', 'cid', 'cid\\nnew')"),
    )
    s.py("write('f.txt:2-3', 'x')")
    assert f.read_text() == "ANN\nx\n" + OLD * 2 + "new\n"


def test_who_writes_lines_hears_of_changes_elsewhere(s, tmp_path):
    (
        put(tmp_path / "a.md", "# A\n\n1\n\n# B\n\n2\n"),
        s.py("text = open('a.md').read()"),
        put(tmp_path / "a.md", "# A\n\n1\n\n# B\n\n3\n"),
    )
    out = s.py("write('a.md:3', 'x')")
    assert "+3: x" in out and "also changed by somebody else" in out and "+3" in out.split("somebody else")[1]


def test_a_relative_path_counts_from_the_folder_that_python_is_in(s, tmp_path):
    for name in ("f.txt", "sub/f.txt", "sub/g.txt"):
        put(tmp_path / name, OLD)
    s.py("import os; text = open('f.txt').read(); os.chdir('sub'); text = open('g.txt').read()")
    put(tmp_path / "f.txt", THEIRS), put(tmp_path / "sub/g.txt", THEIRS)
    s.py("open('f.txt', 'w').write('mine')")
    assert (
        "FileChanged: sub/g.txt" in s.py("open('g.txt', 'w').write('mine')")
        and (tmp_path / "sub/f.txt").read_text() == "mine"
    )


def test_without_git_it_is_refused_too(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("import os; text = open('f.txt').read(); os.environ['PATH'] = '/nowhere'"), put(f, THEIRS)
    assert "FileChanged" in s.py("open('f.txt', 'w').write('mine')") and f.read_text() == THEIRS


def test_edit_finds_its_text_in_the_newer_file(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("print(open('f.txt').read())")
    put(f, THEIRS)
    out = s.py("edit('f.txt', 'bob', 'BOB')")
    assert f.read_text() == THEIRS.replace("bob", "BOB") and "+dora" in out  # and it hears of the change
    put(f, "ann\nrob\n")
    out = s.py("edit('f.txt', 'BOB', 'x')")
    assert "not in f.txt" in out and "also changed by somebody else" in out and f.read_text() == "ann\nrob\n"


def test_a_file_is_not_emptied_by_reading_it_too_late(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    out = s.py("open('f.txt', 'w').write(open('f.txt').read().replace('bob', 'BOB'))")
    assert "Read it first" in out and "has its text again" in out and f.read_text() == OLD
    s.py(
        "from pathlib import Path\nwith Path('f.txt').open('w') as f:\n    f.write(Path('f.txt').read_text())"
    )
    assert f.read_text() == OLD


def test_a_cell_that_fails_after_opening_leaves_the_old_text(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    out = s.py("with open('f.txt', 'w') as f:\n    f.write(1 / 0)")
    assert "ZeroDivisionError" in out and "f.txt has its text again" in out and f.read_text() == OLD


def test_a_file_that_a_job_writes_is_not_put_back(s, tmp_path):
    """Path.open() is the same line for all, and an empty file of a job is not what a failing cell has left."""
    f, job = (
        put(tmp_path / "log.txt", OLD),
        "from pathlib import Path\nimport threading\ngo, empty = threading.Event(), threading.Event()\n",
    )
    s.py(
        f"{job}def write():\n    with Path('log.txt').open('w') as f:\n        empty.set(), go.wait(20), f.write('new\\n')\nj = bg(write); empty.wait(20)"
    )
    assert "FileEmptied" not in s.py("Path('log.txt').read_text()")
    s.py("go.set(); j.wait()")
    assert f.read_text() == "new\n"
    out = s.py(
        f"{job}def anew():\n    open('log.txt', 'w').close(); empty.set(), go.wait(20); open('log.txt', 'a').write('newer\\n')\nj = bg(anew); empty.wait(20); 1 / 0"
    )
    assert "ZeroDivisionError" in out and "text again" not in out
    s.py("go.set(); j.wait()")
    assert f.read_text() == "newer\n"


def test_a_change_that_was_read_and_then_taken_back_is_reported(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    put(f, THEIRS)
    s.py("print(open('f.txt').read())")
    out = s.py("open('f.txt', 'w').write(text)")  # it had been shown, so this may be meant
    assert (
        "this took back a change that somebody else (or a job of yours) had made" in out
        and "-dora" in out
        and f.read_text() == OLD
    )


@pytest.mark.parametrize("long", [False, True])
def test_a_change_after_an_own_open_in_the_same_cell(s, tmp_path, long):
    """The cell writes the file and goes on with something else; meanwhile the user saves."""
    f = put(tmp_path / "f.txt", OLD)
    s.py("import time; text = open('f.txt').read()")
    minute = (
        "from lane.live import cells; cells.owner().started -= 60\n" if long else ""
    )  # as if it ran a minute
    s.wire.send(
        "python", text=f"{minute}open('f.txt', 'w').write(text + 'mine\\n')\ntime.sleep(0.8)", quiet=True
    )
    time.sleep(0.4), put(f, "USER\n" + OLD + "mine\n"), time.sleep(0.6)
    out = s.py("open('f.txt', 'w').write(text + 'mine 2\\n')")
    assert (
        ("FileChanged" in out and "+USER" in out and "USER" in f.read_text())
        if long
        else ("took back" in out and "-USER" in out)
    )


def test_a_function_of_the_loop_that_writes(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py(
        "n = 0\ndef save():\n    global n; n += 1; open('f.txt', 'w').write(f'{n}\\n')\nloop.timer(0.05, save); loop.timer(0.2, save); loop.timer(0.8, save)"
    )
    time.sleep(0.5), put(f, "USER\n"), time.sleep(0.5)
    assert s.py("n") == "3" and f.read_text() == "USER\n" and "FileChanged" in s.py("loop.failed")
    (
        s.py("def one(): open('f.txt', 'w').write(open('f.txt').read() + 'x')\nloop.timer(0, one)"),
        time.sleep(0.2),
    )
    assert f.read_text() == "USER\n"  # not emptied


def test_a_cell_that_writes_a_file_again_and_again(s, tmp_path):
    """Lane looks at it from another thread, and must not take the cell's own text for that of somebody else."""
    s.py("from concurrent.futures import ThreadPoolExecutor; import os, time")
    out = s.py(
        """from lane.live import cells; cells.owner().started -= 60
def work(i):
    n, end = 0, time.time() + 1.5
    while time.time() < end:
        n += 1
        with open(f'm{i % 3}{i}.txt', 'w') as f:
            f.write(f'{n}'); f.flush(); f.write('x' * n)
        if i % 2:
            open('tmp%d' % i, 'w').write(str(n)); os.replace('tmp%d' % i, f'm{i % 3}{i}.txt')
    return n > 100
with ThreadPoolExecutor(4) as p: print(all(p.map(work, range(4))))""",
        20,
    )
    assert out == "True"


@pytest.mark.parametrize(
    "command, seen", [("grep -n def m.py", False), ("cat m.py", True), ("git diff m.py", True)]
)
@pytest.mark.parametrize("change", ["moved", "taken out"])
def test_lines_that_were_moved_or_taken_out_are_not_read_by_a_grep(s, tmp_path, command, seen, change):
    a, b = "def a():\n    return 1\n\n\n", "def b():\n    return 2\n\n\n"
    f = put(tmp_path / "m.py", a + b)
    subprocess.run(["git", "add", "m.py"], cwd=tmp_path, check=True)
    s.py("text = open('m.py').read()"), put(f, b + a if change == "moved" else b)
    s.run("bash", command)
    out = s.py("open('m.py', 'w').write(text)")
    assert "took back" in out if seen else "FileChanged" in out


@pytest.mark.parametrize(
    "cell", ["for a in ['bob']:\n    edit('f.txt', a, 'BOB')", "x = edit('f.txt', 'bob', 'BOB')"]
)
def test_the_change_of_somebody_else_is_shown_even_if_the_result_is_not(s, tmp_path, cell):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()"), put(f, THEIRS)
    assert "also changed by somebody else" in (out := s.py(cell)) and "+dora" in out


def test_changed_lines_that_look_like_the_head_of_a_difference(s, tmp_path):
    f = put(tmp_path / "f.sql", "-- old\nselect 1\n")
    s.py("open('f.sql').read()"), put(f, "select 1\n++i;\n")
    out = s.py("open('f.sql', 'w').write('mine')")
    assert "\n--- old\n" in out and "\n+++i;\n" in out and "\n--- \n" not in out


def test_a_change_that_edit_has_shown_is_told_when_it_is_lost(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()"), put(f, OLD + "".join(f"user {i}\n" for i in range(200)))
    assert "181 more lines" in s.py("edit('f.txt', 'bob', 'BOB')")
    assert "somebody else" not in s.py("edit('f.txt', 'BOB', 'Bob')")  # that is said once
    assert "took back a change" in s.py("open('f.txt', 'w').write(text)")


def test_whose_change_it_was(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()"), put(f, THEIRS), s.py("text = open('f.txt').read()")
    s.py("x = bash('echo own >> f.txt')")
    assert "somebody else (or a job of yours) had made:\n-own" in s.py("open('f.txt', 'w').write(text)")
    s.py("def tidy():\n    bash('sleep 0.3; sed -i s/bob/BOB/ f.txt')\nj = bg(tidy)")
    time.sleep(0.6)
    assert "BOB" in f.read_text() and "FileChanged" not in s.py("open('f.txt', 'w').write('mine')")
    out = s.py("""import time; from lane.live import cells; cells.owner().started -= 60
for i in range(3):
    open('f.txt', 'w').write(f'bob {i}'); time.sleep(0.1); x = bash("sed -i s/bob/BOB/ f.txt")""")
    assert "FileChanged" not in out and f.read_text() == "BOB 2", out


# -- honest writes are never refused --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cell",
    [
        "open('f.txt', 'a').write('eve\\n')",  # appending keeps what is there
        "with open('f.txt', 'r+') as f:\n    f.seek(0, 2); f.write('eve\\n')",
    ],
)
def test_adding_to_a_changed_file(s, tmp_path, cell):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    put(f, THEIRS)
    s.py(cell)
    assert f.read_text() == THEIRS + "eve\n"
    if "'a'" in cell:  # what is above that is still unread
        assert "FileChanged" in s.py("open('f.txt', 'w').write(text)") and f.read_text() == THEIRS + "eve\n"


@pytest.mark.parametrize(
    "command",
    [
        "%%bash\nsed -i s/bob/BOB/ f.txt",
        "x = bash('sed -i s/bob/BOB/ f.txt')",
        "%%bash\ngit checkout -q f.txt",
        "import subprocess; x = subprocess.run(['sed', '-i', 's/bob/BOB/', 'f.txt'])",
        "x = bg(bash, 'sleep 0.2; sed -i s/bob/BOB/ f.txt').wait()",
    ],
)
def test_what_its_own_commands_changed(s, tmp_path, command):
    put(tmp_path / "f.txt", "committed\n")
    subprocess.run(
        "git add f.txt; git -c user.name=t -c user.email=t@t commit -qm x",
        shell=True,
        cwd=tmp_path,
        check=True,
    )
    put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    s.py(command)
    assert (tmp_path / "f.txt").read_text() != OLD
    assert "FileChanged" not in s.py("open('f.txt', 'w').write('mine\\n')")
    assert (tmp_path / "f.txt").read_text() == "mine\n"


def test_files_it_never_read_or_that_do_not_count(s, tmp_path):
    put(tmp_path / ".gitignore", "*.log\nbuild/\n")
    for name in ("new.txt", "run.log", "build/out.js"):
        put(tmp_path / name, OLD)
    put(tmp_path / "blob", b"\0\1\2")
    s.py("a = [open(x, 'rb').read() for x in ('run.log', 'build/out.js', 'blob')]")
    for name in ("run.log", "build/out.js", "blob", "new.txt"):
        put(tmp_path / name, "newer\n")
        s.py(f"open({name!r}, 'w').write('mine')")
        assert (tmp_path / name).read_text() == "mine", name


def test_files_outside_the_project(lane, tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    s = lane(root=root, tmp=root)
    f = put(tmp_path / "f.txt", OLD)
    s.py(f"text = open({str(f)!r}).read()")
    put(f, THEIRS)
    s.py(f"open({str(f)!r}, 'w').write('mine')")
    assert f.read_text() == "mine"


def test_the_same_text_again_is_no_change(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    put(f, THEIRS), put(f, OLD), os.utime(f)
    s.py("open('f.txt', 'w').write('mine')")
    assert f.read_text() == "mine"


def test_threads_write_many_files(s, tmp_path):
    out = s.py(
        "from concurrent.futures import ThreadPoolExecutor\ndef f(i):\n    open(f'n{i}.txt', 'w').write(str(i)); return open(f'n{i}.txt').read()\nwith ThreadPoolExecutor(8) as p: print(list(p.map(f, range(200))) == [str(i) for i in range(200)])"
    )
    assert out == "True"


# -- edit ----------------------------------------------------------------------------------------------------------------

CODE = '''import os


class Client:
    """Talks to it."""

    @property
    def url(self):
        return "x"

    def load(self):
        timeout = 30
        return timeout


def load():
    timeout = 30
    return timeout
'''


def test_edit_shows_the_changed_lines(s, tmp_path):
    f = put(tmp_path / "a.py", CODE)
    assert (
        s.py("edit('a.py', 'import os', 'import os\\nimport re')")
        == "a.py: changed\n 1: import os\n+2: import re\n 3: "
    )
    assert f.read_text() == CODE.replace("import os", "import os\nimport re")
    assert [b for b in s.blocks.values() if b["kind"] == "diff"][-1]["diff"].count("+import re") == 1


@pytest.mark.parametrize("text", ["hello", "hello\n", "# T\n\none\n\ntwo", "\nx\n"])
def test_all_lines_of_a_new_file_are_new(s, text):
    """And all of a file that is emptied have gone, whether or not the last one ends with a newline."""
    s.py(f"write('new.txt', {text!r})")
    s.py("write('new.txt', '')")
    came, went = (b["diff"].split("\n")[2:] for b in s.blocks.values() if b["kind"] == "diff")
    lines = text.splitlines()
    assert came == [f"@@ -1,0 +1,{len(lines)} @@", *(f"+{x}" for x in lines)] and went == [
        f"@@ -1,{len(lines)} +1,0 @@",
        *(f"-{x}" for x in lines),
    ]


def test_edit_all_or_none(s, tmp_path):
    f = put(tmp_path / "a.py", CODE)
    out = s.py(
        "edit('a.py', [('import os', 'import re'), ('nowhere', 'x'), ('timeout = 30', 'timeout = 60')])"
    )
    assert (
        "change 2: the old text is not in a.py" in out
        and "change 3: the old text is 2 times in a.py: line 12, line 17" in out
    )
    assert "Nothing was changed" in out and f.read_text() == CODE
    out = s.py("edit('a.py', [('import os', 'import re'), ('return \"x\"', 'return \"y\"')])")
    assert "2 changes" in out and "+1: import re" in out and '+9:         return "y"' in out
    assert f.read_text() == CODE.replace("import os", "import re").replace('"x"', '"y"')


def test_each_change_is_looked_for_in_the_original(s, tmp_path):
    f = put(tmp_path / "f.txt", "a b\n")
    s.py("edit('f.txt', [('a', 'b'), ('b', 'a')])")
    assert f.read_text() == "b a\n"
    assert "overlap" in s.py("edit('f.txt', [('b a', 'x'), ('a', 'y')])") and f.read_text() == "b a\n"


def test_edit_in_some_lines(s, tmp_path):
    f = put(tmp_path / "a.py", CODE)
    s.py("edit('a.py:10-14', '30', '60')")
    assert f.read_text() == CODE.replace("timeout = 30", "timeout = 60", 1)
    s.py("edit('a.py:15-18', '30', '90')")
    assert f.read_text().endswith("timeout = 90\n    return timeout\n")
    s.py("import re; edit('a.py', re.compile('return timeout'), 'return 1')")
    assert f.read_text().count("return 1") == 2


def test_every_match_of_a_pattern_changes(s, tmp_path):
    f = put(tmp_path / "a.py", "x = load_all(a)\ny = load_all(b)\nz = load(c)  # load_all(d)\n")
    s.py(
        r"import re; edit('a.py', re.compile(r'^(\w) = load_all\((\w)\)', re.M), r'\1 = load(\2, every=True)')"
    )
    assert f.read_text() == "x = load(a, every=True)\ny = load(b, every=True)\nz = load(c)  # load_all(d)\n"
    before = f.read_text()
    out = s.py("edit('a.py', [('load(c)', 'load(e)'), (re.compile('nowhere'), 'x')])")
    assert "matches 'nowhere'" in out and "Nothing was changed" in out and f.read_text() == before
    s.py("edit('a.py', [('load(c)', 'load(e)'), (re.compile('every=True'), 'every=1')])")
    assert f.read_text() == "x = load(a, every=1)\ny = load(b, every=1)\nz = load(e)  # load_all(d)\n"
    s.py("edit('a.py:2', re.compile('every=1'), 'n=2')")
    assert f.read_text().count("n=2") == 1 and "load(b, n=2)" in f.read_text()
    assert (
        "load.(e)" not in s.py("edit('a.py', 'load.e.', 'gone')").split("Nothing")[1]
        and "gone" not in f.read_text()
    )  # a text is no pattern


def test_a_text_that_overlaps_itself_is_there_twice(s, tmp_path):
    f = put(tmp_path / "f.txt", "x\nx\nx\n")
    assert (
        "is 2 times in f.txt: line 1, line 2" in s.py("edit('f.txt', 'x\\nx\\n', 'y\\n')")
        and f.read_text() == "x\nx\nx\n"
    )


def test_edit_says_what_is_close(s, tmp_path):
    put(tmp_path / "a.py", CODE)
    out = s.py("edit('a.py', '    def load(self):\\n        timeout = 31\\n', 'x')")
    assert "closest is line 11, and line 12 differs" in out and "30" in out and "31" in out
    put(tmp_path / "end.txt", "a\nb")
    assert "line 3 differs:\n  file: 'has ended'" in s.py("edit('end.txt', 'b\\n', 'c')")
    assert "line 2 differs:\n  file: 'b'\n  old:  ''" in s.py("edit('end.txt', 'a\\n\\nb', 'c')")
    put(tmp_path / "long.txt", "w " * 200 + "end\n")
    assert "w end'" in s.py(
        "edit('long.txt', 'w ' * 200 + 'and', 'x')"
    )  # the place where it differs, not the first 200 characters
    assert "there is no b.py; beside it: a.py" in s.py("edit('b.py', 'a', 'b')")
    assert "kit.py" not in out and "files.py" not in out  # only its own line is shown


@pytest.mark.parametrize(
    "call",
    [
        "edit('f.txt', oldText='bob', newText='BOB')",
        "edit(file_path='f.txt', old_string='bob', new_string='BOB')",
        "edit('f.txt', [{'oldText': 'bob', 'newText': 'BOB'}])",
        "edit(path='f.txt', edits=[{'oldText': 'bob', 'newText': 'BOB'}])",
        "write('f.txt', content=open('f.txt').read().replace('bob', 'BOB'))",
    ],
)
def test_the_names_that_models_know_from_elsewhere(s, tmp_path, call):
    f = put(tmp_path / "f.txt", OLD)
    s.py(call)
    assert f.read_text() == OLD.replace("bob", "BOB")


def test_what_a_file_is_like_stays(s, tmp_path):
    f = put(tmp_path / "dos.txt", b"\xef\xbb\xbfa\r\nb\r\n")
    f.chmod(0o755), os.utime(f, (1, 1))
    (tmp_path / "link.txt").symlink_to("dos.txt")
    s.py("edit('link.txt', 'a\\nb', 'a\\nc')")
    assert (
        f.read_bytes() == b"\xef\xbb\xbfa\r\nc\r\n"
        and f.stat().st_mode & 0o777 == 0o755
        and (tmp_path / "link.txt").is_symlink()
    )
    assert time.time() - f.stat().st_mtime < 60
    s.py("write('link.txt', 'x\\ny')")
    assert f.read_bytes() == b"\xef\xbb\xbfx\r\ny\r\n" and (tmp_path / "link.txt").is_symlink()
    mixed = put(tmp_path / "mixed.txt", b"a\r\nb\nc\n")
    s.py("edit('mixed.txt', 'b', 'B')")
    assert mixed.read_bytes() == b"a\r\nB\nc\n"
    put(tmp_path / "hard.txt", "a\n"), os.link(tmp_path / "hard.txt", tmp_path / "other.txt")
    s.py("edit('hard.txt', 'a', 'b')")
    assert (tmp_path / "other.txt").read_text() == "b\n"
    latin = put(tmp_path / "latin.txt", b"caf\xe9\n")
    assert "not UTF-8" in s.py("edit('latin.txt', 'c', 'k')") and latin.read_bytes() == b"caf\xe9\n"
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".") and x not in (".git", ".lane")]


def test_a_read_only_file_stays(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    f.chmod(0o444)
    assert "PermissionError" in s.py("edit('f.txt', 'bob', 'BOB')") and f.read_text() == OLD


# -- write ---------------------------------------------------------------------------------------------------------------------


def test_write_a_new_file(s, tmp_path):
    assert s.py("write('deep/er/f.txt', 'a\\nb\\n')") == "deep/er/f.txt: created, 2 lines"
    assert (tmp_path / "deep/er/f.txt").read_text() == "a\nb\n"
    assert "no change" in s.py("write('deep/er/f.txt', 'a\\nb\\n')")
    assert (
        s.py("write('empty.txt', '')") == "empty.txt: created, 0 lines"
        and (tmp_path / "empty.txt").read_text() == ""
    )
    assert "1 line" in s.py("write('x' * 250, 'a')") and "2 lines removed" in s.py(
        "write('deep/er/f.txt', '')"
    )


def test_a_new_file_gets_the_line_ends_of_the_text(s, tmp_path):
    s.py("write('a.bat', 'a\\r\\nb\\r\\n')")
    assert (tmp_path / "a.bat").read_bytes() == b"a\r\nb\r\n"
    assert (
        "takes a text, not a dict" in s.py("write('a.json', {'a': 1})") and not (tmp_path / "a.json").exists()
    )


def test_write_lines(s, tmp_path):
    """Exactly these lines, with the indentation and the blank lines that the text has."""
    f = tmp_path / "Makefile"
    for place, text, wanted in [
        ("2", "new", "a\nnew\n\nc\n"),
        ("2-3", "\n  b\n\n", "a\n\n  b\n\nc\n"),
        ("2", "", "a\n\nc\n"),
        ("4", "d", "a\n  b\n\nd\n"),
        ("3", "\n", "a\n  b\n\nc\n"),
    ]:
        (
            put(f, "a\n  b\n\nc\n"),
            s.py("print(open('Makefile').read())"),
            s.py(f"write('Makefile:{place}', {text!r})"),
        )
        assert f.read_text() == wanted, (place, text)
    assert (
        "is no place" in s.py("write('Makefile:1:2', 'x')")
        and os.listdir(tmp_path).count("Makefile:1:2") == 0
    )
    assert "is no place" in s.py("write('Makefile#all', 'x')") and not (tmp_path / "Makefile#all").exists()
    put(tmp_path / "C#/a.cs", "a\nb\n"), s.py("write('C#/a.cs:2', 'c')")
    assert (tmp_path / "C#/a.cs").read_text() == "a\nc\n"


@pytest.mark.parametrize("name", ["a#b.txt", "app/[id]/page.tsx", "10:30.txt", "a b.txt", "~x.txt"])
def test_odd_names_and_texts(s, tmp_path, name):
    f = put(tmp_path / name, OLD)
    s.py(f"edit({name!r}, 'bob', r'(\\1.*[')"), s.py(f"edit({name!r}, r'(\\1.*[', r'\\g<0>$')")
    assert f.read_text() == OLD.replace("bob", r"\g<0>$")


def test_a_name_that_is_not_utf8(s, tmp_path):
    f = os.path.join(os.fsencode(tmp_path), b"caf\xe9.txt")
    with open(f, "w") as to:
        to.write(OLD)
    s.py("import glob; name = glob.glob('caf*')[0]; text = open(name).read()"), time.sleep(0.05)
    with open(f, "a") as to:
        to.write("dora\n")
    time.sleep(0.05)
    assert s.py("bash('echo hi')") == "hi"  # which looks for names of files in what was printed
    assert "FileChanged" in s.py("open(name, 'w').write('mine')") and "+1: ANN" in s.py(
        "edit(name, 'ann', 'ANN')"
    )


def test_long_results_are_short(s, tmp_path):
    put(tmp_path / "f.txt", "a\n" * 5000)
    out = s.py("import re; edit('f.txt', re.compile('a'), 'b')")
    assert "5000 changes" in out and len(out) < 2000 and "more lines" in out


# -- what it costs -------------------------------------------------------------------------------------------------------------


def test_the_watching_costs_little(s, tmp_path):
    for i in range(1000):
        (tmp_path / f"n{i}.txt").write_text(f"{i}\n" * 50)
    s.py("import time; all = [open(f'n{i}.txt').read() for i in range(1000)]")
    out = s.py(
        "from lane.live import versions\nt = time.perf_counter(); versions.settle(); print(time.perf_counter() - t)"
    )
    assert float(out) < 0.05, out
