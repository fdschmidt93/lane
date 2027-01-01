"""The guard of the README, which the tour has, too."""

from lane.api import Block, ask, hook

ASK = "git push", "uv add", "uv publish"


@hook("shell")
def guard(script: str) -> None:
    """Some commands need your yes, whoever runs them."""
    if any(x in script for x in ASK) and ask(f"Run {script.strip()}?", ["yes", "no"]) != "yes":
        raise Block("the user said no")
