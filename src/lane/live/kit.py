"""Your functions and objects: use them, change them, add your own."""
import re
from collections.abc import Callable, Iterable

from lane.core.loop import Event  # noqa: F401  (for your functions)
from lane.live import agents, attention, display, files, jobs, state
from lane.live.agents import Agent
from lane.live.jobs import Job, Output
from lane.live.me import Me


def bash(script: str, *args: object, input: str | Iterable[object] | None = None, cwd: str | None = None, timeout: float | None = None) -> Output:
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
            .on_line(pattern: str | re.Pattern, do: Callable[[str], object]) -> Job  # calls do(line) for each match
            .stop() -> None
    """
    return jobs.bg(do, *args, name=name, **options)


@files.also
def edit(path: str, old: str | re.Pattern | list[tuple[str | re.Pattern, str]], new: str | None = None) -> str:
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
def write(path: str, text: str) -> str:
    r"""Write a whole file.

    Returns:
        str: the changed lines with their new numbers, like a diff
    """
    place = files.Place(path, new=True)
    place.put(text)
    return place.save()


def agent(task: str, model: str | None = None, thinking: str | None = None, tags: Iterable[str] = (), fork: bool = False,
          worktree: bool = False, *, name: str | None = None, cwd: str | None = None, returns: object = None) -> Agent:
    r"""Start an agent like you.

    Args:
        tags: the user sees agents with the same tag as one group
        fork: it knows this whole conversation, not only its task
        worktree: it works on a git branch of its own
        returns: a type or a JSON schema for its result

    Returns:
        Agent:
            .wait(timeout: float | None = None) -> object  # its last message, or the value for `returns`
            .report: object  # the same, without waiting
            .status: str  # "working", "done", "failed", "stopped"
            .tell(text: str) -> None  # steer it, or give it more to do; it reaches you with me.parent.tell()
            .stop() -> None

    Examples:
        def care(part: str) -> str:  # each part is fixed as soon as its review is done
            bugs = agent(f"Review {part}. For each bug: file, line, what", tags=["review"], returns=list[dict]).wait()
            return agent(f"Fix these, each with a test: {bugs}", tags=["fix"]).wait() if bugs else "clean"
        for p in parts: bg(care, p)
    """
    return agents.start(task, name, model=model, thinking=thinking, tags=tags, fork=fork, worktree=worktree, cwd=cwd, returns=returns)


def show(value: object, name: str | None = None, *, y: str | list[str] | None = None, x: str | None = None, by: str | None = None) -> None:
    r"""Show something to the user, and print it for you as well. The display persists if `name` is set, and then follows changes of a file.

    Examples:
        show(rows); show("results.json", "results")  # tables: list[dict], DataFrame, json, jsonl, csv, parquet
        show(fig); show("plot.png"); show("src/a.py:10-40"); show("**3** of 9 done")  # pictures, code, Markdown
        show("log.jsonl", "loss", y=["loss", "eval_loss"], x="step", by="run")  # curves, one for each run
    """
    display.show(value, name, y=y, x=x, by=by)


def wake(text: str) -> None:
    r"""Start a new turn with `text` as its message, or add it to the current turn. For callbacks."""
    attention.wake(text)


me = Me()
r"""Your own state. print(me) sums it up, with the size of your context and when it is compacted.

Attributes:
    .folder: Path
    .jobs["name"]: Job  # all of them: for job in me.jobs
    .agents["name"]: Agent  # any agent, also one that others started; for a in me.agents: yours
    .messages: list[dict]  # this conversation; .history also has what was compacted away
    .cells: list[str]  # the code of your earlier cells; each has .run()
    .model: str  # can be set
    .thinking: str  # can be set
"""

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
