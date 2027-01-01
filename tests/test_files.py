"""Changing files: first the ways in which somebody's work could be lost, then edit() and write()."""

import contextlib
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


def put(path, text, *others):
    """Somebody else writes a file, or several, while no cell runs."""
    time.sleep(0.05)
    for p in (path, *others):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
    time.sleep(0.03)
    return path


@contextlib.contextmanager
def during(s, cell="x = bash('touch began; until [ -e go ]; do sleep 0.02; done')"):
    """While this cell runs, which makes the file `began` and ends when there is a file `go`."""
    began, go = s.tmp / "began", s.tmp / "go"
    began.unlink(missing_ok=True), go.unlink(missing_ok=True)
    before = {*s.blocks}
    s.wire.send("python", text=cell, quiet=True)
    s.wait_for(began.exists)
    yield
    go.touch()
    now = lambda: [b.get("state") for id, b in s.blocks.items() if id not in before]
    s.wait_for(lambda: now() and "running" not in now())


# -- an old copy must not overwrite what somebody else has changed ------------------------------------------------------

READS = [
    "text = open('FILE').read()",
    "text = bash('cat \"$1\"', 'FILE')",
    "%%bash\nsed -n 1,40p FILE | head",
    "%%bash\ncd sub && cat ../FILE; cd ..",
    "%%bash\ngrep -n '' FILE",
    "%%bash\nfor f in FILE*; do (cat $f); done",
    "%%bash\npython3 - <<'E'\nprint(open('FILE').read())\nE",
]
WRITES = [
    "from pathlib import Path; Path('FILE').write_text(new)",
    "import os; open('f.tmp', 'w').write(new); os.replace('f.tmp', 'FILE')",
    "import shutil; open('f.tmp', 'w').write(new); shutil.copy('f.tmp', 'FILE')",
    "write('FILE', new)",
    "write('FILE:1-3', new)",
]


def each(tmp_path, cases):
    """[(a file for the case, the case)], as one session is enough for all of them."""
    return [(tmp_path / f"f{n}.txt", case) for n, case in enumerate(cases)]


def test_a_text_read_before_is_not_written_over_a_newer_one(s, tmp_path):
    """In whichever way it was read."""
    cases = each(tmp_path, READS)
    files = [f for f, _ in cases]
    (tmp_path / "sub").mkdir(), put(files[0], OLD, *files)
    for f, read in cases:
        s.py(read.replace("FILE", f.name))
    put(files[0], THEIRS, *files)
    for f, read in cases:
        out = s.py(f"open('{f.name}', 'w').write('ann\\nBOB\\ncid\\n')")
        assert f"FileChanged: {f.name} was changed by somebody else" in out and "+dora" in out, read
        assert f.read_text() == THEIRS, read
    s.py("text = open('f0.txt').read(); open('f0.txt', 'w').write(text.replace('bob', 'BOB'))")
    assert files[0].read_text() == THEIRS.replace("bob", "BOB")


def test_a_command_reads_a_change_if_it_prints_it(s, tmp_path):
    commands = {
        "git diff --no-index /dev/null FILE": True,
        "grep -rn . --include=FILE": True,
        "head -2 FILE": False,
        "sed -i s/ann/ANN/ FILE": False,
        "cat FILE > /dev/null": False,
    }
    cases = each(tmp_path, commands)
    files = [f for f, _ in cases]
    put(files[0], OLD, *files), s.py(f"text = [open(f'f{{n}}.txt').read() for n in range({len(files)})]")
    put(files[0], THEIRS, *files)
    for f, command in cases:
        s.run("bash", command.replace("FILE", f.name))
        refused = "FileChanged" in s.py(f"open('{f.name}', 'w').write('mine')")
        assert refused != commands[command], command


def test_a_change_during_an_own_command_is_told_when_it_is_lost(s, tmp_path):
    """It may be the work of that command, so writing is not refused."""
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    with during(s):
        put(f, THEIRS)
    out = s.py("write('f.txt', text)")
    assert "took back a change that somebody else" in out and "-dora" in out and f.read_text() == OLD
    s.py("x = bash('echo dora >> f.txt')")
    assert (
        "took back" not in s.py("edit('f.txt', 'dora\\n', '')") and f.read_text() == OLD
    )  # it knows what it takes out
    s.py("x = bash('echo dora >> f.txt')"), s.py("text = open('f.txt').read()")
    assert "took back" not in s.py("write('f.txt', text.replace('dora\\n', ''))")


def test_a_change_of_another_agent_during_an_own_command_is_refused(s, lane, tmp_path):
    """That agent has noted that it was its work."""
    f, other, now = put(tmp_path / "f.txt", OLD), lane(id="kid"), OLD
    for change, line in (
        ("edit('f.txt', 'cid\\n', 'cid\\ndora\\n')", "dora\n"),
        ("x = open('f.txt', 'a').write('emil\\n')", "emil\n"),
    ):
        s.py("text = open('f.txt').read()")
        with during(s):
            other.py(change)
        now += line
        assert "FileChanged" in s.py("write('f.txt', text)") and f.read_text() == now


def test_a_change_while_a_long_job_ran_is_refused(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py(
        "text = open('f.txt').read(); j = bg(bash, 'sleep 30'); j.started -= 60"
    )  # as if it ran a minute, in which the user works on the file
    put(f, THEIRS), s.py("j.stop()")
    assert "FileChanged" in s.py("open('f.txt', 'w').write(text)") and f.read_text() == THEIRS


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


def test_every_way_to_write_in_python_is_covered(s, tmp_path):
    cases = each(tmp_path, WRITES)
    files = [f for f, _ in cases]
    put(files[0], OLD, *files)
    s.py(f"new = [open(f'f{{n}}.txt').read() for n in range({len(files)})][0].replace('bob', 'BOB')")
    put(files[0], "zoe\n" + THEIRS, *files)
    for f, write in cases:
        write = write.replace("FILE", f.name)
        assert "FileChanged" in s.py(write) and f.read_text() == "zoe\n" + THEIRS, write
        s.py(f"new = open('{f.name}').read().replace('bob', 'BOB')")
        assert "FileChanged" not in s.py(write) and "BOB" in f.read_text(), write


def test_a_change_of_the_same_size_is_seen(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("text = open('f.txt').read()")
    when = f.stat()
    put(f, OLD.replace("cid", "kim"))
    os.utime(f, ns=(when.st_atime_ns, when.st_mtime_ns))
    assert "FileChanged" in s.py("open('f.txt', 'w').write(text)") and "kim" in f.read_text()


def test_what_this_session_wrote_itself_counts_as_read(s, tmp_path):
    f, g = tmp_path / "f.txt", tmp_path / "g.txt"
    s.py("open('f.txt', 'w').write('one\\n')"), s.py("open('f.txt', 'w').write('two\\n')")
    s.run("bash", "cat > g.txt <<'E'\none\n\ntwo\nE")
    assert f.read_text() == "two\n"
    put(f, "two\ntheirs\n"), put(g, "one\n\ntwo\ntheirs\n")
    for x in f, g:
        assert "+theirs" in s.py(f"write('{x.name}', 'three\\n')") and "theirs" in x.read_text()
    put(f, OLD), s.py("text = open('f.txt').read()"), s.run("bash", "sed -i s/bob/BOB/ f.txt")
    put(f, OLD)  # somebody has taken that back
    assert "FileChanged" in s.py("open('f.txt', 'w').write('mine\\n')") and f.read_text() == OLD


def test_a_range_of_lines_is_the_one_that_was_read(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py("print(open('f.txt').read())")
    put(f, "zoe\n" + OLD)  # line 2 is another one now
    assert "is not what you have read" in s.py("write('f.txt:2', 'BOB')") and f.read_text() == "zoe\n" + OLD
    put(f, OLD), s.py("print(open('f.txt').read())"), put(f, THEIRS)  # the change is elsewhere
    out = s.py("write('f.txt:2', 'BOB')")
    assert f.read_text() == THEIRS.replace("bob", "BOB")
    assert "+2: BOB" in out and "dora" in out.split("also changed by somebody else")[1]


def test_line_numbers_of_a_text_read_before_own_changes(s, tmp_path):
    f = tmp_path / "f.txt"
    for change in "edit('f.txt:1', 'ann', 'ann\\nnew')", "x = bash('sed -i 1d f.txt')":
        put(f, OLD * 3), s.py("print(open('f.txt').read())"), s.py(change)
        now = f.read_text()
        assert "is not what you have read" in s.py("write('f.txt:5', 'BOB')") and f.read_text() == now, change
        s.py("print(open('f.txt').read())"), s.py("write('f.txt:5', 'BOB')")
        assert f.read_text().split("\n")[4] == "BOB", change
    put(f, OLD * 3), s.py("print(open('f.txt').read())")  # these leave the numbers as they were
    s.py("edit('f.txt:1-2', [('ann', 'ANN'), ('bob', 'BOB')])"), s.py("edit('f.txt:9', 'cid', 'cid\\nnew')")
    s.py("write('f.txt:2-3', 'x')")
    assert f.read_text() == "ANN\nx\n" + OLD * 2 + "new\n"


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
    s.py("text = open('f.txt').read()")
    put(f, THEIRS)
    out = s.py("x = edit('f.txt', 'bob', 'BOB')")
    assert f.read_text() == THEIRS.replace("bob", "BOB")
    assert "also changed by somebody else" in out and "+dora" in out  # also if the result is not shown
    assert "somebody else" not in s.py("edit('f.txt', 'BOB', 'Bob')")  # that is said once
    assert "took back a change" in s.py("open('f.txt', 'w').write(text)") and f.read_text() == OLD
    put(f, "ann\nrob\n")
    out = s.py("edit('f.txt', 'bob', 'x')")
    assert "not in f.txt" in out and "also changed by somebody else" in out and f.read_text() == "ann\nrob\n"


def test_a_file_is_not_left_empty(s, tmp_path):
    """By a cell that reads it after it has opened it for writing, or that fails then."""
    f = put(tmp_path / "f.txt", OLD)
    out = s.py("open('f.txt', 'w').write(open('f.txt').read().replace('bob', 'BOB'))")
    assert "Read it first" in out and "has its text again" in out and f.read_text() == OLD
    s.py(
        "from pathlib import Path\nwith Path('f.txt').open('w') as f:\n    f.write(Path('f.txt').read_text())"
    )
    assert f.read_text() == OLD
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


def test_a_change_after_an_own_open_in_the_same_cell(s, tmp_path):
    """The cell writes the file and goes on with something else; meanwhile the user saves."""
    cell = "open('f.txt', 'w').write(text + 'mine\\n')\nwhile versions.writing: time.sleep(0.01)\nopen('began', 'w').close()\nwhile not os.path.exists('go'): time.sleep(0.01)"
    s.py("import os, time; from lane.live import cells, versions")
    f = tmp_path / "f.txt"
    for long in False, True:  # as if the cell ran a minute
        put(f, OLD), s.py("text = open('f.txt').read()")
        with during(s, "cells.owner().started -= 60\n" * long + cell):
            put(f, "USER\n" + OLD + "mine\n")
        out = s.py("open('f.txt', 'w').write(text + 'mine 2\\n')")
        if long:
            assert "FileChanged" in out and "+USER" in out and "USER" in f.read_text()
        else:
            assert "took back" in out and "-USER" in out


def test_a_function_of_the_loop_that_writes(s, tmp_path):
    f = put(tmp_path / "f.txt", OLD)
    s.py(
        "def save(e): open('f.txt', 'w').write(f'{e.n}\\n')\ndef more(e): open('f.txt', 'w').write(open('f.txt').read() + 'x')\nloop.on('save', save); loop.on('more', more)"
    )
    for n in 1, 2:
        s.py(f"loop.emit('save', n={n})")
        s.wait_for(lambda n=n: f.read_text() == f"{n}\n")
    s.wait_for(lambda: s.py("from lane.live import versions; versions.writing") == "{}")
    put(f, "USER\n")
    s.py("loop.emit('save', n=3)")
    s.wait_for(lambda: "FileChanged" in s.py("loop.failed"))
    s.py("loop.emit('more')")
    s.wait_for(lambda: s.py("len(loop.failed)") == "2")
    assert f.read_text() == "USER\n"  # not emptied


def test_a_cell_that_writes_a_file_again_and_again(s, tmp_path):
    """Lane looks at it from another thread, and must not take the cell's own text for that of somebody else."""
    s.py("from concurrent.futures import ThreadPoolExecutor; import os, time")
    out = s.py(
        """from lane.live import cells; cells.owner().started -= 60
def work(i):
    n, end = 0, time.time() + 0.6
    while time.time() < end:
        n += 1
        with open(f'm{i % 3}{i}.txt', 'w') as f:
            f.write(f'{n}'); f.flush(); f.write('x' * n)
        if i % 2:
            open('tmp%d' % i, 'w').write(str(n)); os.replace('tmp%d' % i, f'm{i % 3}{i}.txt')
    return n > 1
with ThreadPoolExecutor(4) as p: print(all(p.map(work, range(4))))""",
        20,
    )
    assert out == "True"


def test_lines_that_were_moved_or_taken_out_are_not_read_by_a_grep(s, tmp_path):
    a, b = "def a():\n    return 1\n\n\n", "def b():\n    return 2\n\n\n"
    cases = [
        ("grep -n def FILE", b + a),
        ("grep -n def FILE", b),
        ("git diff FILE", b),
        ("git diff FILE", b + a),
    ]
    for f, (command, now) in each(tmp_path, cases):
        put(f, a + b), subprocess.run(["git", "add", f.name], cwd=tmp_path, check=True)
        s.py(f"text = open('{f.name}').read()"), put(f, now)
        s.run("bash", command.replace("FILE", f.name))
        out = s.py(f"open('{f.name}', 'w').write(text)")
        assert ("took back" if "diff" in command else "FileChanged") in out, (command, now)


# -- honest writes are never refused --------------------------------------------------------------------------------------


def test_adding_to_a_changed_file(s, tmp_path):
    f = tmp_path / "f.txt"
    for cell in (
        "with open('f.txt', 'r+') as f:\n    f.seek(0, 2); f.write('eve\\n')",
        "open('f.txt', 'a').write('eve\\n')",
    ):
        put(f, OLD), s.py("text = open('f.txt').read()"), put(f, THEIRS)
        s.py(cell)
        assert f.read_text() == THEIRS + "eve\n", cell
    # what is above that is still unread
    assert "FileChanged" in s.py("open('f.txt', 'w').write(text)") and f.read_text() == THEIRS + "eve\n"


def test_what_its_own_commands_changed(s, tmp_path):
    sed = "sed -i s/bob/BOB/ FILE"
    for f, cell in each(
        tmp_path,
        [
            f"%%bash\n{sed}",
            f"import subprocess; x = subprocess.run({sed.split()})",
            f"x = bg(bash, 'sleep 0.1; {sed}').wait()",
            f"def tidy(): bash('sleep 0.1; {sed}')\nx = bg(tidy).wait()",
        ],
    ):
        put(f, OLD), s.py(f"text = open('{f.name}').read()")
        s.py(cell.replace("FILE", f.name))
        assert "BOB" in f.read_text(), cell
        s.py(f"open('{f.name}', 'w').write('mine\\n')")
        assert f.read_text() == "mine\n", cell
    out = s.py("""import time; from lane.live import cells; cells.owner().started -= 60
for i in range(3):
    open('f.txt', 'w').write(f'bob {i}'); time.sleep(0.1); x = bash("sed -i s/bob/BOB/ f.txt")""")
    assert "FileChanged" not in out and (tmp_path / "f.txt").read_text() == "BOB 2", out


def test_files_it_never_read_or_that_do_not_count(lane, tmp_path):
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    put(root / ".gitignore", "*.log\nbuild/\n"), put(root / "blob", b"\0\1\2")
    read = ["run.log", "build/out.js", "../outside.txt", "same.txt"]
    for name in ("new.txt", *read):
        put(root / name, OLD)
    s = lane(root=root, tmp=root)
    s.py(f"a = [open(x, 'rb').read() for x in {[*read, 'blob']}]")
    for name in ("new.txt", "blob", *read):
        put(root / name, "newer\n")
    put(root / "same.txt", OLD)  # the same text again is no change
    for name in ("new.txt", "blob", *read):
        s.py(f"open({name!r}, 'w').write('mine')")
        assert (root / name).read_text() == "mine", name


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


@pytest.mark.parametrize("path", ["'a.py'", "__import__('pathlib').Path('a.py')"])
def test_edit_shows_the_changed_lines(s, tmp_path, path):
    f = put(tmp_path / "a.py", CODE)
    assert (
        s.py(f"edit({path}, 'import os', 'import os\\nimport re')")
        == "a.py: changed\n 1: import os\n+2: import re\n 3: "
    )
    assert f.read_text() == CODE.replace("import os", "import os\nimport re")
    assert [b for b in s.blocks.values() if b["kind"] == "diff"][-1]["diff"].count("+import re") == 1


def test_all_lines_of_a_new_file_are_new(s):
    """And all of a file that is emptied have gone, whether or not the last one ends with a newline."""
    diffs = lambda: [b["diff"].split("\n")[2:] for b in s.blocks.values() if b["kind"] == "diff"]
    for text in "hello\n", "# T\n\none\n\ntwo":
        s.py(f"write('new.txt', {text!r})"), s.py("write('new.txt', '')")
        lines = text.splitlines()
        assert diffs()[-2:] == [
            [f"@@ -1,0 +1,{len(lines)} @@", *(f"+{x}" for x in lines)],
            [f"@@ -1,{len(lines)} +1,0 @@", *(f"-{x}" for x in lines)],
        ]
        s.py("import os; os.remove('new.txt')")


def test_edit_all_or_none(s, tmp_path):
    f = put(tmp_path / "a.py", CODE)
    out = s.py(
        "edit('a.py', [('import os', 'import re'), ('nowhere', 'x'), ('timeout = 30', 'timeout = 60')])"
    )
    assert "change 2" in out and "change 3" in out and "line 12, line 17" in out and f.read_text() == CODE
    out = s.py("edit('a.py', [('import os', 'import re'), ('return \"x\"', 'return \"y\"')])")
    assert "+1: import re" in out and '+9:         return "y"' in out
    assert f.read_text() == CODE.replace("import os", "import re").replace('"x"', '"y"')
    # each change is looked for in the text as it was, and a text that overlaps itself is there twice
    f = put(tmp_path / "f.txt", "a b\nx\nx\nx\n")
    s.py("edit('f.txt', [('a', 'b'), ('b', 'a')])")
    assert f.read_text() == "b a\nx\nx\nx\n"
    assert "overlap" in s.py("edit('f.txt', [('b a', 'x'), ('a', 'y')])")
    assert "line 2, line 3" in s.py("edit('f.txt', 'x\\nx\\n', 'y\\n')") and f.read_text() == "b a\nx\nx\nx\n"


def test_edit_in_some_lines(s, tmp_path):
    f = put(tmp_path / "a.py", CODE)
    s.py("edit('a.py:10-14', '30', '60')")
    assert f.read_text() == CODE.replace("timeout = 30", "timeout = 60", 1)
    s.py("edit('a.py:15-18', '30', '90')")
    assert f.read_text().endswith("timeout = 90\n    return timeout\n")


def test_every_match_of_a_pattern_changes(s, tmp_path):
    f = put(tmp_path / "a.py", "x = load_all(a)\ny = load_all(b)\nz = load(c)  # load_all(d)\n")
    s.py(
        r"import re; edit('a.py', re.compile(r'^(\w) = load_all\((\w)\)', re.M), r'\1 = load(\2, every=True)')"
    )
    assert f.read_text() == "x = load(a, every=True)\ny = load(b, every=True)\nz = load(c)  # load_all(d)\n"
    before = f.read_text()
    out = s.py("edit('a.py', [('load(c)', 'load(e)'), (re.compile('nowhere'), 'x')])")
    assert "'nowhere'" in out and f.read_text() == before
    s.py("edit('a.py', [('load(c)', 'load(e)'), (re.compile('every=True'), 'every=1')])")
    assert f.read_text() == "x = load(a, every=1)\ny = load(b, every=1)\nz = load(e)  # load_all(d)\n"
    s.py("edit('a.py:2', re.compile('every=1'), 'n=2')")
    assert f.read_text().count("n=2") == 1 and "load(b, n=2)" in f.read_text()
    s.py("edit('a.py', 'load.e.', 'gone')")
    assert "gone" not in f.read_text()  # a text is no pattern
    put(tmp_path / "f.txt", "a\n" * 5000)
    out = s.py("edit('f.txt', re.compile('a'), 'b')")
    assert "5000 changes" in out and len(out) < 2000


def test_edit_says_what_is_close(s, tmp_path):
    (
        put(tmp_path / "a.py", CODE),
        put(tmp_path / "end.txt", "a\nb"),
        put(tmp_path / "long.txt", "w " * 200 + "end\n"),
    )
    out = s.py("edit('a.py', '    def load(self):\\n        timeout = 31\\n', 'x')")
    assert "line 12 differs" in out and "timeout = 30" in out
    assert "line 3 differs" in s.py("edit('end.txt', 'b\\n', 'c')")  # the newline that is not there
    assert "w end" in s.py("edit('long.txt', 'w ' * 200 + 'and', 'x')")  # the place where it differs
    assert "beside it: a.py" in s.py("edit('b.py', 'a', 'b')")


def test_the_names_that_models_know_from_elsewhere(s, tmp_path):
    for call in (
        "edit('f.txt', oldText='bob', newText='BOB')",
        "edit(file_path='f.txt', old_string='bob', new_string='BOB')",
        "edit('f.txt', [{'oldText': 'bob', 'newText': 'BOB'}])",
        "edit(path='f.txt', edits=[{'oldText': 'bob', 'newText': 'BOB'}])",
        "write('f.txt', content=open('f.txt').read().replace('bob', 'BOB'))",
    ):
        f = put(tmp_path / "f.txt", OLD)
        s.py(call)
        assert f.read_text() == OLD.replace("bob", "BOB"), call


def test_what_a_file_is_like_stays(s, tmp_path):
    f = put(tmp_path / "dos.txt", b"\xef\xbb\xbfa\r\nb\r\n")
    f.chmod(0o755), os.utime(f, (1, 1))
    (tmp_path / "link.txt").symlink_to("dos.txt")
    s.py("edit('link.txt', 'a\\nb', 'a\\nc')")
    assert f.read_bytes() == b"\xef\xbb\xbfa\r\nc\r\n" and f.stat().st_mode & 0o777 == 0o755
    assert time.time() - f.stat().st_mtime < 60
    s.py("write('link.txt', 'x\\ny')")
    assert f.read_bytes() == b"\xef\xbb\xbfx\r\ny\r\n" and (tmp_path / "link.txt").is_symlink()
    mixed = put(tmp_path / "mixed.txt", b"a\r\nb\nc\n")
    s.py("edit('mixed.txt', 'b', 'B')")
    assert mixed.read_bytes() == b"a\r\nB\nc\n"
    s.py("write('new.bat', 'a\\r\\nb\\r\\n')")
    assert (tmp_path / "new.bat").read_bytes() == b"a\r\nb\r\n"
    put(tmp_path / "hard.txt", "a\n"), os.link(tmp_path / "hard.txt", tmp_path / "other.txt")
    s.py("edit('hard.txt', 'a', 'b')")
    assert (tmp_path / "other.txt").read_text() == "b\n"
    latin, fixed = put(tmp_path / "latin.txt", b"caf\xe9\n"), put(tmp_path / "fixed.txt", OLD)
    fixed.chmod(0o444)
    assert "not UTF-8" in s.py("edit('latin.txt', 'c', 'k')") and latin.read_bytes() == b"caf\xe9\n"
    assert "PermissionError" in s.py("edit('fixed.txt', 'bob', 'BOB')") and fixed.read_text() == OLD
    assert not [x for x in os.listdir(tmp_path) if x.startswith(".") and x not in (".git", ".lane")]


# -- write ---------------------------------------------------------------------------------------------------------------------


def test_write_a_new_file(s, tmp_path):
    assert s.py("write('deep/er/f.txt', 'a\\nb\\n')") == "deep/er/f.txt: created, 2 lines"
    assert (tmp_path / "deep/er/f.txt").read_text() == "a\nb\n"
    assert "no change" in s.py("write('deep/er/f.txt', 'a\\nb\\n')")
    s.py("write('empty.txt', '')"), s.py("write('deep/er/f.txt', '')")
    assert (tmp_path / "empty.txt").read_text() == (tmp_path / "deep/er/f.txt").read_text() == ""
    assert "not a dict" in s.py("write('a.json', {'a': 1})") and not (tmp_path / "a.json").exists()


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


def test_odd_names_and_texts(s, tmp_path):
    for name in "a#b.txt", "app/[id]/page.tsx", "10:30.txt", "a b.txt", "~x.txt":
        f = put(tmp_path / name, OLD)
        s.py(f"edit({name!r}, 'bob', r'(\\1.*[')"), s.py(f"edit({name!r}, r'(\\1.*[', r'\\g<0>$')")
        assert f.read_text() == OLD.replace("bob", r"\g<0>$"), name


# -- what it costs -------------------------------------------------------------------------------------------------------------


def test_the_watching_costs_little(s, tmp_path):
    """Much less than to read the files."""
    for i in range(1000):
        (tmp_path / f"n{i}.txt").write_text(f"{i}\n" * 50)
    out = s.py("""import time; from lane.live import versions
t = time.perf_counter(); all = [open(f'n{i}.txt').read() for i in range(1000)]; read = time.perf_counter() - t
t = time.perf_counter(); versions.settle(); print(time.perf_counter() - t < read)""")
    assert out == "True"
