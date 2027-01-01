"""One more line after an error, for guesses that are common and have a clear answer."""

from __future__ import annotations

import re


def table(rows: dict[str, str]) -> dict[str, str]:
    """{several names: text} with a row for each name."""
    return {name: text for names, text in rows.items() for name in names.split()}


NAMES = table(
    {
        "sh run shell cmd run_shell run_bash subprocess_run": "use bash(script)",
        "wait_all gather": "use [j.wait() for j in js]",
    }
)
OPTIONS = table(
    {
        "background bg wait name": "bash() waits; to go on without waiting use bg(bash, script, name=…)",
        "check": "a failure does not raise; use .ok",
        "capture_output stdout stderr text shell encoding": "not needed: bash() returns stdout as a str, which has .stderr too",
        "stdin": "use input=",
        "env": 'as in any script: X="$1" command',
    }
)


def hint(e: BaseException) -> str | None:
    """The text, or None."""
    text = str(e)
    if isinstance(e, NameError):
        return NAMES.get(getattr(e, "name", None) or (re.findall(r"'(\w+)'", text) or [""])[0])
    if isinstance(e, TypeError):
        if wrong := re.search(r"\b(?:bash|bg)\(\) got an unexpected keyword argument '(\w+)'", text):
            return OPTIONS.get(wrong[1], "values are arguments: bash('rg \"$1\"', x)")
        if "'list' object is not callable" in text and ".lines(" in _line(e):
            return ".lines is a list, without ()"
        if "can only join an iterable" in text:
            return "use .lines of the result"
        if "Output" in text and "await" in text:
            return "bash() has already waited; drop await"
    if isinstance(e, RuntimeError) and re.search(
        r"different (event )?loop|got Future .* attached|loop is closed", text
    ):
        return "bg() and a cell that awaits while another one does have an event loop of their own: make clients, locks and queues inside them"
    if isinstance(e, AttributeError) and getattr(e, "name", None) == "result":
        return ".wait() of a job gives the result itself"
    return None


UNKNOWN = re.compile(
    r"(?:^Process [\w-]+:\n)?^Traceback \(most recent call last\):\n(?:[ \t].*\n)*"
    r"AttributeError: (?:module '__(?:mp_)?main__' has no attribute|Can't get attribute) '(\w+)'.*\n?",
    re.M,
)


def workers(text: str) -> str:
    """One line instead of the tracebacks of processes that multiprocessing has started without fork, which do not know
    what a cell has defined. All else stays."""
    first = UNKNOWN.search(text)
    if not first:
        return text
    line = (
        f"[processes that multiprocessing starts here do not know `{first[1]}` from a cell: put it into a file and "
        'import it, or use multiprocessing.get_context("fork"). What waits for them may never end: stop it]\n'
    )
    return text[: first.start()] + line + UNKNOWN.sub("", text[first.start() :])


def _line(e: BaseException) -> str:
    import traceback

    return "".join(f.line or "" for f in traceback.extract_tb(e.__traceback__)[-1:])
