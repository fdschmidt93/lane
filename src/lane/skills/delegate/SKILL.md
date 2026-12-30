---
name: delegate
description: For hard tasks: agents build and others check, and only checked results come back to this conversation
---

You keep the goal, the decisions and the conversation with the user. Agents read, build and check. What anyone says counts once it is shown by
running something, your own work included. Only values come back here; logs, diffs and reports stay in files and in `me.agents`.

[lib/crew.py](lib/crew.py) has the parts. To change one, copy the file to `.lane/lib/`, which then counts.

```python
from crew import asked, deliver, faults

# One task: the user's own words, and what you know beyond them. check: fails now, passes when it is done.
deliver(f"{asked()}\n\nWhere to begin: src/parse.py, tokens().", check="python -m pytest -q tests/test_parse.py")
# -> {"agent": "fix-parse", "rounds": 2, "open": []}

# Work that you did yourself is checked in the same way.
faults(asked())

# Parts that touch different files, side by side; what they share you write first, as signatures with type hints. You are woken with each result.
for part, goal in parts.items(): bg(deliver, goal, f"python -m pytest -q tests/{part}", name=part)

# A cause or a choice: independent answers. Read only where they differ.
causes = [agent(f"Why does this happen?\n{asked()}", returns=Cause) for _ in range(3)]
[c.wait()["what"] for c in causes]
```

A whole project, area by area: the brief and the areas are data in a file, so the next round is one line. Findings come as values, a second agent
checks those of each area, and the user watches the table fill.

```python
write(".lane/lib/review.py", '''
"""Review of this project. Change BRIEF or AREAS, then review.run() again."""
from crew import survey
from lane_kit import show

BRIEF = """Find bugs that a user of this project would meet: wrong results, lost data, hangs. Change nothing."""
AREAS = {  # name of the agent: what it looks at
    "parse": "src/parse.py and who calls it",
    "store": "src/store.py: what happens to the files when a write fails",
}


def run(areas: dict[str, str] = AREAS, out: str = ".lane/notes/review.json") -> list[dict]:
    """The findings that stand, worst first; the file and the table grow with each area that is done."""
    open(out, "w").write("[]")
    show(out, "review")
    return survey(BRIEF, areas, out)
''')
import review
bg(review.run)  # you are woken with the rows
# then: for r in rows, deliver() what is worth it; review.run({"store": review.AREAS["store"]}) looks at one area again
```

- The goal says what is true at the end, how that can be seen, and what has to stay as it is; not how to get there.
- Is there no test for it, one agent writes some from the goal alone, before another one builds.
- `fork=True` gives an agent all that was said here. That helps who builds and spoils who checks.
- What a check finds twice goes into the next goals, or into a function in your copy of crew.py.
- `open` is not empty after all rounds: now look yourself, decide, and say it to the user.
- A change of a few lines you make yourself, and let `faults()` look at it.
