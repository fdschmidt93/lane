"""Six agents: one is slow, one asks you something, one fails, one has an agent of its own, two are done quickly."""

START = """
for name, task in {"parser": "Read src/parser.py", "loader": "Check the data loader", "docs": "Update the README",
                   "deploy": "Release version 1.2", "types": "Add type hints to src", "slow-tests": "Find the slowest tests"}.items():
    agent(task, name=name, tags=["review"])
"""
steps = {
    "main": [
        {"think": "Six areas, side by side.", "say": "I start one agent for each area.", "ipython": START},
        "They are at work. I go on when they report.",
    ],
    "parser": ["`tokens()` drops the last line of a file without a newline at its end."],
    "loader": [
        {"ipython": "agent('Look at the shuffle only', name='shuffle')"},
        "I wait for the one who looks at the shuffle.",
        "The loader is fine.",
    ],
    "shuffle": [
        {"after": 5, "ipython": "%%bash\nsleep 5; echo 'same order twice'"},
        "The seed is the same in every epoch.",
    ],
    "docs": [{"ipython": "%%bash\nls -la"}, "The README is up to date."],
    "deploy": [
        {"ipython": "from lane.api import ask\nask('Release 1.2 now?', ['yes', 'no', 'tomorrow'])"},
        "I did what you said.",
    ],
    "types": [{"status": 401, "text": '{"error": {"message": "invalid api key"}}'}],
    "slow-tests": [{"ipython": f"%%bash\nsleep 8; echo part {n}"} for n in range(1, 9)]
    + ["`test_reload` takes half of the time."],
}
