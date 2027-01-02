"""Your functions and objects: use them, change them, add your own."""

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from lane.core.loop import Entry, Event  # noqa: F401  (for your functions)
from lane.live import attention, display, files, jobs, state
from lane.live.agents import Agent
from lane.live.agents import start as _start
from lane.live.agents import watch as _watch
from lane.live.jobs import Job, Output
from lane.live.me import Me


def bash(
    script: str,
    *args: object,
    input: str | Iterable[object] | None = None,
    cwd: str | None = None,
    timeout: float | None = None,
) -> Output:
    r"""Run a bash script. Never use `subprocess`. Failure does not raise.

    Returns:
        Output: stdout, as a str that also has
            .lines: list[str]
            .stderr: str
            .returncode: int
            .ok: bool

    Examples:
        def failing(*tests: str) -> dict[str, str]:  # {test: error}
            out = bash('pytest -q "$@"', *tests)  # pass values as arguments, not inside the script
            return dict(re.findall(r"^FAILED (\S+)[ -]*(.*)", out, re.M))

        before = failing("tests")
        edit("src/a.py", "retries = 3", "retries = 5")
        print(failing(*before))  # only those again
        print(failing("tests").keys() - before.keys())  # what the change broke
    """
    return jobs.bash(script, *args, input=input, cwd=cwd, timeout=timeout)


def bg(do: Callable, *args: object, name: str | None = None, **options: object) -> Job:
    r"""Call do(*args, **options) in the background.

    Returns:
        Job:
            .out: str  # so far, with .lines
            .status: str  # "running", "ok", "exit 1", "stopped"
            .wait(timeout: float | None = None) -> object  # what `do` returned
            .on_line(pattern: str | re.Pattern, do: Callable[[str], object] | None) -> Job  # calls do(line) for each match; None ends that
            .stop() -> None
    """
    return jobs.bg(do, *args, name=name, **options)


@files.also
def edit(
    path: str | Path, old: str | re.Pattern | list[tuple[str | re.Pattern, str]], new: str | None = None
) -> str:
    r"""Replace a text that occurs once, or every match of a pattern. A list of changes is made all or none.

    Returns:
        str: the changed lines with their new numbers, like a diff

    Examples:
        edit("src/a.py", [("retries = 3", "retries = 5"), ("def old(", "def new(")])
        for f in bash("rg -l load_all src").lines: edit(f, re.compile(r"load_all\((\w+)\)"), r"load(\1, every=True)")
    """
    place = files.Place(path)
    place.replace(old if new is None else [(old, new)])
    return place.save()


@files.also
def write(path: str | Path, text: str) -> str:
    r"""Write a whole file.

    Returns:
        str: the changed lines with their new numbers, like a diff
    """
    place = files.Place(path, new=True)
    place.put(text)
    return place.save()


me: Agent = Me()
r"""You: an Agent, as are those that agent() starts. print(me) sums it up, with the size of your context and when it is compacted.

Attributes of each Agent:
    .folder: Path
    .jobs["name"]: Job  # all of yours: for job in me.jobs
    .agents["name"]: Agent  # any agent, also one that others started; for a in me.agents: those that report to you
    .messages: list[dict]  # its conversation; .history also has what was compacted away
    .cells: list[str]  # the code of its earlier cells; each has .run()
    .model: str; .thinking: str  # yours can be set
    .status: str  # "waiting", "starting", "working", "paused", "done" (also all of its agents, jobs and timers), "failed", "stopped", "frozen", "idle" (of the user, with nothing to do)
    .report: object  # its last message, or the value for `returns`
    .parent: Agent | None  # who gets its report; can be set for agents below you
    .wait(timeout: float | None = None) -> object  # until it is done; its report
    .tell(text: str) -> None  # steer it, give it more to do, also if it is done or failed, or answer it
    .ask(text: str) -> Job  # .wait() gives the answer; without that it comes as a message, and until then you are not done
    .stop() -> None  # an agent below you, with all agents below it
    .on(event: str, do: Callable[[Event], object], **fields: object)  # as loop.on(), for what happens in it; it gets no message

Examples:
    for a in lead.agents: a.parent = me  # these go on and report to you, and only the lead is stopped
    lead.stop()
    db = me.parent.ask("sqlite or postgres?").wait()
"""


def agent(
    task: str,
    model: str | None = None,
    thinking: str | None = None,
    tags: Iterable[str] = (),
    fork: Agent | None = None,
    worktree: bool = False,
    *,
    name: str | None = None,
    cwd: str | None = None,
    returns: object = None,
    agents: Iterable[Agent] = (),
) -> Agent:
    r"""Start an agent like you.

    Args:
        tags: the user sees agents with the same tag as one group
        fork: me or another agent, whose whole conversation and variables it gets a copy of, besides its task
        worktree: it works on a git branch of its own
        returns: a type or a JSON schema for its result
        agents: agents you have already started, also done ones: they report to this one instead of to you

    Examples:
        def care(part: str) -> str:  # each part is fixed as soon as its review is done
            bugs = agent(f"Review {part}. For each bug: file, line, what", tags=["review"], returns=list[dict]).wait()
            return agent(f"Fix these, each with a test: {bugs}", tags=["fix"]).wait() if bugs else "clean"
        for p in parts: bg(care, p)
        for area, files in plan.items():  # a whole tree, from below: you hear only from the leads
            team = [agent(f"Review {f}", fork=scout) for f in files]
            agent(f"Your agents are reviewing {area}, one file each. Look after them with watch(600), then join what they found", name=area, agents=team)
    """
    return _start(
        task,
        name,
        model=model,
        thinking=thinking,
        tags=tags,
        fork=fork,
        worktree=worktree,
        cwd=cwd,
        returns=returns,
        agents=agents,
    )


def watch(seconds: float) -> Entry:
    r"""Wakes you every so many seconds with how each of your agents stands, until all are done. Has .stop()."""
    return _watch(seconds)


def show(
    value: object,
    name: str | None = None,
    *,
    y: str | list[str] | None = None,
    x: str | None = None,
    by: str | None = None,
) -> None:
    r"""Show something to the user, and print it for you as well. It stands in the conversation. With a `name` it is kept in the pane instead, which the user
    opens, and follows changes of a file: for what runs for long.

    Examples:
        show(rows); show("results.json")  # tables: list[dict], DataFrame, json, jsonl, csv, parquet
        show(fig); show("plot.png"); show("src/a.py:10-40"); show("**3** of 9 done")  # pictures, code, Markdown
        show("log.jsonl", "loss", y=["loss", "eval_loss"], x="step", by="run")  # curves, one for each run
        from visuals import beside, heatmap, line  # any chart, as a dict: an option of ECharts that you can change; help("visuals")
        show(heatmap("sweep.csv", x="batch", y="lr", value="accuracy", label={"show": True}))
    """
    display.show(value, name, y=y, x=x, by=by)


def wake(text: str) -> None:
    r"""Start a new turn with `text` as its message, or add it to the current turn. For callbacks."""
    attention.wake(text)


loop = state.loop
r"""Calls your functions later or when something happens, even after your turn has ended. Both return an object with .stop().

Attributes:
    .timer(seconds: float, do: Callable[[], object], repeat: bool = False)
    .on(event: str, do: Callable[[Event], object], **fields: object)  # only events with these fields

Examples:
    def report(line: str) -> None:
        wake(f"{line}\n{bash('nvidia-smi')}")
    train = bg(bash, "python train.py", name="train").on_line("Traceback|CUDA", report)

    def look() -> None:
        if train.status == "running": wake(f"train after half an hour:\n{train.out[-500:]}")
    loop.timer(1800, look)

    def test(e: Event) -> None:
        bg(bash, "make test", name="tests")
    loop.on("job.exit", test, job="build", ok=True)  # after each build that worked
"""
