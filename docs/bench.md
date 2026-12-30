# lane bench

How well does a model work with lane? Is a change of lane, or of its prompt, better or only luck? How does pi do on the same tasks?

    lane bench                                        # the cases that come with lane
    lane bench edits agents.groups                    # areas or cases, with your model, at the levels medium, high and max, 3 times each
    lane bench edits -m vllm/ours,deepseek/chat -t high,max -n 10
    lane bench work --with "lane,../lane-new,lane @extra.txt,pi"  # another source of lane, more text in its prompt, another harness
    lane bench speed -n 10 --with lane,pi             # time to start, memory, many sessions; no model is asked
    lane bench path/to/tasks -n 5                     # tasks in real repositories, see below
    lane bench show [RESULT]                          # the last result, or this one; or one run step by step: lane bench show 3fa91c
    lane bench compare OLD NEW                        # also 1228-1502:pi 1228-1502:lane, or :medium against :high; the beginning of a name is enough
    lane bench judge RESULT                           # ask the checks again as they are now; no model is asked
    lane bench usage RESULT .lane/s                   # how agents used lane: calls, repeats, errors, what they had to read

Every combination of case, model, level and `--with` runs `-n` times, each time with other values in its files. As many run at once as there is free
memory for; `--at-once 10` sets a limit. `--cap 0.50` ends a run that costs more. It needs Linux and `bwrap`.

**The wall.** The harness, its agents and all they start see their own folder, `/usr` and Python: no home, no network, none of your
processes or variables. The only way out is a socket to a second process, the relay. It has the key, lets only the chosen models through, and counts the tokens
and dollars of every run, so lane and pi are measured by the same meter. Before anything starts, a probe looks for holes.

**Outcome and manner.** Outcome: is the result right, however it was reached? Manner: was it reached the way lane is meant, for example without polling?
A run that took too long, reached the cap or whose harness crashed has not passed, whatever its files look like. Only what the provider does wrong is "broken":
such runs are left out, and it is said how many. For tasks in repositories there is also how many tasks are solved, and the share of the hidden tests that pass.
Input is shown as new and as cached, since they cost so differently.

**Compare** shuffles old and new runs within each case and level, and says how often a difference as large comes from chance alone. Three runs of one case say
little; ten of ten cases do. Tokens, cost and time are compared as ratios (×0.78), so that one large case does not decide for all.

**A result** is a folder, `.lane/bench/TIME/`: `about.json`; `results.jsonl` with a row for each run; `code/`, lane as it was tested; and a folder for each run with
`trace.json` (all it did), `requests.jsonl` (each request, its tokens, time and cost), `states.git`, the files as they were at several times, and `work/`, which
is emptied after tasks in repositories.

## Your own cases

A file `my.py`, run with `lane bench my.py`:

```python
from lane.bench import case, python, shell


@case
def total(c):
    """add up a column"""
    numbers = [c.random.randint(1, 99) for _ in range(500)]
    c.file("sales.csv", "euros\n" + "".join(f"{n}\n" for n in numbers))

    c.ask("Write the sum of sales.csv to total.txt, only the number.")

    c.outcome("the sum is right", lambda run: run.differs("total.txt", str(sum(numbers))))
    c.outcome("nothing else changed", lambda run: run.changed("total.txt"))
    c.manner("does not read all of it", lambda run: run.printed(1000))

    add = python("total = sum(int(x) for x in open('sales.csv').read().split()[1:])\nwrite('total.txt', f'{total}\\n')")
    c.good(add, "Done.")
    c.bad("does not read all of it", shell("cat sales.csv"), add, "Done.")
```

A check gets the run and returns what speaks against it: a text, a list, the calls it found, or nothing. `run.used(regex)`, `run.showed(regex)`, `run.polls()`,
`run.answer`, `run.agents`, `run.heard`, `run.text(file)`, `run.shell(command)` (behind the wall) and more are in `lane/bench/case.py`.
`c.good` and `c.bad` are scripted answers: `lane bench my.py --scripted` runs them through lane without a model, and so tests the checks. Do that first.

Several messages: call `c.ask` again. `c.ask(text, during="make")` says it as soon as a call with that text has begun; `c.do(function)` changes something in between;
`c.fresh()` begins a new session in the same folder. `c.outcome(what, check, now=True)` is about the files as they are at this point, not at the end; `run.calls` still has all calls.
`@case(only="lane")` is not asked of pi. `@measure` in place of `@case` marks a function that gets the harness and returns numbers, see `lane/bench/cases/speed.py`.

## Tasks in real repositories

A folder with a `tasks.json`; nothing of it is copied into lane:

```json
{
  "repo": "https://github.com/me/project",
  "test": "cp -r /tests/. tests/ && python3 -m pytest -q tests/test_new.py",
  "in_a_row": true,
  "tasks": [
    {"name": "dates", "base": "8d74ffc9…", "ask": "dates/issue.md", "tests": "dates/tests", "solution": "dates/fix.patch"},
    {"name": "retry", "base": "1b90e4d7…", "ask": "Uploads must be tried again after a timeout.", "tests": "retry/tests"}
  ]
}
```

The agent gets the repository at the commit `base`, with the history before it and nothing after, and the text `ask`, or the file of that name. Then `test`
runs on a fresh copy with its changes, committed or not, and passes if it ends with 0. Only there are the hidden `tests` to be seen, in `/tests`; the
changes are in `/judge/change.patch`. With `in_a_row` all tasks are given in one session: after each one the project moves on to the next `base`, as when
others have merged their work; one that takes too long is stopped, and the next is asked. Without it each task is a case of its own, `folder.name`. `solution`
is for `--scripted`. What git ignores is not among the changes, unless `base` has the file. If `test` runs pytest, its last line says how many tests pass.

These may stand at the top or in a task, but the first four must be the same for tasks in a row: `binds` (`{"env": "/opt/env"}`: folders beside the file and where they are to be seen, such as a Python environment with
what the project needs), `path` (`["/opt/env/bin"]`, first in `PATH`), `at` (where the project is, if an environment expects it, such as `/app`), `settings` (of
lane, such as its `python`), `seconds` for the agent and one task (2400), `test_seconds` (900), and `memory` in MiB, if the hidden tests need much.
