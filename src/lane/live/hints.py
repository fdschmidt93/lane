"""One more line after an error, for guesses that are common and have a clear answer."""
import re

NAMES = {name: text for names, text in {
    "sh run shell cmd run_shell run_bash subprocess_run": "use bash(script)",
    "wait_all gather": "use [j.wait() for j in js]",
}.items() for name in names.split()}

OPTIONS = {name: text for names, text in {
    "background bg wait name": "bash() waits; to go on without waiting use bg(bash, script, name=…)",
    "check": "a failure does not raise; use .ok",
    "capture_output stdout stderr text shell encoding": "not needed: bash() returns stdout as a str, which has .stderr too",
    "stdin": "use input=",
    "env": 'as in any script: X="$1" command',
}.items() for name in names.split()}


def hint(e):
    """The text, or None."""
    text = str(e)
    if isinstance(e, NameError):
        return NAMES.get(getattr(e, "name", None) or (re.findall(r"'(\w+)'", text) or [""])[0])
    if isinstance(e, TypeError):
        if wrong := re.search(r"\b(?:bash|bg)\(\) got an unexpected keyword argument '(\w+)'", text):
            return OPTIONS.get(wrong[1], 'values are arguments: bash(\'rg "$1"\', x)')
        if "'list' object is not callable" in text and ".lines(" in _line(e):
            return ".lines is a list, without ()"
        if "can only join an iterable" in text:
            return "use .lines of the result"
        if "Output" in text and "await" in text:
            return "bash() has already waited; drop await"
    if isinstance(e, AttributeError) and getattr(e, "name", None) == "result":
        return ".wait() of a job gives the result itself"
    return None


def _line(e):
    import traceback

    return "".join(f.line or "" for f in traceback.extract_tb(e.__traceback__)[-1:])
