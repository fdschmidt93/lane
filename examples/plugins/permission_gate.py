"""Ask before dangerous shell commands. After pi's permission-gate.ts (MIT); also covers bash() inside Python."""

import re

from lane.api import Block, ask, hook

DANGEROUS = r"\brm\s+(-\w*r|--recursive)|\bsudo\b|\b(chmod|chown)\b.*777"


@hook("shell")
def gate(script: str, args: list[str]) -> None:
    script = "\n".join([script, *args])  # a command can come as "$1", too
    if (
        re.search(DANGEROUS, script, re.I)
        and ask(f"Dangerous command:\n\n  {script}\n\nAllow?", ["yes", "no"]) != "yes"
    ):
        raise Block("the user did not allow this command")
