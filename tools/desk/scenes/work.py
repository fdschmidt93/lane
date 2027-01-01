"""An ordinary piece of work with all kinds of blocks: thoughts, commands, a change of a file, an error, long output, an answer with a table and code."""

steps = [
    {
        "think": "First I look at what is there.\nThen I write a function and try it.",
        "say": "I look at the project.",
        "ipython": "%%bash\nls -la; git status --short | head",
    },
    {"ipython": "write('prices.py', 'def total(prices):\\n    return sum(prices)\\n')"},
    {"ipython": "edit('prices.py', 'sum(prices)', 'round(sum(prices), 2)')"},
    {"think": "Does it work?", "ipython": "from prices import total\nprint(total([0.1, 0.2]))\ntotal(None)"},
    {"ipython": "for i in range(400): print(f'row {i:3}  ' + 'x' * 60)"},
    "## Done\n\n`total()` rounds to **two digits**.\n\n| input | result |\n|---|---|\n| `[0.1, 0.2]` | 0.3 |\n| `[]` | 0 |\n\n"
    "```python\nfrom prices import total\ntotal([0.1, 0.2])  # 0.3\n```\n\n- It fails for `None`.\n- Shall it?",
]
