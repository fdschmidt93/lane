"""Blocks as finished lines: the same picture as if all were drawn at once, and only what is new is drawn."""

import random
import re

import pytest
from rich.console import Console
from test_review_ui import seen, settle, ui  # noqa: F401

from lane.ui.code import STYLES, Marked, highlight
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
    return re.sub(r"(?<=\x1b\]8;)id=\d+", "", got.get())  # each link has another number


@pytest.mark.parametrize("width", (20, 70))
def test_parts_look_the_same_as_all_at_once(width):
    r = random.Random(1)
    for _ in range(60):
        md = "\n\n".join(r.choice(PIECES) for _ in range(r.randint(1, 7)))
        assert picture(Growing(md, paragraphs, marked), width) == picture(Marked(md), width), md
    for link in ("[x]: http://a.b", "> [x]: http://a.b", "- [x]: http://a.b"):  # it counts for all before it
        md = f"see [x]\n\nmore\n\n{link}"
        assert picture(Growing(md, paragraphs, marked), width) == picture(Marked(md), width), md
    for text in ("a", "a\n\nb " + "word " * 40 + "\n  c", ""):  # of thinking
        assert picture(Growing(text, str.splitlines, dim), width) == picture(dim(text), width), text


def style(code: str, lang: str, word: str) -> str:
    t, at = highlight(code, lang), code.index(word)
    return [str(x.style) for x in t.spans if x.start <= at < x.end][-1]


def test_code_inside_code_has_its_own_colours():
    assert style("cat > a.py <<'E'\nimport os\nE\n", "bash", "import") == STYLES["keyword"]
    assert style("rg x | py 'len(lines)'", "bash", "len") == STYLES["function.builtin"]
    assert style('x = bash("rg -l äö | sort -u")', "python", "sort") == STYLES["function"]
    assert style("!ls -la\nx = 1", "python", "ls") == STYLES["function"]
    assert highlight("def f(:\n  'ä", "python").plain == "def f(:\n  'ä"
    assert style("%run café\nx = 'é'\nprint(1)", "python", "print") == STYLES["function.builtin"]
    assert highlight("a\tb", "nosuchlanguage").plain.startswith("a")


@pytest.mark.parametrize(
    "md, want",
    [
        ("Replace <your-key> and call it.", "<your-key>"),
        ("It returns List<int>, not Vec<T>.", "List<int>, not Vec<T>"),
        ("<answer>\n42 is right\n</answer>", "<answer>"),
        ("\n".join("  " * i + f"- level{i}." for i in range(12)), "level11."),
        ("Look at ![the loss](a/loss.png) and [![](b/rate.png)](http://x).", "the loss and 🌆 rate.png."),
    ],
)
def test_nothing_is_left_out(md, want):
    assert want in re.sub(r"\x1b[^m\\]*[m\\]", "", picture(Marked(md), 70))


@pytest.mark.parametrize("width, columns, gone", [(60, 9, 0), (100, 30, 14)])
def test_a_wide_table_says_which_columns_have_no_room(width, columns, gone):
    names = [chr(0x3B1 + i) for i in range(columns)]
    values = "|".join(f"0.{i}" for i in range(columns))
    got = picture(Marked(f"|{'|'.join(names)}|\n|{'--|' * columns}\n|{values}|"), width)
    assert [x for x in names if x not in got] == names[columns - gone :]
    assert (f"{gone} more columns" in got) == bool(gone)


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
