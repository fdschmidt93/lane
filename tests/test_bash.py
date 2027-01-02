"""bash() that waits, bg() that does not, and handlers that may call both."""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import pythons


def told(s, text, timeout=6):
    s.wait_for(lambda: any(m["role"] == "user" and text in m["content"] for m in s.messages), timeout)


def results(s):
    return [m["content"] for m in s.messages if m["role"] == "tool"]


def there(seconds):
    """Does a `sleep` with this odd number still run?"""
    return subprocess.run(["pgrep", "-f", f"sleep {seconds}"], capture_output=True).returncode == 0


# -- what bash() returns -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("python", pythons())
def test_it_waits_and_returns_a_str(lane, python, tmp_path):
    (tmp_path / "a file.txt").write_text("x TODO\r\ny\n")
    s = lane(python=python)
    assert (
        s.py(
            """x = bash('grep -H "$1" "$2"', "TODO", "a file.txt"); x.lines, x.ok, isinstance(x, str), type(x.lines[0]) is str"""
        )
        == "(['a file.txt:x TODO'], True, True, True)"
    )
    assert (
        s.py(
            "import json, pickle, re\nx = bash('echo [1, 2]')\njson.loads(x), x[1], '1' in x, x == '[1, 2]', re.findall('[0-9]', x), f'{x}', {x: 1}[x], json.dumps(x)"
        )
        == "([1, 2], '1', True, True, ['1', '2'], '[1, 2]', 1, '\"[1, 2]\"')"
    )
    assert (
        s.py(
            "x = bash('echo a; echo e >&2; exit 3'); x.ok; y = pickle.loads(pickle.dumps(x)); y, y.stderr, y.returncode, y.ok"
        )
        == "('a', 'e\\n', 3, False)"
    )
    assert (
        s.py("bash('printf \"a\\n\\nb\\n\\n\"').lines, bash('true').lines, bash('echo; echo b').lines")
        == "(['a', '', 'b'], [], ['', 'b'])"
    )
    assert s.py("""bash('printf "%s," "$@"', "a b", "c'd", 5, "$HOME", "")""") == "a b,c'd,5,$HOME,,"
    assert (
        s.py("""x = bash("printf 'a\\r\\n\\n'"); str(x), x.stdout, pickle.loads(pickle.dumps(x)).stdout""")
        == "('a\\r', 'a\\r\\n\\n', 'a\\r\\n\\n')"
    )
    assert "[bash() has already waited; drop await]" in s.py("await bash('true')")


def test_a_t_string_quotes_values_wherever_they_stand(lane):
    s = lane()
    if s.py("import sys; sys.version_info >= (3, 14)") != "True":
        pytest.skip("needs Python 3.14")
    assert (
        s.py(
            r"""
wrong = []
for v in ["a b", "it's", '"q"', "$HOME", "`id`", "\\", "a\nb", "*", "", "$(id)", "';id;'", '";id;"', "-n", "#", ")", "("]:
    for t, want in [
        (t"printf '%s|' {v}", f"{v}|"), (t"printf '%s|' \"<{v}>\" '<{v}>'", f"<{v}>|<{v}>|"), (t"printf '%s|' a{v}b", f"a{v}b|"),
        (t"printf '%s|' \"$(printf '%s.' {v})\" {v}", f"{v}.|{v}|"), (t"printf '%s|' \"$(printf '%s.' \"{v}\")\"", f"{v}.|"), (t"(printf '%s|' {v}) | cat", f"{v}|"),
        (t"# don't {v}\nprintf '%s|' {v}", f"{v}|"), (t"printf '%s|' x#{v} 'a\\' \\\"{v}", f"x#{v}|a\\|\"{v}|"),
        (t"printf '%s|' {[v, 'z']} \"{[v, 'z']}\"", f"{v}|z|{v} z|"), (t"xs=({[v, 'z']}); printf '%s|' \"${{xs[0]}}\"", f"{v}|"), (t"[[ {v} == {v} ]] && printf y", "y"),
    ]:
        if bash(t).stdout != want: wrong.append((v, want, bash(t)))
wrong""",
            20,
        )
        == "[]"
    )
    assert (
        s.py("n = 5; bash(t'echo {n:03d} {n!r} $(( {n} + 1 )) {[]}.'), bg(bash, t'echo {n}').wait()")
        == "('005 5 6 .', '5')"
    )


def test_ok_sees_the_commands_before_a_pipe(lane):
    s = lane()
    s.py("""cases = {"(echo f; exit 3) | tail -1": False, "yes | head -1": True, "grep zzzz /etc/hosts | wc -l": True, "set -e\\nfalse\\necho no": False,
  "cat <<X\\nhi\\nX": True, "(exit 3) | tail -1; exit 0": True, "f() { (exit 4) | cat; }; f; true": True, "echo '| x' | grep 'a|b'": False, "IFS=,; (exit 5) | cat | cat": False,
  "set -u; (exit 3) | cat": False, "true | true\\n# end": True, "trap 'echo mine' EXIT; (exit 5) | cat": False,
  "set -o pipefail; yes | head -1": True, "set -eo pipefail\\nyes | head -1\\necho no": False, "grep zzzz /etc/hosts |\\n  wc -l": True, "echo /etc/hosts | xargs grep zzzz | cat": True,
  "echo /nope | xargs ls | cat": False}""")
    assert (
        s.py("[k for k in cases if bash(k).ok != cases[k]], bash('(exit 3) | cat').returncode") == "([], 0)"
    )
    assert s.run("bash", "(echo a; exit 3) | cat") == "a\n[exit 3 before the pipe]"
    assert s.py("bash('(echo a; echo b >&2; exit 3) | cat')") == "a\nb\n[exit 3 before the pipe]"


# -- failures -----------------------------------------------------------------------------------------------------


def test_a_job_has_lines_and_me_jobs_gives_the_jobs(lane):
    s = lane()
    assert (
        s.py("j = bg(bash, 'echo a; echo b', name='x'); j.wait(); j.out, j.out.lines, j.out.lines[-1]")
        == "('a\\nb\\n', ['a', 'b'], 'b')"
    )
    assert (
        s.py(
            "print(j.returncode, bg(bash, 'sleep 5', name='y').returncode, bg(bash, 'exit 3', name='z').wait().returncode, me.jobs['z'].returncode, j.status, me.jobs['y'].status, me.jobs['z'].status); me.jobs['y'].stop();"
        )
        == "0 None 3 3 ok running exit 3"
    )
    assert (
        s.py(
            "[j.name for j in me.jobs if j.kind == 'shell'], 'x' in me.jobs, me.jobs['x'] is j, len(dict(me.jobs)) == len(me.jobs)"
        )
        == "(['x', 'y', 'z'], True, True, True)"
    )
    assert "no 'b1'; the latest are " in (said := s.py("me.jobs['b1']")) and ", y, z" in said
    again = (
        "for j in me.jobs:\n    if j.returncode == 3: print(j.name); bg(bash, 'true', name=f'{j}2').wait()"
    )
    assert s.py(again) == "z"  # jobs may begin in a loop over the jobs


def test_failures_nobody_looked_at_are_reported_once(lane):
    s = lane()
    assert (
        s.py("r = bash('echo out; echo why >&2; exit 3')\n1")
        == "1\n[`echo out; echo why >&2; exit 3` ended with exit 3: why]"
    )
    assert s.py("r") == "out\nwhy\n[exit 3]"
    assert (
        s.py("print(bash('echo a; echo last; exit 2'))")
        == "a\nlast\n[`echo a; echo last; exit 2` ended with exit 2: last]"
    )
    assert s.py("(bash('exit 2'),)") == "('',)\n[`exit 2` ended with exit 2]"
    for looked in (".ok", ".returncode", ".stderr"):
        assert "ended" not in s.py(f"r = bash('false'){looked}")
    assert s.py("r = bash('grep zzzz /etc/hosts'); r = bash('test -d /nope')") == "[ok, no output]"
    assert "exit 2: grep: /nope" in s.py("r = bash('grep x /nope')")
    out = s.py("for i in range(8): bash(f'exit {i}')")
    assert out.splitlines() == [f"[`exit {i}` ended with exit {i}]" for i in (1, 2, 3)] + [
        "[4 more commands failed]"
    ]
    assert "before the pipe" in s.py("r = bash('(exit 4) | cat')")
    out = s.py("r = bash('exit 5')\n1/0")
    assert "ZeroDivisionError" in out and "exit 5" in out
    out = s.py(
        "from concurrent.futures import ThreadPoolExecutor as T\nwith T(2) as t: r = list(t.map(lambda i: bash(f'exit {i}'), [6, 7]))"
    )
    assert "exit 6" in out and "exit 7" in out
    # cut in the middle of a line, an error made agents run the command a second time to see all of it
    out = s.py("""r = bash("seq -f 'line %g of a traceback with a rather long path in it' 8 >&2; exit 1")""")
    assert all(f"line {i} of a traceback with a rather long path in it" in out for i in range(1, 9))
    out = s.py("""r = bash("seq 1000 1999 >&2; exit 1")""")
    assert "1000\n1001\n" in out and "lines, " in out and out.endswith("1998\n1999]") and len(out) < 1500


def test_failures_in_functions_and_handlers_come_with_the_next_step(lane):
    s = lane()
    s.py(
        "n = 0\ndef work(): bash('echo w >&2; exit 3')\nbg(work).wait()\ndef poll():\n    global n\n    n += 1; bash('exit 4')\nt = loop.timer(0.05, poll, repeat=True)"
    )
    s.wait_for(lambda: int(s.py("n")) > 4)
    s.turn("go")
    text = s.messages[1]["content"]
    assert (
        text.count("[in work: `echo w >&2; exit 3` ended with exit 3: w]") == 1
        and text.count("[in poll: `exit 4` ended with exit 4]") == 1
    )


# -- input, cwd, timeout, variables ----------------------------------------------------------------------------------


def test_input(lane, tmp_path):
    (tmp_path / "f.txt").write_text("1\n2\n")
    s = lane()
    assert (
        s.py(
            "from pathlib import Path\nbash('cat', input='a\\nb'), bash('cat', input=b'\\xc3\\xa9'), bash('cat', input=Path('f.txt')), bash('cat', input='')"
        )
        == "('a\\nb', 'é', '1\\n2', '')"
    )
    assert (
        s.py("bash('cat', input=['a', 'b\\n', 3, b'x']), bash('sort -r', input=open('f.txt'))")
        == "('a\\nb\\n3\\nx', '2\\n1')"
    )
    assert (
        s.py(
            "x = bash(r\"printf 'a\\r\\n\\xff\\n\\n'\"); y = bash('printf \"a\\n\\n\"'); bash('od -An -c', input=x).split(), int(bash('wc -c', input=y))"
        )
        == "(['a', '\\\\r', '\\\\n', '377', '\\\\n', '\\\\n'], 3)"
    )
    assert s.py("import itertools; bash('head -2', input=itertools.count())") == "0\n1"
    assert s.py("len(bash('cat', input='x' * 3_000_000))", 20) == "3000000"
    assert (
        s.py("bash('[ -p /dev/stdin ] && echo pipe || wc -c').split()") == "['0']"
    )  # else rg would search stdin
    assert "ZeroDivisionError" in s.py("r = bash('cat; sleep 20', input=(1 / x for x in [1, 0]))")
    assert "use input=json.dumps(x)" in s.py("bash('cat', input={'a': 1})")
    assert (
        "FileNotFoundError" in s.py("bash('cat', input=Path('nope'))")
        and s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]"
    )


def test_it_starts_in_the_project_with_the_variables_of_the_tool(lane, tmp_path):
    (tmp_path / "sub").mkdir()
    s = lane()
    s.run("bash", "cd sub; export V=7")
    assert (
        s.py("print(bash('echo $PWD $V'), bash('pwd', cwd='sub'), bash('pwd', cwd='/usr'))")
        == f"{tmp_path} 7 {tmp_path}/sub /usr"
    )
    s.py("r = bash('cd /usr; export V=8')")
    assert s.run("bash", "echo $V; basename $PWD") == "7\nsub"
    assert "FileNotFoundError" in s.py("bash('true', cwd='/nope')")


def test_timeout_stops_the_command(lane):
    s = lane()
    out = s.py("bash('echo $$ > pid; echo so far; echo err >&2; sleep 60', timeout='400ms')")
    assert "TimeoutError: stopped after 400ms: so far\nerr" in out
    assert (
        s.py(
            "import os; os.path.exists('/proc/' + open('pid').read().strip()), [j for j in me.jobs.running() if j.kind == 'shell']"
        )
        == "(False, [])"
    )
    assert s.py("bash('echo a', timeout='5m')") == "a"


def test_what_is_written_wrong_is_told_the_right_form(lane):
    """In `hints`, the name that it has to contain."""
    s = lane()
    hints = {
        "bash('ls', background=True)": "bg(bash, script",
        "bash('npm run dev', name='dev')": "bg(bash, script",
        "bash('make', check=True)": ".ok",
        "bg(bash, 'sleep 1', check=True)": ".ok",
        "bash('ls', capture_output=True)": ".stderr",
        "bash('cat', stdin='x')": "input=",
        "bash('run', env={'A': '1'})": 'X="$1" command',
        "bash('rg $pat', pat='x')": """bash('rg "$1"', x)""",
        "bash(['ls', '-l'])": """bash('ls "$1"', folder)""",
        "bg(5)": "not callable",
        "for f in bash('echo a'): pass": "iterate .lines",
        "a, b = bash('echo a')": "iterate .lines",
        "','.join(bash('echo a'))": ".lines",
        "bash('echo a').wait().out": "bg(bash, script)",
        "bash('echo a').text": ".stdout",
        "bash('echo a').code": ".returncode",
        "bash('echo a').grep('a')": "for l in x.lines",
        "bash('echo a').lines()": "without ()",
        "bg(bash, 'echo a').lines": ".out.lines",
        "bg(bash, 'echo a').kill()": ".stop()",
        "bg(len, 'ab').result": ".wait()",
        "bg(len, 'ab').wait().result": "the result itself",
        "sh('ls')": "bash(script)",
    }
    assert [code for code, text in hints.items() if text not in s.py(code) or "Error" not in s.py(code)] == []
    assert s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]"


# -- waiting, moving to the background, stopping -----------------------------------------------------------------------


def test_no_files_are_left_of_a_command_that_was_waited_for_or_did_not_start(lane):
    s = lane()
    s.py("r = [bash('echo a; echo b >&2') for i in range(5)]")
    s.py("bash('true', cwd='/nope')"), s.py("bash('true', input=5)"), s.py("bash('true', 'a\\0b')")
    assert (
        s.py(
            "import os\n[j for j in me.jobs.values() if j.kind == 'shell'], [f for f in os.listdir(me.folder / 'out') if f[0] == 'b']"
        )
        == "([], [])"
    )


def test_what_takes_long_moves_to_the_background_until_its_timeout(lane):
    s = lane(
        [
            {"bash": "echo a; sleep 60", "timeout": 0.3},
            {"bash": "echo b; sleep 60", "wait": 0.1, "timeout": 0.5, "name": "slow"},
            {
                "python": "r = bash('until [ -e go ]; do sleep .05; done; echo built'); print(r, 'done')",
                "wait": 0.1,
            },
            *["ok"] * 3,
        ]
    )
    s.turn("go")
    first, slow, cell = results(s)
    assert first == "a\n[stopped after 0.3s]" and "in the background as me.jobs['slow']" in slow
    assert next(b["state"] for b in s.blocks.values() if b["kind"] == "tool") == "failed"
    [name] = re.findall(r"in the background as me\.jobs\['(c\d+)'\]", cell)
    told(s, "[shell slow was stopped after 0.5s]")
    (s.tmp / "go").touch()
    told(s, f"[cell {name} finished]\nbuilt done")
    assert (
        s.py(f"c = me.jobs[{name!r}].wait(); str(c), c.lines, c.out == c.stdout == c")
        == "('built done\\n', ['built done'], True)"
    )


# -- bg() -------------------------------------------------------------------------------------------------------------------


def test_bg_runs_beside_you_and_tells_its_end(lane):
    s = lane(["one", "two", "three", "four"])
    assert "<shell b1: running" in s.py(
        "j = bg(bash, 'until [ -e go ]; do sleep .05; done; echo built; echo e >&2; exit 1', name='b1'); j"
    )
    (s.tmp / "go").touch()
    told(s, "[shell b1 ended with exit 1]\nbuilt\ne")
    assert s.py("r = j.wait(); r, r.stderr, r.returncode, j.out") == "('built', 'e\\n', 1, 'built\\ne\\n')"
    s.py("def add(a, b): print('adding'); return a + b\nbg(add, 1, b=2)")
    told(s, "[function add finished]\nadding\n3")
    s.py("async def later(): return 'async'\nbg(later)")
    told(s, "[function later finished]\n'async'")
    s.py("class R:\n    def __repr__(self): 1 / 0\ndef odd(): return R()\nbg(odd)")
    told(s, "[function odd finished]\n[a R that cannot be shown: ZeroDivisionError: division by zero]")


def test_jobs_that_were_stopped(lane):
    s = lane(["one", "two"])
    s.py("j = bg(bash, 'cat', input=(1 / x for x in [1, 0]))")
    told(s, "was stopped because input= raised ZeroDivisionError: division by zero]")
    s.py("j = bg(bash, 'sleep 60', name='dev')")
    s.py("me.jobs['dev'].stop(quiet=False)")  # the user, in the interface
    told(s, "[shell dev was stopped by the user]")
    s.py("""import time
j = bg(bash, 'trap "echo bye; exit 0" INT; echo on; while :; do sleep 0.05; done', name='x')
while not j.out: time.sleep(0.01)
j.stop(); None""")  # by you: it reads stopped however it ends, and is not told
    assert s.py("r = j.wait(); str(r), r.ok, j.status, j.returncode") == "('on\\nbye', False, 'stopped', 0)"
    assert s.py("from lane.live import attention; attention.inbox") == "[]"


def test_a_flood_does_not_hold_up_the_other_stream(lane):
    s = lane()
    s.py(
        "import time\nj = bg(bash, 'echo first >&2; yes | head -c 20000000; echo last >&2', name='flood')\nr = j.wait()"
    )
    assert (
        s.py(
            "out = j.out; len(r), len(out), out.startswith('first') or out[:4] == 'y\\ny\\n', out.count('last'), r.stderr"
        )
        == "(19999999, 20000011, True, 1, 'first\\nlast\\n')"
    )


def test_jobs_that_the_cell_waits_for_are_not_told(lane):
    s = lane(
        [
            {
                "python": "import time\njs = [bg(bash, 'echo $1', i) for i in range(5)]\ntime.sleep(0.3)\n[j.wait() for j in js]"
            },
            {"python": "bg(bash, 'true', name='quick'); time.sleep(0.3)"},
            "ok",
        ]
    )
    s.turn("go")
    assert results(s)[0] == "['0', '1', '2', '3', '4']"
    assert "[shell quick finished]" in str(s.requests[2])  # with the next step, as the cell did not wait
    assert str(s.messages).count(" finished]") == 1


def test_a_stop_just_as_your_command_begins(lane):
    """You see it already, but it is not a job yet."""
    s = lane()
    s.py("""import time
from lane.api import hook
@hook("tool.call")
def late(call):
    if "sleep 60" in str(call):
        me.folder.joinpath("began").touch()
        while not me.folder.joinpath("go").exists(): time.sleep(0.01)""")
    s.wire.send("bash", text="sleep 60", quiet=True)
    s.wait_for((s.dir / "began").exists)
    s.wire.send("stop")
    s.py("1")  # it has read the stop
    (s.dir / "go").touch()
    s.wait_for(lambda: any("stopped by the user" in b.get("output", "") for b in s.blocks.values()), 5)


def test_a_cell_in_the_background_hides_only_the_jobs_it_waits_for(lane):
    first = "import time\nbg(bash, 'true', name='train')\nwhile not me.folder.joinpath('go').exists(): time.sleep(0.05)"
    three = "js = [bg(bash, f'sleep {x}') for x in (0.5, 0.2, 0.3)]\nfor j in js: j.wait()\nprint('all')"

    def step(body):  # how many of these there are depends on what comes together
        return {"python": three, "wait": 0.1} if "again" in body["messages"][-1]["content"] else "seen"

    s = lane([{"python": first, "wait": 0.1}, "waiting", *[step] * 6])
    s.turn("go")
    told(s, "[shell train finished]")
    assert "c1" in s.py("me.jobs.running()")
    (s.dir / "go").touch()
    told(s, "[cell c1 finished]")
    s.turn("again")
    told(s, " finished]\nall")
    assert str(s.messages).count(" finished]") == 3


def test_what_a_program_prints_beside_a_function_goes_to_the_cell(lane):
    s = lane()
    assert (
        s.py(
            "import subprocess, time\nw = bg(time.sleep, 2); time.sleep(0.2)\nsubprocess.run(['echo', 'hi']); time.sleep(0.2)"
        )
        == "hi"
    )


def test_wait_with_a_timeout_only_stops_waiting(lane):
    s = lane(["seen"])
    out = s.py("j = bg(bash, 'echo a; sleep 60', name='dev')\nj.wait(timeout=0.3)")
    assert "TimeoutError: dev still runs after 0.3s" in out and ".out has its output so far" in out
    assert s.py("j.running, j.out, j.stop() is j, j.running") == "(True, 'a\\n', True, False)"
    assert "[dev still runs; the new job is dev-2]" in s.py(
        "a = bg(bash, 'sleep 60', name='dev'); b = bg(bash, 'sleep 60', name='dev')"
    )
    s.py(
        "j = bg(bash, 'until [ -e go ]; do sleep .05; done; exit 4', name='two')\nws = [bg(j.wait, t, name='w') for t in (0.1, 0.2)]\nfor w in ws: w.done.wait(5)"
    )
    (s.tmp / "go").touch()
    told(s, "[shell two ended with exit 4]")  # they gave up, so its end is told


def test_results_of_functions(lane):
    s = lane()
    assert s.py("bg(sum, [1, 2]).wait()") == "3"
    assert "ZeroDivisionError" in s.py(
        "j = bg(lambda: 1 / 0)\ntry: j.wait()\nexcept ZeroDivisionError as e: print(repr(e))"
    )
    assert "was stopped" in s.py("import time\nj = bg(time.sleep, 0.5); j.stop(); j.wait()")
    assert "this would wait for itself" in s.py(
        "import threading\ngo = threading.Event()\ndef f(): go.wait(); return j.wait()\nj = bg(f); go.set(); j.wait()"
    )


def test_output_arrives_in_order_and_by_line(lane, tmp_path):
    """Also a line that has not ended can be seen: a progress bar, or the question at which a command waits. on_line() and the lines of the other
    stream wait for its end."""
    s, wait = lane(["seen"]), "until [ -e {} ]; do sleep .02; done; ".format
    s.py(
        f"got = []\nj = bg(bash, '{wait('a')}printf \"Overwrite? \"; {wait('b')}echo more >&2; {wait('c')}echo yes; printf 50%% >&2; {wait('d')}')\nj.on_line('.', got.append)"
    )
    file, now = Path(s.py("print(j.path)").strip()), ""
    for go, now in (("a", "Overwrite? "), ("b", "more\nOverwrite? "), ("c", "more\nOverwrite? yes\n50%")):
        (tmp_path / go).touch()
        s.wait_for(lambda now=now: file.exists() and file.read_text() == now, 5)
    s.wait_for(lambda: s.py("got") == "['more', 'Overwrite? yes']", 3)
    s.py("late = []; j.on_line('yes', late.append)")
    s.wait_for(lambda: s.py("late") == "['Overwrite? yes']", 3)  # those that were there already
    (tmp_path / "d").touch()
    assert s.py("r = j.wait(); r.lines, r.stderr, j.out") == repr((["Overwrite? yes"], "more\n50%", now))
    s.wait_for(lambda: s.py("got") == "['more', 'Overwrite? yes', '50%']", 3)
    s.py("j = bg(bash, 'echo ERROR 5; sleep 60', name='dev').on_line('ERROR', wake)")
    told(s, "ERROR 5")
    assert "a function that gets the line" in s.py("j.on_line('ERROR', 'look')")
    s.py("j.stop()")


def test_jobs_go_on_over_a_restart(lane, tmp_path):
    gate = "until [ -e go ]; do sleep .05; done; "
    s = lane([{"bash": "sleep 60", "wait": 0, "timeout": 2, "name": "slow"}, "ok"])
    s.turn("go")
    s.py(f"""bg(bash, 'echo a; echo b >&2; {gate}echo c; exit 3', name='long').on_line('epoch 9', wake)
bg(bash, 'touch in; until [ -e die ]; do sleep .02; done; echo built; exit 2', name='build')
bg(bash, 'trap "echo clean" EXIT; set -e; until [ -e die ]; do sleep .02; done; false', name='odd')
bg(bash, 'true', name='quick').wait()""")
    s.run("bash", "echo old")
    s.wait_for(lambda: s.py("me.jobs['long'].out.split()") == "['a', 'b']" and (tmp_path / "in").exists())
    s.proc.kill(), s.proc.wait(), (tmp_path / "die").touch(), time.sleep(0.5)
    t = lane(["back"] * 5, tmp=tmp_path, restarted="test")
    told(t, "[shell build ended with exit 2]\nbuilt"), told(t, "]\nclean")
    first = next(m["content"] for m in t.messages if "new one: test" in m["content"])
    assert "me.jobs['long']. Its on_line watches are gone: 'epoch 9']" in first
    (tmp_path / "go").touch()
    told(t, "[shell long ended with exit 3]"), told(t, "[shell slow was stopped after 2s]", 8)
    assert not any(x in str(t.messages) for x in ("quick", "shell old", "build kept running"))
    assert (
        t.py(
            "r = me.jobs['long'].wait(); r.lines, r.stderr, r.returncode, sorted(me.jobs['long'].out.split())"
        )
        == "(['a', 'c'], 'b\\n', 3, ['a', 'b', 'c'])"
    )


def test_what_ended_while_lane_was_gone_starts_no_turn(lane, tmp_path):
    """It is read with the next message, and only once. What ends later wakes the agent, as always."""
    s = lane()
    s.py(
        "bg(bash, 'until [ -e die ]; do sleep .02; done; exit 3', name='long'); bg(bash, 'until [ -e go ]; do sleep .05; done; exit 4', name='later')"
    )
    s.proc.kill(), s.proc.wait(), (tmp_path / "die").touch(), time.sleep(0.5)
    t = lane(["back", "more"], tmp=tmp_path, restarted="lane was ended and started again", run="later.1")
    t.wait_for(lambda: "ended with exit 3" in t.py("from lane.live import attention; str(attention.inbox)"))
    time.sleep(0.3)
    assert not t.requests
    t.turn("go on")
    assert "long ended with exit 3" in str(t.messages)
    (tmp_path / "go").touch()
    told(t, "[shell later ended with exit 4]")
    u = lane(tmp=tmp_path, restarted="lane was ended", run="r3", lost=["long"])
    u.turn("hello")
    assert "[shell" not in str(u.requests[-1]["messages"][-1])


# -- !cmd and %%bash -----------------------------------------------------------------------------------------------------------


def test_shell_lines_in_a_cell(lane, tmp_path):
    s = lane()
    s.py("name, n = 'a b', 3")
    assert (
        s.py("!echo $name {n}; echo e >&2; exit 2") == "a b 3\ne\n[exit 2]"
        and s.py("!echo $HOME") == os.environ["HOME"]
    )
    assert s.py("x = !echo $name; echo c\nx, type(x) is list") == "(['a b', 'c'], True)"
    assert (
        s.py("def f(local): \n    !echo $local\n    x = !echo {local}\n    return x\nf('here')")
        == "here\n['here']"
    )
    assert (
        s.py("%%bash\nfor i in 1 2; do echo $i ${name:-unset}; done\nfalse") == "1 unset\n2 unset\n[exit 1]"
    )
    assert "%%bash takes no options" in s.py("%%bash --bg\ntrue")
    assert s.py("# what is here\n\n%%bash\necho a # b") == "a" and s.py("x = '%%bash'\nx") == "'%%bash'"


# -- handlers ---------------------------------------------------------------------------------------------------------------------


def test_a_handler_may_take_its_time(lane):
    s = lane()
    s.py(
        "got, go = [], 'until [ -e go ]; do sleep 0.05; done; echo '\nloop.limit = 0.2\nloop.on('slow', lambda e: got.append(bash(go + 'done')))\nloop.on('quick', lambda e: got.append(e.n))\nloop.timer(0, lambda: got.append(bash(go + 'timer')))"
    )
    s.py("loop.emit('slow'); loop.emit('quick', n=1); loop.emit('quick', n=2)")
    s.wait_for(lambda: s.py("got") == "[1, 2]")
    time.sleep(0.4)  # longer than what runs on the loop itself may take
    (s.tmp / "go").touch()
    s.wait_for(lambda: s.py("sorted(map(str, got))") == "['1', '2', 'done', 'timer']", 6)
    assert s.py("loop.failed, [r['off'] for r in loop.rules if r['on'] == 'slow']") == "([], [False])"


def test_one_run_at_a_time_and_ticks_are_skipped(lane):
    s = lane()
    s.py(
        "import time\nnow = most = runs = 0\ndef work():\n    global now, most, runs\n    now += 1; runs += 1; most = max(most, now); bash('sleep 0.1'); now -= 1\nh = loop.timer(0.01, work, repeat=True); began = time.time()"
    )
    s.wait_for(lambda: s.py("runs > 3") == "True")
    out = s.py("loop.timers.drop(lambda t: t is h); most, runs <= (time.time() - began) / 0.1 + 1")
    assert out == "(1, True)"
    s.py(
        "got = []\nloop.on('e', lambda e: (time.sleep(0.01), got.append(e.n)))\nfor i in range(20): loop.emit('e', n=i)"
    )
    s.wait_for(lambda: s.py("got == list(range(20))") == "True", 4)


@pytest.mark.parametrize("python", pythons()[:2])  # the two ways of stopping, see core/loop.py
def test_cancel_stops_a_running_handler(lane, python, tmp_path):
    s = lane(python=python)
    s.py("""import asyncio, threading
got = []
def stuck(e):
    while True:
        try:
            while True: pass
        except BaseException: pass
async def waits(e):
    try: open('awaits', 'w').close(); await asyncio.sleep(60)
    finally: got.append('end')
hs = [loop.on('a', stuck), loop.on('a', lambda: bash('echo $$ > pid; sleep 60')), loop.on('a', waits)]
loop.emit('a')""")
    s.wait_for(
        lambda: (
            (tmp_path / "awaits").exists()
            and (tmp_path / "pid").exists()
            and (tmp_path / "pid").read_text().strip()
        )
    )
    s.py("loop.rules.drop(lambda r: any(r is h for h in hs))")
    s.wait_for(
        lambda: (
            s.py("got, [t.name for t in threading.enumerate() if t.name == 'lane-handler']")
            == "(['end'], [])"
        ),
        8,
    )
    s.wait_for(lambda: not os.path.exists("/proc/" + (tmp_path / "pid").read_text().strip()), 4)
    assert s.py("from lane.live import attention\nloop.failed, attention.inbox") == "([], [])"


def test_a_handler_does_not_start_itself(lane):
    s = lane()
    s.py(
        "n, ended = 0, []\ndef f(e):\n    global n\n    n += 1; bash('true'); bg(bash, 'true'); bg(lambda: bg(bash, 'true').wait()).wait(); ended.append(1)\nloop.on('job.exit', f)\nj = bg(bash, 'true')"
    )
    s.wait_for(lambda: s.py("ended") == "[1]")
    time.sleep(0.4)
    assert s.py("n") == "1"


# -- found in review ----------------------------------------------------------------------------------------------------------------


def test_a_failed_job_that_was_looked_at_once_is_not_told_again(lane):
    s = lane()
    assert s.py("r = bg(bash, 'exit 8').wait()") == "[`exit 8` ended with exit 8]"
    assert s.py("j = bg(bash, 'exit 7')\nr = j.wait(); r2 = j.wait()\nr2.ok") == "False"
    assert (
        s.py("j = bg(bash, 'sleep 60')\nj.stop(); j.stop(); r = j.wait()") == "[ok, no output]"
    )  # you ended it yourself
    assert s.py("[j.wait().ok for j in [bg(bash, 'exit 1'), bg(bash, 'exit 2')]]") == "[False, False]"
    s.turn("go")
    assert "ended with" not in s.messages[1]["content"]


def test_a_stopped_command_leaves_no_process(lane):
    s, t = lane(), f"71.{time.time_ns() % 10**9}"
    scripts = [f"set -m; sleep {t} & sleep {t}", f"trap '' INT TERM; sleep {t}"]
    if shutil.which("timeout"):
        scripts.append(f"timeout {t} sleep {t}")
    for script in scripts:
        assert "stopped after 0.3s" in s.py(f"bash({script!r}, timeout=0.3)")
        s.wait_for(lambda: not there(t), 4)


def test_a_session_that_ends_does_not_go_on_with_its_turn(lane):
    s = lane([{"bash": "sleep 60"}, "done"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: "sleep 60" in s.py("me.jobs"))
    s.py("""j = bg(bash, "trap '' INT TERM; sleep 60")""")  # takes longer to stop
    time.sleep(0.2)
    s.wire.send("exit"), s.proc.wait(5), time.sleep(0.2)
    assert len(s.requests) == 1 and results(s) == []


# -- texts and values ---------------------------------------------------------------------------------------------------------------


def test_a_t_string_writes_values_into_heredocs_as_they_are(lane):
    s = lane()
    if s.py("import sys; sys.version_info >= (3, 14)") != "True":
        pytest.skip("needs Python 3.14")
    assert (
        s.py(r"""
wrong, v = [], "a \"b\" 'c' $HOME `id` \\"
for t, want in [
    (t"cat <<EOF\nx={v};\nEOF\nprintf '%s|' {v}", f"x={v};\n{v}|"), (t"cat <<'EOF'\nx={v};\n$HOME\nEOF\nprintf '%s|' {v}", f"x={v};\n$HOME\n{v}|"),
    (t"cat <<-X | cat # it's\n\t{v}\n\tX\nprintf '%s|' {v}", f"{v}\n{v}|"), (t"cat <<A\n$(printf '%s.' {v} \"{v}\") '{v}'\nA", f"{v}.{v}. '{v}'\n"),
    (t"x=$(cat <<A\n{v}\nA\n); printf '%s|' \"$x\" {v}", f"{v}|{v}|"), (t"x=2; echo $((x << x)) {v}\nprintf '%s|' {v}", f"8 {v}\n{v}|"),
    (t"cat <<<{v}; cat <<A\n{['p', 'q']} {['p']!r}\nA", f"{v}\np q ['p']\n"),
]:
    if bash(t).stdout != want: wrong.append((want, bash(t).stdout))
wrong""")
        == "[]"
    )
    assert (
        s.py(
            r"""v = 'x y'; bash(t"printf '%s|' $'it\\'s' {v} $'{v}'"), bash(t"(# don't\nprintf '%s|' {v})")"""
        )
        == """("it's|x y|x y|", 'x y|')"""
    )
    assert "a value has the line EOF" in s.py(
        """x = 'a\\nEOF\\ntouch oops'; bash(t"cat <<'EOF'\\n{x}\\nEOF")"""
    )
    # a t-string in another one is a part of the script, and whatever can be iterated is several words
    assert (
        s.py(
            """v = 'a b'; c = t"printf '%s,' {v}"; bash(t'{c} | cat; {c}'), bash(t"printf '%s,' {(x for x in ['a', 'b c'])} {({'k k': 1}).keys()}")"""
        )
        == "('a b,a b,', 'a,b c,k k,')"
    )


# -- %%bash cells -------------------------------------------------------------------------------------------------------------------


def test_the_last_bash_cell_hands_on_its_folder_and_variables(lane, tmp_path):
    (tmp_path / "sub").mkdir()
    gate = "until [ -e {} ]; do sleep .05; done; ".format
    s = lane(
        [
            {"bash": f"cd sub; export V=slow; {gate('../a')}", "wait": 0.1},
            "waiting",
            "ok",
            {"bash": f"cd ..; export V=late; {gate('b')}", "wait": 0.1},
            {"bash": "export V=quick"},
            "waiting",
            "ok",
            {"bash": gate("../c") + "export A=1"},
            "ok",
        ]
    )
    s.turn("go")
    (tmp_path / "a").touch()
    told(s, "finished]")
    assert s.run("bash", "echo $V ${PWD##*/}") == "slow sub"
    s.turn("again")
    (tmp_path / "b").touch()
    s.wait_for(lambda: str(s.messages).count(" finished]") == 2)
    assert s.run("bash", "echo $V ${PWD##*/}") == "quick sub"  # another ran since
    s.wire.send("user", text="go")
    s.wait_for(lambda: s.blocks and "../c" in str([*s.blocks.values()]) and len(s.requests) == 8)
    s.run("bash", "ls")  # that the user has looked around meanwhile does not count
    (tmp_path / "c").touch()
    s.wait_for(lambda: s.messages[-1]["content"] == "ok" and len(results(s)) == 4)
    assert s.run("bash", "echo $V $A") == "quick 1"


def test_a_command_may_delete_the_folder_of_the_session(lane, tmp_path):
    """As `git clean -dfx` does."""
    s = lane()
    (
        s.py("edit(me.folder / 'kit.py', 'def bash(', 'mine = 41\\n\\n\\ndef bash(')"),
        s.run("bash", "export V=1; mkdir -p sub; cd sub"),
    )
    assert (
        s.py("print('seen'); r = bash('rm -r .lane; echo out'); print('more')")
        == "[output is missing: its file was deleted]"
    )
    assert (
        s.py("mine, r.ok, bash('echo again'), 'mine = 41' in (me.folder / 'kit.py').read_text()")
        == "(41, False, 'again', True)"
    )
    assert (
        s.run("bash", "echo gone; rm -r .lane")
        == "[exit 0; its output is missing: No such file or directory]"
    )
    assert s.run("bash", "echo $PWD") == str(tmp_path)


def test_odd_scripts_hand_on_their_folder_and_variables_too(lane, tmp_path):
    (tmp_path / "sub").mkdir(), (tmp_path / "x.env").write_text("KEY=1\n")
    s = lane()
    s.run("bash", "set -a; . ./x.env"), s.run("bash", "export V=1; cd sub")
    assert (
        s.run("bash", "echo $KEY [$V] ${PWD##*/}; env | grep ^__[a-z]; cd - >/dev/null; pwd")
        == f"1 [1] sub\n{tmp_path}"
    )
    assert (
        s.run("bash", "(exit 3) | cat") == "[exit 3 before the pipe]"
        and s.py("bash('(exit 3) | cat').ok") == "False"
    )
    if sys.platform == "linux":  # a name that is not UTF-8
        s.run("bash", "mkdir $'a\\xff'; cd $'a\\xff'; export V=2")
        assert s.run("bash", "cd ..; echo $V; ls -d a*").startswith("2\na")
    assert s.run("bash", "set -x; echo a") == "++ echo a\na"  # nothing of lane's own


# -- cells ---------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("python", pythons()[:2])
def test_a_cell_that_replaces_stdout_does_not_make_the_next_ones_blind(lane, python):
    s = lane(python=python)
    for code in (
        "sys.stdout = sys.__stdout__",
        "sys.stdout = sys.stderr = io.StringIO(); 1/0",
        "sys.stdout.close()",
        "sys.stdout = None",
    ):
        out = s.py(f"import io, sys\n{code}")
        assert "ZeroDivisionError" in out or "1/0" not in code
        assert s.py("print('seen'); 5") == "seen\n5", code
    assert (
        s.py(
            "import sys; sys.stdout.buffer.write(b'raw\\n'); sys.stdout.reconfigure(encoding='utf-8'); print('text'); sys.stdout.writelines(['a\\n', 'b\\n'])"
        )
        == "raw\ntext\na\nb"
    )


@pytest.mark.parametrize("python", pythons()[:2])
def test_cells_at_the_same_time_keep_their_output_apart(lane, python):
    s = lane(python=python)
    s.py("import time\n%time 1")
    assert (
        s.py(
            """from lane.live import cells
bad = []
for r in range(10):
    cs = [cells.Cell(f"[][{i}]" if i % 2 else f"print('p{i}'); time.sleep(0.001); f'v{i}'") for i in range(6)]
    for i, c in enumerate(cs):
        c.done.wait(10)
        if ("IndexError" not in c.out or f"[][{i}]" not in c.out) if i % 2 else c.out != f"p{i}\\n'v{i}'\\n": bad.append(c.out)
bad""",
            40,
        )
        == "[]"
    )


def test_errors_that_do_not_end_a_cell_are_shown(lane, tmp_path):
    (tmp_path / "w.py").write_text("print('in w')\n1/0\n")
    s = lane()
    out = s.py("%run w.py")
    assert "in w" in out and "w.py:2" in out and out.count("ZeroDivisionError") == 1
    assert "ValueError: no repr" in s.py("class Q:\n    def __repr__(self): raise ValueError('no repr')\nQ()")
    ended = s.py("print([j.status for j in me.jobs.values() if j.kind == 'cell' and not j.running])")
    assert ended == "['exit 1', 'exit 1']"
    bad = "class E(Exception):\n    def __str__(self): return self.nope\ndef f(): raise ValueError('x') from E()"
    assert "E" in s.py(f"{bad}\nraise E()") and "ValueError: x" in s.py("f()")
    assert s.py("j = bg(f); j.done.wait(5), j.running") == "(True, False)"  # a cell or function always ends
    if s.py("import sys; sys.version_info >= (3, 11)") == "True":
        assert "  ValueError: boom" in s.py(
            "import asyncio\nasync def f(): raise ValueError('boom')\nasync with asyncio.TaskGroup() as g: g.create_task(f())"
        )
    assert s.py("1/0").count("ZeroDivisionError") == 1 and s.py("import sys; sys.exit(3)").splitlines()[
        1:
    ] == ["SystemExit: 3"]


def test_cells_keep_their_event_loop_beside_an_async_job(lane):
    s = lane()
    s.py("import asyncio\nasync def poll():\n    while True: await asyncio.sleep(0.05)\nj = bg(poll)")
    s.py(
        "async def work(): await asyncio.sleep(0.1); return 'done'\nt = asyncio.create_task(work()); await asyncio.sleep(0)"
    )
    assert s.py("await t") == "'done'"


def test_your_functions_come_back_after_a_reset(lane):
    s = lane()
    s.py("%reset -f"), s.py("del edit")
    assert s.py("bash('echo a'), me.name, callable(edit)") == "('a', 'main', True)"
    s.py("def bash(x): return 'mine'")
    assert s.py("bash('echo a')") == "'mine'"


# -- stopping what a cell has started itself --------------------------------------------------------------------------------------------


def stopped(s, begun=None):
    """Stopped once it has begun: the cell makes a file of this name, unless something else shows it."""
    s.wire.send("user", text="go")
    s.wait_for(begun or (s.tmp / "begun").exists, 20)
    time.sleep(0.1)  # now it waits
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 6)


@pytest.mark.parametrize(
    "code",
    [
        "bash('sleep TIME; sleep TIME')",
        "subprocess.run('trap \"\" INT; sleep TIME; sleep TIME', shell=True)",
        "with P(2) as p: list(p.map(os.system, ['sleep TIME'] * 9))",
        "p = subprocess.Popen(['sleep', 'TIME'])\nwhile p.poll() is None: time.sleep(0.05)",
    ],
)
def test_stop_ends_the_processes_that_a_cell_waits_for(lane, code):
    t = f"72.{time.time_ns() % 10**9}"
    s = lane(
        [
            {
                "python": "import os, subprocess, time\nfrom concurrent.futures import ThreadPoolExecutor as P\nj = bg(bash, 'sleep 60')\n"
                + code.replace("TIME", t)
            },
            "never",
        ]
    )
    stopped(s, lambda: there(t))
    s.wait_for(lambda: not there(t), 4)
    assert (
        s.py("[j.kind for j in me.jobs.running() if j.name in 'c1 b1']") == "['shell']"
    )  # what bg() started goes on


def test_a_pool_of_a_stopped_cell_can_be_used_again(lane):
    code = """import time
from concurrent.futures import ThreadPoolExecutor as P
from multiprocessing.pool import ThreadPool
a, b = P(1), ThreadPool(1)
a.submit(int).result(), b.apply(int)
open("begun", "w").close(); time.sleep(1.5)"""
    s = lane([{"python": code}, "never"])
    stopped(s)
    s.wait_for(lambda: s.py("me.jobs['c1'].running") == "False")
    s.py("me.jobs['c1'].ended -= 2")  # for so long after a stop bash() refuses in its threads
    assert s.py("a.submit(bash, 'echo a').result(5), b.apply_async(bash, ('echo b',)).get(5)") == "('a', 'b')"


def test_a_call_that_does_not_stop_is_not_called_ok(lane):
    s = lane(
        [
            {
                "python": "import time; j = bg(bash, 'until [ -e go ]; do sleep .05; done', name='build'); open('begun', 'w').close(); time.sleep(6)"
            },
            "seen",
            "seen",
        ]
    )
    stopped(s)
    assert "[stopped by the user]" in results(s)[0] and "ok, no output" not in results(s)[0]
    (s.tmp / "go").touch()
    told(s, "[shell build finished]")  # the end of a job does not wait for it
    assert s.py("me.jobs['c1'].running") == "True"


WORK = """def work():
    while True: q.get(); time.sleep(0.05); q.task_done()
q = queue.Queue()
for i in range(400): q.put(i)
for i in range(2): threading.Thread(target=work, daemon=True).start()
q.join()"""


@pytest.mark.parametrize(
    "python,wait",
    [
        *(pytest.param(*p.values, "queue.Queue().get()", id=f"get-{p.id}") for p in pythons()[:2]),
        pytest.param(None, WORK, id="join"),
    ],
)
def test_stop_ends_a_cell_that_waits_for_its_threads(lane, python, wait):
    s = lane(
        [{"python": f"import queue, threading, time\nopen('begun', 'w').close()\n{wait}"}, "never"],
        python=python,
    )
    stopped(s)
    assert s.py("me.jobs['c1'].running") == "False" and "[stopped by the user]" in results(s)[0]


@pytest.mark.parametrize(
    "first,then",
    [
        ("", "with P(2) as p: list(p.map(run, range(20)))"),
        ("p = P(2)\np.submit(int).result()", "list(p.map(run, range(20)))"),
    ],
    ids=["own", "of an earlier cell"],
)
def test_stop_reaches_the_workers_of_a_pool(lane, tmp_path, first, then):
    s = lane([{"python": then}, "never"])
    s.py(
        f"from concurrent.futures import ThreadPoolExecutor as P\ndef run(i): bash('echo $1 >> ran; sleep 60', i)\n{first}"
    )
    ran = lambda: (tmp_path / "ran").exists() and (tmp_path / "ran").read_text().split()
    stopped(s, lambda: len(ran() or []) == 2)
    s.wait_for(lambda: s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]", 4)
    time.sleep(0.2)
    assert sorted(ran()) == ["0", "1"]  # those that waited for their turn do not begin


def test_a_thread_that_a_library_may_need_outlives_a_stop(lane):
    code = "import queue, threading, time\nq, got = queue.Queue(), []\ndef io():\n    while True: got.append(q.get())\nthreading.Thread(target=io, daemon=True).start()\nopen('begun', 'w').close()\nwhile True: time.sleep(0.05)"
    s = lane([{"python": code}, "never"])
    stopped(s)
    assert "[stopped by the user]" in results(s)[0] and s.py("q.put(1); time.sleep(0.2); got") == "[1]"


def test_arguments_that_the_script_does_not_use_are_an_error(lane, tmp_path):
    s = lane()
    (tmp_path / "f.txt").write_text("hello\n"), (tmp_path / "say.sh").write_text('echo "$1"\n')
    for call in ("bash('cat', 'f.txt')", "bash('git', 'status')", "bg(bash, 'cat', 'f.txt')"):
        assert "TypeError: the script does not use its arguments" in s.py(call)
    for script in (
        'echo "$1"',
        "for x; do echo $x; done",
        ". ./say.sh",
        "true; source ./say.sh",
        "echo ${1}",
        "echo $@",
    ):
        assert s.py(f"bash({script!r}, 'x')") == "x", script


def test_a_call_that_did_not_work_does_not_look_as_if_it_did(lane):
    s = lane()

    def state():
        return [b["state"] for b in s.blocks.values() if b["kind"] == "tool"][-1]

    for code, how in {
        "1/0": "failed",
        "1 +": "failed",
        "1": "done",
        "%%bash\nexit 3": "failed",
        "%%bash\ntrue": "done",
        "print('[exit 3]')": "done",
        "%%bash\necho '[exit 3]'": "done",
        "print(1)\nraise ValueError('no')": "failed",
        "bash('exit 3').returncode": "done",
    }.items():
        s.run("python", code)
        assert (code, state()) == (code, how)


def test_what_a_cell_defines_and_multiprocessing_does_not_know_is_said_in_a_line(lane):
    s = lane(
        [
            {
                "ipython": "def sq(x): return x\nfrom concurrent.futures import ProcessPoolExecutor\nimport multiprocessing\nwith ProcessPoolExecutor(2, multiprocessing.get_context('spawn')) as p: list(p.map(sq, [1]))"
            },
            "a",
        ]
    )
    s.turn("go", 60)
    out = s.messages[-2]["content"]
    assert (
        "do not know `sq` from a cell" in out and "_ForkingPickler" not in out and "BrokenProcessPool" in out
    )


def test_what_stands_between_tracebacks_of_workers_stays():
    from lane.live.hints import workers

    trace = "Process P-1:\nTraceback (most recent call last):\n  File x\nAttributeError: module '__main__' has no attribute 'sq'\n"
    other = "Traceback (most recent call last):\n  File y\nValueError: mine\n"
    out = workers(other + trace + "epoch 1\n" + trace + "epoch 2\n")
    assert out.startswith(other + "[processes") and out.endswith("]\nepoch 1\nepoch 2\n")


def test_a_cell_is_stopped_whose_pool_waits_for_a_worker_that_is_gone(lane):
    s = lane()
    s.py(
        "import multiprocessing, time, types\nlock = multiprocessing.Lock(); lock.acquire()\n"
        "def _help_stuff_finish(inqueue): inqueue._rlock.acquire()\n"
        "j = bg(_help_stuff_finish, types.SimpleNamespace(_rlock=lock))"
    )
    assert s.py("time.sleep(0.2); j.stop().status") == "'stopped'"


def test_a_process_that_replaces_another_wakes_if_timers_are_gone(lane):
    s = lane(["set again"], restarted="it ended", wake=True, lost=["timer look (every 600 s)"])
    told(s, "[ended with the old one: timer look (every 600 s)]")
    s.wait_for(lambda: s.messages[-1]["content"] == "set again")
