"""Blocks as finished lines: the same picture as if all were drawn at once, and only what is new is drawn."""

import random

import pytest
from rich.console import Console, Group
from test_review_ui import seen, settle, ui  # noqa: F401

from lane.ui.code import Marked
from lane.ui.lines import Growing, dim, marked, paragraphs

PIECES = [
    "# Head",
    "Some *words* that go on for so long that the line has to be broken somewhere, twice if it is narrow.",
    "- one\n- two\n\n- three",
    "1. a\n\n   more of a\n2. b",
    "```python\nx = 1\n\n\ny = 2\n```",
    "- in a list\n\n  ```\n  a\n\n  b\n  ```",
    "> quoted\n> on",
    "| a | b |\n|---|---|\n| 1 | 2 |",
    "---",
    "***",
    "    indented code\n\n    goes on",
    "two  \nlines",
    "~~~\n```\n\ntext\n~~~",
    "<b>html</b>",
    "a | b\n--|--\n1 | 2",
    '```python\ndef f():\n    """Use it so:\n\n    ```python\n    f()\n    ```\n    """\n\nclass A:\n    pass\n\n\n# comment\nx = 1\n```',
    "- ```\n  a\n\ntext\n\n```\nx\n\n# y\n```",
    "```\n[WARN]: x\n\n[y]: z\n```",
    "last",
]


def picture(x, width):
    c = Console(width=width, force_terminal=True, color_system="standard")
    with c.capture() as got:
        c.print(x)
    return got.get()


@pytest.mark.parametrize("width", (20, 70))
def test_parts_look_the_same_as_all_at_once(width):
    r = random.Random(1)
    for _ in range(150):
        md = "\n\n".join(r.choice(PIECES) for _ in range(r.randint(1, 7)))
        assert "".join(paragraphs(md)) == md
        assert picture(Growing(md, paragraphs, marked), width) == picture(Marked(md), width), md
    for link in ("[x]: http://a.b", "> [x]: http://a.b", "- [x]: http://a.b"):
        md = f"see [x]\n\nmore\n\n{link}"
        assert paragraphs(md) == [md]
    assert len(paragraphs("```\n[WARN]: x\n```\n\none\n\ntwo")) == 3  # code says nothing about links


@pytest.mark.parametrize(
    "md, want",
    [
        ("Replace <your-key> and call it.", "<your-key>"),
        ("It returns List<int>, not Vec<T>.", "List<int>, not Vec<T>"),
        ("<answer>\n42 is right\n</answer>", "<answer>"),
        ("\n".join("  " * i + f"- level{i}." for i in range(12)), "level11."),
    ],
)
def test_nothing_is_left_out(md, want):
    assert want in picture(Marked(md), 70)


@pytest.mark.parametrize("width, columns, gone", [(60, 9, 0), (60, 20, 10), (100, 30, 14)])
def test_a_wide_table_says_which_columns_have_no_room(width, columns, gone):
    names = [chr(0x3B1 + i) for i in range(columns)]
    got = picture(
        Marked(
            "|"
            + "|".join(names)
            + "|\n|"
            + "--|" * columns
            + "\n|"
            + "|".join(f"0.{i}" for i in range(columns))
            + "|"
        ),
        width,
    )
    assert [x for x in names if x not in got] == names[columns - gone :] and (
        f"{gone} more columns" in got
    ) == bool(gone)


def test_thinking_looks_the_same(width=30):
    for text in ("a", "a\n\nb " + "word " * 40 + "\n  c", ""):
        assert picture(Growing(text, str.splitlines, dim), width) == picture(dim(text), width), text


async def test_only_what_is_new_is_drawn(ui, monkeypatch):  # noqa: F811
    from lane.ui import lines

    fake, app, pilot = await ui(size=(100, 30))
    drawn = []
    old = lines.Lines.draw
    monkeypatch.setattr(lines.Lines, "draw", lambda self, x, width: drawn.append(x) or old(self, x, width))
    fake.block(id="t", kind="text", state="running", md="\n\n".join(f"paragraph {i}" for i in range(500)))
    await settle(pilot)
    assert "paragraph 499" in seen(app) and len(drawn) >= 500
    drawn.clear()
    fake.send("delta", session="main", block="t", text=" and more")
    await settle(pilot)
    assert "paragraph 499 and more" in seen(app) and len(drawn) <= 2
    app.log_view.scroll_to(y=0, animate=False)
    await settle(pilot)
    assert "paragraph 0" in seen(app) and len(drawn) <= 2  # all of it is there, and nothing is drawn for it


def test_a_group_is_flat():
    from lane.ui.lines import flat

    assert flat(Group("a", Group("b", Group()), "c")) == ["a", "b", "c"]
