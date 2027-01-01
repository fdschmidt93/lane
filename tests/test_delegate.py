import json
from pathlib import Path

from test_supervisor import Ui, start, texts, until  # noqa: F401

import lane

SKILLS = Path(lane.__file__).with_name("skills")


async def test_deliver(start):  # noqa: F811
    """The builder is told what the command and then a second agent found; both begin with the goal in the user's words."""
    heard = {"build": [], "check": []}

    def build(b):
        heard["build"].append(b["messages"][-1]["content"])
        return [{"python": "open('a.txt', 'w').write('x')"}, "built", "repaired", "repaired again"][
            len(heard["build"]) - 1
        ]

    def check(b):
        heard["check"].append(b["messages"][-1]["content"])
        return json.dumps(
            []
            if len(heard["check"]) > 1
            else [{"where": "a.txt", "what": "empty line missing", "shown_by": "cat a.txt"}]
        )

    begin = (
        (SKILLS / "delegate/SKILL.md").read_text().split("```python\n")[1].split("\n\n")[0]
    )  # as the skill says it
    go = f"""{begin}
print(asked())
r = deliver(asked(), check="test -e b.txt || {{ touch b.txt; echo no b; false; }}"); print(r)"""
    sup = await start(
        {
            "main": [{"python": go}, "all done", "all done"],
            "make-a-file": [build] * 6,
            "somebody-has-worked": [check],
            "somebody-has-worked-2": [check],
        }
    )
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="/skill delegate Make a file named a.txt")
    await until(lambda: "all done" in texts(main) and main.status == "idle", 40)
    out = "\n".join(
        str(b.get("output") or b.get("out") or "") for b in main.blocks.values() if b.get("kind") == "tool"
    )
    print(out, heard)
    assert "Make a file named a.txt\n" in out and "skill" not in out.split("\n")[0]
    assert "'rounds': 3, 'open': []" in out
    assert "no b" in heard["build"][2] and "empty line missing" in heard["build"][3]
    assert all(
        "Make a file named a.txt" in x and "/skill" not in x and "crew" not in x for x in heard["check"]
    )


def test_what_you_took_back_was_not_asked(lane):
    s = lane()
    rows = [
        {"id": 1, "kind": "user", "text": "one"},
        {"id": 2, "kind": "user", "text": "two", "state": "queued"},
        {"id": 2, "kind": "user", "text": "two", "state": "withdrawn"},
    ]
    (s.dir / "blocks.jsonl").write_text("".join(json.dumps(b) + "\n" for b in rows))
    s.py(f"import sys; sys.path.append({str(SKILLS / 'delegate/lib')!r})")
    assert s.py("from crew import asked; print(asked())") == "one"


async def test_survey(start):  # noqa: F811
    """As the skill writes it: a second agent checks each area, one that fails is a row of its own, and the file has it all."""
    text = (SKILLS / "delegate/SKILL.md").read_text().split("```python\n")
    begin, example = (
        text[1].split("\n\n")[0],
        text[2].split("```")[0].replace("bg(review.run)", "print(review.run())"),
    )
    bug = {"severity": "low", "where": "a:1", "what": "lost", "shown_by": "ran it"}
    asked = []

    def check(b):
        asked.append(b["messages"][-1]["content"])
        return json.dumps([{**bug, "severity": "high"}])

    go = f"import os; os.makedirs('.lane/notes', exist_ok=True)\n{begin}\n{example}"
    sup = await start(
        {
            "main": [{"python": go}, "all done"],
            "parse": [json.dumps([bug, {**bug, "what": "refuted"}])],
            "parse-check": [check],
            "store": ["no JSON"] * 9,
        }
    )
    main, ui = sup.new(), await Ui.open(sup)
    ui.send("user", text="go")
    await until(lambda: "all done" in texts(main) and main.status == "idle", 40)
    print([b.get("output") for b in main.blocks.values() if b["kind"] == "tool"], asked)
    rows = json.loads((sup.root / ".lane/notes/review.json").read_text())
    assert (
        [(r["severity"], r["area"], r["what"]) for r in rows][1:] == [("high", "parse", "lost")]
        and rows[0]["severity"] == "failed"
        and rows[0]["area"] == "store"
    )
    assert "refuted" in asked[0] and "Find bugs that a user" in asked[0]
    assert any(b.get("pane") == "review" or b.get("name") == "review" for b in main.blocks.values())
