"""bash() that waits, bg() that does not, and handlers that may call both."""

import os
import shutil
import time
from pathlib import Path

import pytest
from conftest import linux, pythons


def told(s, text, timeout=6):
    s.wait_for(lambda: any(m["role"] == "user" and text in m["content"] for m in s.messages), timeout)


def results(s):
    return [m["content"] for m in s.messages if m["role"] == "tool"]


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


@pytest.mark.parametrize(
    "code",
    ["for f in bash('echo a'): pass", "list(bash('echo a'))", "a, b = bash('echo a')", "[*bash('echo a')]"],
)
def test_iterating_the_text_names_lines(lane, code):
    assert "TypeError: this is one string: iterate .lines" in lane().py(code)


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
    assert (
        s.py("r = j.wait(); r.out.lines, r.stdout.lines, r.lines") == "(['a', 'b'], ['a', 'b'], ['a', 'b'])"
    )
    assert "no 'b1'; the latest are " in (said := s.py("me.jobs['b1']")) and ", y, z" in said


def test_the_error_of_a_failed_command_comes_whole(lane):
    """Cut in the middle of a line, it made agents run the command a second time to see all of it."""
    s = lane()
    text = s.py(
        """r = bash("for i in 1 2 3 4 5 6 7 8; do echo line $i of a traceback with a rather long path in it >&2; done; exit 1")\n1"""
    )
    assert (
        text.count("of a traceback with a rather long path in it") == 8
        and "ended with exit 1: line 1 of" in text
    )
    text = s.py("""r = bash("seq 1000 1999 >&2; exit 1")\n1""")
    assert "1000\n1001\n" in text and "lines, " in text and text.endswith("1998\n1999]") and len(text) < 1500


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
    assert s.py("r = bg(bash, 'exit 8').wait()") == "[`exit 8` ended with exit 8]"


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
    assert (
        s.py(
            "len(bash('cat', input='x' * 3_000_000)), len(bash('cat', input=('y' * 9 for _ in range(100_000))).lines)",
            20,
        )
        == "(3000000, 100000)"
    )
    assert (
        s.py("bash('[ -p /dev/stdin ] && echo pipe || wc -c').split()") == "['0']"
    )  # else rg would search stdin
    for script in ("cat", "cat; sleep 20"):
        assert "ZeroDivisionError" in s.py(f"r = bash('{script}', input=(1 / x for x in [1, 0]))")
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
    out = s.py("bash('echo $$ > pid; echo so far; echo err >&2; sleep 60', timeout=0.4)")
    assert "TimeoutError: stopped after 0.4s: so far\nerr" in out
    assert (
        s.py(
            "import os; os.path.exists('/proc/' + open('pid').read().strip()), [j for j in me.jobs.running() if j.kind == 'shell']"
        )
        == "(False, [])"
    )
    assert (
        "stopped after 200ms: no output" in s.py("bash('sleep 60', timeout='200ms')")
        and s.py("bash('echo a', timeout='5m')") == "a"
    )


@pytest.mark.parametrize(
    "call,text",
    [
        (
            "bash('ls', background=True)",
            "TypeError: bash() got an unexpected keyword argument 'background'\n[bash() waits; to go on without waiting use bg(bash, script, name=…)]",
        ),
        ("bash('make', check=True)", "[a failure does not raise; use .ok]"),
        (
            "bash('ls', capture_output=True)",
            "[not needed: bash() returns stdout as a str, which has .stderr too]",
        ),
        ("bash('npm run dev', name='dev')", "use bg(bash, script, name=…)"),
        ("bash('cat', stdin='x')", "[use input=]"),
        ("bash('run', env={'A': '1'})", '[as in any script: X="$1" command]'),
        ("bash('rg $pat', pat='x')", """[values are arguments: bash('rg "$1"', x)]"""),
        (
            "bg(bash, 'sleep 1', check=True)",
            "bash() got an unexpected keyword argument 'check'\n[a failure does not raise; use .ok]",
        ),
        ("bash(['ls', '-l'])", """a script is text, not a list: bash('ls "$1"', folder)"""),
        ("bg(5)", "'int' object is not callable"),
    ],
)
def test_mistakes_say_what_to_write(lane, call, text):
    s = lane()
    assert text in s.py(call) and s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]"


def test_old_code_is_told_the_new_form(lane):
    s = lane()
    for code, text in {
        "bash('echo a').wait().out": "bash() has waited already and returned the output itself; bg(bash, script) gives a job",
        "bash('echo a').text": "it is the text itself; .stdout is the same with the newline",
        "bash('echo a').code": "use .returncode",
        "bash('echo a').grep('a')": "for l in x.lines",
        "bash('echo a').lines()": ".lines is a list, without ()",
        "','.join(bash('echo a'))": "use .lines of the result",
        "bg(bash, 'echo a').lines": "use .out.lines",
        "bg(bash, 'echo a').kill()": "use .stop()",
        "bg(len, 'ab').result": ".wait() for the result",
        "bg(bash, 'echo a').result": ".wait() for the result",
        "bg(len, 'ab').wait().result": ".wait() of a job gives the result itself",
        "sh('ls')": "[use bash(script)]",
    }.items():
        assert text in s.py(code), code


# -- waiting, moving to the background, stopping -----------------------------------------------------------------------


def test_nothing_is_left_of_a_command_that_was_waited_for(lane):
    s = lane()
    s.py("r = [bash('echo a; echo b >&2') for i in range(5)]")
    assert (
        s.py(
            "import os\n[j for j in me.jobs.values() if j.kind == 'shell'], [f for f in os.listdir(me.folder / 'out') if f[0] == 'b']"
        )
        == "([], [])"
    )


def test_a_cell_that_waits_moves_to_the_background_and_goes_on(lane):
    s = lane(
        [{"python": "r = bash('sleep 0.8; echo built'); print(r, 'done')", "wait": 0.2}, "waiting", "ok"]
    )
    s.turn("go")
    assert "in the background as me.jobs['c1']" in results(s)[0]
    told(s, "[cell c1 finished]\nbuilt done")
    assert (
        s.py("c = me.jobs['c1'].wait(); str(c), c.lines, c.out == c.stdout == c")
        == "('built done\\n', ['built done'], True)"
    )


def test_stopping_the_cell_stops_its_command(lane, tmp_path):
    s = lane([{"python": "bash('echo $$ > pid; sleep 60')"}, "never"])
    s.wire.send("user", text="go")
    s.wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text().strip())
    s.wire.send("stop")
    s.wait_for(lambda: any(m["op"] == "status" and m["status"] == "stopped" for m in s.sent), 6)
    pid = (tmp_path / "pid").read_text().strip()
    s.wait_for(lambda: not os.path.exists(f"/proc/{pid}"), 4)
    s.wait_for(lambda: s.py("[j for j in me.jobs.values() if j.kind == 'shell']") == "[]", 4)


def test_wait_and_timeout_of_the_tool(lane):
    s = lane(
        [
            {"bash": "echo a; sleep 60", "timeout": 0.3},
            {"bash": "echo b; sleep 60", "wait": 0.1, "timeout": 0.8, "name": "slow"},
            "waiting",
            "ok",
        ]
    )
    s.turn("go")
    assert (
        results(s)[0] == "a\n[stopped after 0.3s]" and "in the background as me.jobs['slow']" in results(s)[1]
    )
    told(s, "[shell slow was stopped after 0.8s]")
    assert [b["state"] for b in s.blocks.values() if b["kind"] == "tool"][0] == "failed"


# -- bg() -------------------------------------------------------------------------------------------------------------------


def test_bg_runs_beside_you_and_tells_its_end(lane):
    s = lane(["one", "two", "three"])
    t = time.time()
    assert (
        "<shell b1: running"
        in s.py("j = bg(bash, 'sleep 0.6; echo built; echo e >&2; exit 1', name='b1'); j")
        and time.time() - t < 0.5
    )
    told(s, "[shell b1 ended with exit 1]\nbuilt\ne")
    assert s.py("r = j.wait(); r, r.stderr, r.returncode, j.out") == "('built', 'e\\n', 1, 'built\\ne\\n')"
    s.py("def add(a, b): print('adding'); return a + b\nbg(add, 1, b=2)")
    told(s, "[function add finished]\nadding\n3")
    s.py("async def later(): return 'async'\nbg(later)")
    told(s, "[function later finished]\n'async'")


def test_bg_takes_a_function(lane):
    s = lane()
    assert "TypeError: 'str' object is not callable" in s.py("bg('echo a')")
    assert (
        s.py(
            "import time\nj = bg(bash, 'echo $1; sleep 9', 'one', name='x'); time.sleep(0.4); print(j.out, j.kind, j.status); j.stop(); None"
        )
        == "one\n shell running"
    )
    assert s.py("def bash2(x): return bash(x)\nbg(bash2, 'echo two').wait()") == "two"


def test_an_end_that_you_did_not_cause_is_told(lane):
    s = lane(["one", "two"])
    s.py("j = bg(bash, 'cat', input=(1 / x for x in [1, 0]))")
    told(s, "was stopped because input= raised ZeroDivisionError: division by zero]")
    (
        s.py("j = bg(bash, 'sleep 60', name='dev')"),
        s.py("me.jobs['dev'].stop(quiet=False)"),
    )  # the user, in the interface
    told(s, "[shell dev was stopped by the user]")
    s.py("def f():\n    while True: pass\nbg(f)"), s.py("me.jobs['f'].stop(quiet=False)")
    told(s, "[function f was stopped by the user]")
    assert s.py(
        "j = bg(bash, 'sleep 60'); j.stop(); r = j.wait(); r, r.ok"
    ) == "('', False)" and "stopped" in s.py("j")


def test_what_you_stop_reads_stopped_however_it_ends(lane):
    s = lane()
    s.py("""import time
j = bg(bash, 'trap "echo bye; exit 0" INT; echo on; while :; do sleep 0.05; done', name='x')
while not j.out: time.sleep(0.01)
j.stop(); None""")
    assert s.py("r = j.wait(); str(r), r.ok, j.status, j.returncode") == "('on\\nbye', False, 'stopped', 0)"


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
                "python": "import time\njs = [bg(bash, 'sleep 0.1; echo $1', i) for i in range(5)]\ntime.sleep(0.5)\n[j.wait() for j in js]"
            },
            {"python": "bg(bash, 'true', name='quick'); time.sleep(0.4)"},
            "ok",
            "seen",
        ]
    )
    s.turn("go")
    assert results(s)[0] == "['0', '1', '2', '3', '4']"
    s.wait_for(lambda: "[shell quick finished]" in str(s.messages))
    assert str(s.messages).count(" finished]") == 1


def test_a_cell_in_the_background_does_not_hide_the_end_of_a_job_it_does_not_wait_for(lane):
    s = lane(
        [
            {
                "python": "import time\nbg(bash, 'exit 3', name='train')\nwhile True: time.sleep(0.1)",
                "wait": 0.6,
            },
            "waiting",
            "seen",
        ]
    )
    s.turn("go")
    told(s, "[shell train ended with exit 3]")
    assert "c1" in s.py("me.jobs.running()")


def test_a_cell_in_the_background_that_waits_for_its_jobs_is_told_once(lane):
    s = lane(
        [
            {
                "python": "js = [bg(bash, f'sleep {x}') for x in (1, 0.6, 0.8)]\nfor j in js: j.wait()\nprint('all')",
                "wait": 0.3,
            },
            "waiting",
            "seen",
        ]
    )
    s.turn("go")
    told(s, "[cell c1 finished]\nall")
    assert str(s.messages).count(" finished]") == 1


def test_two_waits_that_give_up_leave_the_job_to_be_told(lane):
    s = lane(["seen"])
    s.py("j = bg(bash, 'sleep 1.2; exit 4', name='two')\nfor t in (0.3, 0.5): bg(j.wait, t, name='w')")
    told(s, "[shell two ended with exit 4]")


def test_an_agent_and_a_job_of_one_name_are_both_told(lane):
    s = lane()
    s.py(
        "from lane.live import attention as A, agents\na = agents.Agent('tests', ''); j = bg(bash, 'true', name='tests'); j.wait()\nA.put('of the agent', about=a); A.put('of the job', about=j)"
    )
    assert s.py("A.drop(j); [x['text'] for x in A.inbox]") == "['of the agent']"
    assert s.py("A.put('of the job', about=j); A.drop(a); [x['text'] for x in A.inbox]") == "['of the job']"


def test_jobs_may_begin_in_a_loop_over_the_jobs(lane):
    s = lane()
    s.py("a = bg(bash, 'exit 1', name='a'); b = bg(bash, 'exit 2', name='b'); a.wait().ok, b.wait().ok")
    assert (
        s.py("for j in me.jobs:\n    if j.returncode: print(j.name); bg(bash, 'true', name=f'{j}2').wait()")
        == "a\nb"
    )


def test_what_a_program_prints_beside_a_function_goes_to_the_cell(lane):
    s = lane()
    assert (
        s.py(
            "import subprocess, time\nw = bg(time.sleep, 2); time.sleep(0.2)\nsubprocess.run(['echo', 'hi']); time.sleep(0.2)"
        )
        == "hi"
    )


def test_wait_with_a_timeout_only_stops_waiting(lane):
    s = lane()
    out = s.py("j = bg(bash, 'echo a; sleep 60', name='dev')\nj.wait(timeout=0.3)")
    assert (
        "TimeoutError: dev still runs after 0.3s; only the waiting has ended. .out has its output so far"
        in out
    )
    assert s.py("j.running, j.out, j.stop() is j, j.running") == "(True, 'a\\n', True, False)"
    time.sleep(0.3)
    assert s.py("from lane.live import attention\nattention.inbox") == "[]"  # you ended it yourself
    assert "[dev still runs; the new job is dev-2]" in s.py(
        "a = bg(bash, 'sleep 60', name='dev'); b = bg(bash, 'sleep 60', name='dev')"
    )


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


def test_both_streams_arrive_in_order_and_by_line(lane):
    s = lane(["seen", "seen"])
    s.py(
        "got = []\nj = bg(bash, 'for i in 1 2 3; do echo o$i; sleep .15; echo e$i >&2; sleep .15; done; printf par; sleep 0.6; echo tial')\nj.on_line('.', got.append)"
    )
    s.wait_for(lambda: s.py("j.out").endswith("par'"), 5)
    assert (
        s.py("r = j.wait(); print(r.lines, r.stderr.split(), j.out.split())")
        == "['o1', 'o2', 'o3', 'partial'] ['e1', 'e2', 'e3'] ['o1', 'e1', 'o2', 'e2', 'o3', 'e3', 'partial']"
    )
    s.wait_for(lambda: s.py("got") == "['o1', 'e1', 'o2', 'e2', 'o3', 'e3', 'partial']", 3)
    s.py("j = bg(bash, 'echo ERROR 5; sleep 60', name='dev').on_line('ERROR', wake)")
    told(s, "ERROR 5")
    assert "a function that gets the line" in s.py("j.on_line('ERROR', 'look')")
    s.py("j.stop()")


def test_a_line_that_has_not_ended_can_be_seen(lane, tmp_path):
    """A progress bar, or the question at which a command waits. on_line() and the lines of the other stream wait for its end."""
    s, wait = lane(), "until [ -e {} ]; do sleep .02; done; ".format
    s.py(
        f"got = []\nj = bg(bash, '{wait('a')}printf \"Overwrite? \"; {wait('b')}echo more >&2; {wait('c')}echo yes; printf 50%% >&2; {wait('d')}')\nj.on_line('.', got.append)"
    )
    file, now = Path(s.py("print(j.path)").strip()), ""
    for go, now in (("a", "Overwrite? "), ("b", "more\nOverwrite? "), ("c", "more\nOverwrite? yes\n50%")):
        (tmp_path / go).touch()
        s.wait_for(lambda now=now: file.exists() and file.read_text() == now, 5)
    s.wait_for(lambda: s.py("got") == "['more', 'Overwrite? yes']", 3)
    (tmp_path / "d").touch()
    assert s.py("j.wait(); j.out") == repr(now)
    s.wait_for(lambda: s.py("got") == "['more', 'Overwrite? yes', '50%']", 3)


def test_every_on_line_gets_the_lines_already_there(lane):
    s = lane()
    s.py(
        "import time\ngot = []\nj = bg(bash, 'echo READY; sleep 60')\nj.on_line('zz', got.append); time.sleep(0.3); j.on_line('READY', got.append)"
    )
    s.wait_for(lambda: s.py("got") == "['READY']", 3)


def test_jobs_survive_a_restart_with_both_streams(lane, tmp_path):
    s = lane()
    s.py("j = bg(bash, 'echo a; echo b >&2; sleep 2; echo c; exit 3', name='long')")
    time.sleep(0.3)
    s.proc.kill(), s.proc.wait()
    t = lane(["back"], tmp=tmp_path, restarted="test")
    told(t, "[shell long ended with exit 3]")
    assert (
        t.py(
            "r = me.jobs['long'].wait(); r.lines, r.stderr, r.returncode, sorted(me.jobs['long'].out.split())"
        )
        == "(['a', 'c'], 'b\\n', 3, ['a', 'b', 'c'])"
    )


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
        "import time\nnow = most = runs = 0\ndef work():\n    global now, most, runs\n    now += 1; runs += 1; most = max(most, now); bash('sleep 0.2'); now -= 1\nh = loop.timer(0.02, work, repeat=True)"
    )
    time.sleep(1.2)
    n, most = map(int, s.py("loop.timers.drop(lambda t: t is h); print(runs, most)").split())
    assert most == 1 and 2 <= n <= 7
    s.py(
        "got = []\nloop.on('e', lambda e: (time.sleep(0.01), got.append(e.n)))\nfor i in range(20): loop.emit('e', n=i)"
    )
    s.wait_for(lambda: s.py("got == list(range(20))") == "True", 4)


@pytest.mark.parametrize("python", pythons())
def test_cancel_stops_a_running_handler(lane, python, tmp_path):
    s = lane(python=python)
    s.py(
        "def stuck(e):\n    while True:\n        try:\n            while True: pass\n        except BaseException: pass\nh = loop.on('a', stuck); loop.emit('a')\nk = loop.on('b', lambda: bash('echo $$ > pid; sleep 60')); loop.emit('b')"
    )
    s.wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text().strip())
    s.py("loop.rules.drop(lambda r: r is h or r is k)")
    s.wait_for(
        lambda: (
            s.py("import threading; [t.name for t in threading.enumerate() if t.name == 'lane-handler']")
            == "[]"
        ),
        6,
    )
    s.wait_for(lambda: not os.path.exists("/proc/" + (tmp_path / "pid").read_text().strip()), 4)
    assert s.py("from lane.live import attention\nloop.failed, attention.inbox") == "([], [])"


def test_a_handler_does_not_start_itself(lane):
    s = lane()
    s.py(
        "n = 0\ndef f(e):\n    global n\n    n += 1; bash('true'); bg(bash, 'true'); bg(lambda: bg(bash, 'true').wait()).wait()\nloop.on('job.exit', f)\nj = bg(bash, 'true')"
    )
    time.sleep(1.5)
    assert s.py("n") == "1"


def test_async_handlers_run(lane):
    s = lane()
    s.py("got = []\nasync def f(e): got.append(e.n)\nloop.on('a', f); loop.emit('a', n=1)")
    s.wait_for(lambda: s.py("got") == "[1]", 3)


# -- found in review ----------------------------------------------------------------------------------------------------------------


def test_looking_once_at_a_result_is_enough(lane):
    s = lane()
    assert s.py("j = bg(bash, 'exit 7')\nr = j.wait(); r2 = j.wait()\nr2.ok") == "False"
    assert (
        s.py("j = bg(bash, 'sleep 60')\nj.stop(); j.stop(); r = j.wait()") == "[ok, no output]"
    )  # you ended it yourself
    assert s.py("[j.wait().ok for j in [bg(bash, 'exit 1'), bg(bash, 'exit 2')]]") == "[False, False]"
    assert s.py("r = bg(bash, 'exit 3').wait()") == "[`exit 3` ended with exit 3]"
    s.turn("go")
    assert "ended with" not in s.messages[1]["content"]


def test_two_jobs_of_one_name_are_both_told(lane):
    s = lane(["one", "two", "three"])
    s.py(
        "import time\nbg(bash, 'echo first; exit 1', name='t'); time.sleep(0.3); bg(bash, 'sleep 0.8; echo second', name='t')"
    )
    told(s, "[shell t ended with exit 1]\nfirst")
    told(s, "[shell t finished]\nsecond")


def test_a_value_that_cannot_be_shown_is_told_too(lane):
    s = lane(["one"])
    s.py("class R:\n    def __repr__(self): 1 / 0\ndef odd(): return R()\nbg(odd)")
    told(s, "[function odd finished]\n[a R that cannot be shown: ZeroDivisionError: division by zero]")


@pytest.mark.parametrize(
    "script",
    [
        pytest.param(
            "timeout T sleep T", marks=pytest.mark.skipif(not shutil.which("timeout"), reason="no timeout")
        ),
        "set -m; sleep T & sleep T",
        "trap '' INT TERM; sleep T",
        "sleep T | sleep T",
    ],
)
def test_a_stopped_command_leaves_no_process(lane, script):
    import subprocess

    s, t = lane(), f"71.{time.time_ns() % 10**9}"
    assert "stopped after 0.3s" in s.py(
        f"bash({script.replace('T ', t + ' ').removesuffix('T') + t!r}, timeout=0.3)"
    )
    s.wait_for(lambda: subprocess.run(["pgrep", "-f", f"sleep {t}$"], capture_output=True).returncode == 1, 4)


def test_a_command_that_cannot_start_leaves_no_files(lane):
    s = lane()
    s.py("bash('true', cwd='/nope')"), s.py("bash('true', input=5)"), s.py("bash('true', 'a\\0b')")
    assert s.py("import os; [f for f in os.listdir(me.folder / 'out') if f[0] == 'b']") == "[]"


def test_a_timeout_holds_after_a_restart(lane, tmp_path):
    s = lane([{"bash": "sleep 60", "wait": 0, "timeout": 1.5, "name": "slow"}, "ok"])
    s.turn("go")
    s.proc.kill(), s.proc.wait()
    told(lane(["back"], tmp=tmp_path, restarted="test"), "[shell slow was stopped after 1.5s]", 8)


@pytest.mark.parametrize("python", pythons())
def test_cancel_stops_a_coroutine_that_waits(lane, python):
    s = lane(python=python)
    s.py(
        "import asyncio, threading\ngot = []\nasync def f(e):\n    try: await asyncio.sleep(60)\n    finally: got.append('end')\nh = loop.on('a', f); loop.emit('a')"
    )
    time.sleep(0.4)
    s.py("loop.rules.drop(lambda r: r is h)")
    s.wait_for(
        lambda: (
            s.py("got, [t.name for t in threading.enumerate() if t.name == 'lane-handler']")
            == "(['end'], [])"
        ),
        5,
    )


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


def test_input_that_ends_too_early_is_no_success(lane):
    assert "SystemExit" in lane().py("def g():\n    yield 1\n    raise SystemExit(3)\nbash('cat', input=g())")


def test_names_that_are_not_utf8_and_endless_timeouts(lane):
    s = lane()
    assert (
        s.py(r"x = bash('echo \udcff', timeout=float('inf')); x, x._data, bash('echo a', timeout=10**12)")
        == r"('�', b'\xff\n', 'a')"
    )


# -- %%bash cells -------------------------------------------------------------------------------------------------------------------


def test_a_slow_bash_cell_hands_on_its_folder_unless_another_ran_since(lane, tmp_path):
    (tmp_path / "sub").mkdir()
    s = lane(
        [
            {"bash": "cd sub; export V=slow; sleep 0.5", "wait": 0.1},
            "waiting",
            "ok",
            {"bash": "cd ..; export V=late; sleep 0.8", "wait": 0.1},
            {"bash": "export V=quick"},
            "waiting",
            "ok",
        ]
    )
    s.turn("go")
    told(s, "finished]")
    assert s.run("bash", "echo $V ${PWD##*/}") == "slow sub"
    s.turn("again")
    s.wait_for(lambda: str(s.messages).count(" finished]") == 2)
    assert s.run("bash", "echo $V ${PWD##*/}") == "quick sub"


def test_a_job_that_ends_during_a_restart_is_told(lane, tmp_path):
    s = lane()
    (
        s.py(
            "bg(bash, 'sleep 0.6; echo built; exit 2', name='build'); bg(bash, 'trap \"echo clean\" EXIT; set -e; sleep 0.6; false', name='odd'); bg(bash, 'true', name='quick').wait()"
        ),
        s.run("bash", "echo old"),
    )
    s.proc.kill(), s.proc.wait(), time.sleep(0.6)
    t = lane(["back"] * 3, tmp=tmp_path, restarted="test")
    told(t, "[shell build ended with exit 2]\nbuilt")
    told(t, "[shell odd ended with an exit code that is not known]\nclean")
    assert (
        "quick" not in str(t.messages)
        and "old" not in str(t.messages[1:])
        and "kept running" not in str(t.messages)
    )
    s = lane(tmp=tmp_path)
    s.py("bg(bash, 'sleep 0.3; echo later', name='later')")
    s.proc.kill(), s.proc.wait(), time.sleep(0.4)
    u = lane(
        ["ok"], tmp=tmp_path, restarted="lane was ended", run="r2"
    )  # lane was killed, and goes on another day
    told(u, "[shell later finished]\nlater")
    v = lane(tmp=tmp_path, restarted="lane was ended", run="r3", lost=["later"])
    time.sleep(0.3)
    assert "[shell" not in str(v.sent)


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


@linux
def test_a_folder_whose_name_is_not_utf8(lane):
    s = lane()
    s.run("bash", "mkdir $'a\\xff'; cd $'a\\xff'; export V=1")
    assert s.run("bash", "cd ..; echo $V") == "1" and s.run("bash", "echo $V; ls -d a*").startswith("1\na")


def test_what_a_failed_cell_has_defined_survives_a_restart(lane, tmp_path):
    s = lane()
    s.py(
        "import json as js\ndef f(): return js.dumps(g(\n    1))\ndef g(x): return x\nprint(f(\n    1,\n    2))\ndef h(): return 'never ran'"
    )
    s.py("def h(): return 'old'"), s.py("1/0\ndef h(): return 'never ran'"), s.py("def f(:")
    s.proc.kill(), s.proc.wait()
    assert (
        lane(tmp=tmp_path, restarted="test").py(
            "for c in me.cells:\n    try: c.run()\n    except NameError: pass\nf(), h()"
        )
        == "('1', 'old')"
    )


def test_exporting_everything_does_not_end_the_hand_over(lane, tmp_path):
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


def test_what_the_user_changes_beside_a_bash_cell_counts(lane, tmp_path):
    (tmp_path / "sub").mkdir()
    s = lane([{"bash": "sleep 0.8; export A=1"}, "ok", {"bash": "sleep 0.8"}, "ok"])
    s.wire.send("user", text="go"), time.sleep(0.3)
    s.run("bash", "ls")
    s.wait_for(lambda: results(s))
    s.wire.send("user", text="go"), time.sleep(0.3)
    s.run("bash", "cd sub; export U=user")
    s.wait_for(lambda: len(results(s)) == 2)
    assert s.run("bash", "echo $A $U ${PWD##*/}") == "1 user sub"


def test_traces_show_only_the_script(lane):
    assert lane().run("bash", "set -x; echo a") == "++ echo a\na"


# -- cells ---------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("python", pythons())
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
            "import sys; sys.stdout.buffer.write(b'raw\\n'); sys.stdout.reconfigure(encoding='utf-8'); print('text')"
        )
        == "raw\ntext"
    )


@pytest.mark.parametrize("python", pythons())
def test_cells_at_the_same_time_keep_their_output_apart(lane, python):
    s = lane(python=python)
    s.py("import time\n%time 1")
    assert (
        s.py(
            """from lane.live import cells
bad = []
for r in range(25):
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
    ended = s.py("print([j.status for j in me.jobs.values() if j.status != 'running'][-2:])")
    assert ended == "['exit 1', 'exit 1']"
    assert "E" in s.py("class E(Exception):\n    def __str__(self): return self.nope\nraise E()")
    if s.py("import sys; sys.version_info >= (3, 11)") == "True":
        assert "  ValueError: boom" in s.py(
            "import asyncio\nasync def f(): raise ValueError('boom')\nasync with asyncio.TaskGroup() as g: g.create_task(f())"
        )
    assert s.py("1/0").count("ZeroDivisionError") == 1 and s.py("import sys; sys.exit(3)").splitlines()[
        1:
    ] == ["SystemExit: 3"]


def test_what_functions_print_is_kept_after_a_restart(lane, tmp_path):
    s = lane()
    out = s.py("j = bg(print, 'first'); j.wait(); print('FILE', j.path)").split("FILE ")[1].split()[0]
    s.proc.kill(), s.proc.wait()
    t = lane(tmp=tmp_path, restarted="test")
    assert (
        t.py("for i in range(3): bg(print, 'second').wait()") == "[ok, no output]"
        and open(out).read() == "first\n"
    )


def test_cells_keep_their_event_loop_beside_an_async_job(lane):
    s = lane()
    s.py("import asyncio\nasync def poll():\n    while True: await asyncio.sleep(0.05)\nj = bg(poll)")
    s.py(
        "async def work(): await asyncio.sleep(0.1); return 'done'\nt = asyncio.create_task(work()); await asyncio.sleep(0)"
    )
    assert s.py("await t") == "'done'"


@linux
def test_on_line_does_not_read_a_big_output_at_once(lane):
    s = lane()
    s.py(
        "import re\ndef most(): return int(re.search(r'VmHWM:\\s+(\\d+)', open('/proc/self/status').read())[1]) // 1024\nj = bg(bash, 'yes line | head -c 50000000; printf READY'); j.done.wait()",
        20,
    )
    before = int(s.py("got = []; most()"))
    s.py("j.on_line('READY', got.append)")
    s.wait_for(lambda: s.py("got") == "['READY']", 20)
    assert int(s.py("most()")) - before < 100


def test_your_functions_come_back_after_a_reset(lane):
    s = lane()
    s.py("%reset -f"), s.py("del edit")
    assert s.py("bash('echo a'), me.name, callable(edit)") == "('a', 'main', True)"
    s.py("def bash(x): return 'mine'")
    assert s.py("bash('echo a')") == "'mine'"


def test_what_a_thread_prints_belongs_to_the_cell_that_started_it(lane):
    first = "import threading, time\ndef f(): time.sleep(0.4); print('of the thread'); bash('exit 9')\nt = threading.Thread(target=f); t.start(); t.join(); print('first')"
    s = lane([{"python": first, "wait": 0.1}, {"python": "time.sleep(0.8); print('second')"}, "ok", "ok"])
    s.turn("go")
    s.wait_for(lambda: "[cell c1 finished]" in str(s.messages))
    second, news = (
        results(s)[1].split("[cell c1 finished]")
        if "[cell" in results(s)[1]
        else (results(s)[1], str(s.messages))
    )
    assert (
        "second" in second and "of the thread" not in second and "of the thread" in news and "exit 9" in news
    )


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
        "subprocess.run('sleep TIME; sleep TIME', shell=True)",
        "subprocess.run(['sleep', 'TIME'], capture_output=True)",
        "os.system('sleep TIME')",
        "with P(2) as p: list(p.map(os.system, ['sleep TIME'] * 9))",
        "with T(2) as p: p.map(os.system, ['sleep TIME'] * 40)",
        "p = subprocess.Popen(['sleep', 'TIME'])\nwhile p.poll() is None: time.sleep(0.05)",
    ],
)
def test_stop_ends_the_processes_that_a_cell_waits_for(lane, code):
    import subprocess

    t = f"72.{time.time_ns() % 10**9}"
    s = lane(
        [
            {
                "python": "import os, subprocess, time\nfrom concurrent.futures import ThreadPoolExecutor as P\nfrom multiprocessing.pool import ThreadPool as T\nj = bg(bash, 'sleep 60')\n"
                + code.replace("TIME", t)
            },
            "never",
        ]
    )
    there = lambda: subprocess.run(["pgrep", "-f", f"sleep {t}"], capture_output=True).returncode == 0
    stopped(s, there)
    s.wait_for(lambda: not there(), 4)
    assert (
        s.py("[j.kind for j in me.jobs.running() if j.name in 'c1 b1']") == "['shell']"
    )  # what bg() started goes on


@pytest.mark.parametrize("python", pythons())
def test_stop_ends_a_list_of_commands_in_threads(lane, python, tmp_path):
    s = lane(
        python=python,
        script=[
            {
                "python": "from concurrent.futures import ThreadPoolExecutor as P\nwith P(2) as p: list(p.map(lambda i: bash('echo $1 >> ran; sleep 60', i), range(20)))"
            },
            "never",
        ],
    )
    ran = lambda: (tmp_path / "ran").exists() and (tmp_path / "ran").read_text().split()
    stopped(s, lambda: len(ran() or []) == 2)
    time.sleep(0.3)
    assert sorted(ran()) == ["0", "1"]
    s.wait_for(lambda: s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]", 4)


@pytest.mark.parametrize("python", pythons())
def test_a_pool_of_a_stopped_cell_can_be_used_again(lane, python):
    code = """import time
from concurrent.futures import ThreadPoolExecutor as P
from multiprocessing.pool import ThreadPool
a, b = P(1), ThreadPool(1)
a.submit(int).result(), b.apply(int)
open("begun", "w").close(); time.sleep(1.5)"""
    s = lane([{"python": code}, "never"], python=python)
    stopped(s)
    s.wait_for(lambda: s.py("me.jobs['c1'].running") == "False")
    s.py("me.jobs['c1'].ended -= 2")  # for so long after a stop bash() refuses in its threads
    assert s.py("a.submit(bash, 'echo a').result(5), b.apply_async(bash, ('echo b',)).get(5)") == "('a', 'b')"


def test_a_call_that_does_not_stop_is_not_called_ok(lane):
    s = lane(
        [
            {
                "python": "import time; j = bg(bash, 'sleep 1; echo built', name='build'); open('begun', 'w').close(); time.sleep(8)"
            },
            "seen",
            "seen",
            "seen",
        ]
    )
    stopped(s)
    assert "[stopped by the user]" in results(s)[0] and "ok, no output" not in results(s)[0]
    s.turn("and?")
    assert (
        "[shell build finished]" in str(s.messages) and s.py("me.jobs['c1'].running") == "True"
    )  # the end of a job does not wait for it


@pytest.mark.parametrize("python", pythons())
@pytest.mark.parametrize(
    "wait",
    [
        "queue.Queue().get()",
        "threading.Event().wait()",
        "T(4).map(lambda i: time.sleep(0.1), range(400))",
        """
def work():
    while True: q.get(); time.sleep(0.05); q.task_done()
q = queue.Queue()
for i in range(400): q.put(i)
for i in range(2): threading.Thread(target=work, daemon=True).start()
q.join()""",
    ],
)
def test_stop_ends_a_cell_that_waits_for_its_threads(lane, python, wait):
    s = lane(
        [
            {
                "python": f"import queue, threading, time\nfrom multiprocessing.pool import ThreadPool as T\nopen('begun', 'w').close()\n{wait}"
            },
            "never",
        ],
        python=python,
    )
    stopped(s)
    assert s.py("me.jobs['c1'].running") == "False" and "[stopped by the user]" in results(s)[0]


@pytest.mark.parametrize(
    "first,then",
    [
        ("", "await asyncio.gather(*[asyncio.to_thread(run, i) for i in range(99)])"),
        ("p = P(2)\np.submit(int).result()", "list(p.map(run, range(99)))"),
    ],
)
def test_stop_reaches_the_workers_of_an_earlier_cell(lane, tmp_path, first, then):
    s = lane([{"python": then}, "never"])
    s.py(
        f"import asyncio\nfrom concurrent.futures import ThreadPoolExecutor as P\ndef run(i): bash('echo >>ran; sleep 60')\nawait asyncio.to_thread(int)\n{first}"
    )
    stopped(s, (tmp_path / "ran").exists)
    n = len((tmp_path / "ran").read_text())
    s.wait_for(lambda: s.py("[j for j in me.jobs.running() if j.kind == 'shell']") == "[]", 4)
    assert len((tmp_path / "ran").read_text()) == n and s.py("await asyncio.to_thread(int)") == "0"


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
        "import multiprocessing, types\nlock = multiprocessing.Lock(); lock.acquire()\n"
        "def _help_stuff_finish(inqueue): inqueue._rlock.acquire()\n"
        "j = bg(_help_stuff_finish, types.SimpleNamespace(_rlock=lock))"
    )
    assert s.py("import time; time.sleep(0.3); j.stop().status") == "'stopped'"


def test_a_watch_that_is_gone_after_a_restart_is_named(lane, tmp_path):
    s = lane()
    s.py("bg(bash, 'sleep 30', name='train').on_line('epoch 9', wake)")
    s.proc.kill(), s.proc.wait()
    t = lane(["ok"], tmp=tmp_path, restarted="test")
    t.turn("go")
    assert "me.jobs['train']. Its on_line watches are gone: 'epoch 9']" in t.messages[0]["content"]
    t.py("me.jobs['train'].stop()")
