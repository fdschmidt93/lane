"""A turn of 150 calls and a very long answer, for scrolling, folding and speed."""

steps = [{"pace": None, "think": f"Now part {i}.", "ipython": f"print('part {i}')"} for i in range(150)]
steps += [
    {
        "pace": 3000,
        "say": "\n\n".join(
            f"### Part {i}\n\nIt has *some* words, `code` and a [link](https://example.org/{i})."
            for i in range(200)
        ),
    }
]
