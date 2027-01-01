"""Colours for code: highlight(code, "python") → rich Text. Code inside code gets the colours of its own language.

Python and bash are parsed with tree-sitter, so half-written code and heredocs work; other languages use Pygments.
Colours are the terminal's own. A plugin may change STYLES, or add a query to EXTRA.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from markdown_it import MarkdownIt
from markdown_it.token import Token
from rich.box import Box
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions
from rich.markdown import CodeBlock, Markdown, TableElement
from rich.padding import Padding
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from . import api
from .formulas import formulas, letters

if TYPE_CHECKING:
    import tree_sitter
    from rich.console import RenderableType

STYLES = {
    "keyword": "magenta",
    "function": "blue",
    "function.method": "blue",
    "function.builtin": "cyan",
    "constructor": "cyan",
    "type": "cyan",
    "string": "green",
    "escape": "bright_green",
    "number": "yellow",
    "constant": "yellow",
    "constant.builtin": "yellow",
    "flag": "cyan",
    "comment": "bright_black italic",
    "operator": "bright_black",
    "decorator": "yellow",
    "variable.shell": "yellow",
    "special": "yellow",
    "embedded": "default not italic",
    "define": "bold blue",
    "assign": "bold",
    "argument": "italic",
    "magic": "bold magenta",
}
EXTRA = {
    "bash": """
        (command argument: (word) @flag (#match? @flag "^-"))
        [(simple_expansion) (expansion)] @variable.shell
        (variable_assignment name: (variable_name) @assign)
        (function_definition name: (word) @define)
        (number) @number
        ["||" "&>" ">&" ";" "<<" "<<<" "&"] @operator
        [(heredoc_start) (heredoc_end)] @operator
        [(test_operator)] @flag
    """,
    "python": """
        (function_definition name: (identifier) @define)
        (class_definition name: (identifier) @define)
        (decorator) @decorator
        (decorator (identifier) @decorator)
        (decorator (call function: (identifier) @decorator))
        (keyword_argument name: (identifier) @argument)
        (interpolation) @embedded
        (interpolation ["{" "}"] @special)
    """,
}
SHELLS = ("bash", "sh", "zsh", "shell", "console")
NAMES = {"py": "python", "python3": "python", "ipython": "python", "js": "javascript"}


@functools.cache
def _parser(lang: str) -> tuple[tree_sitter.Parser, tree_sitter.Query] | None:
    """(parser, query) of tree-sitter, or None."""
    with contextlib.suppress(ImportError, OSError):
        import importlib
        from importlib.resources import files

        from tree_sitter import Language, Parser, Query

        mod = importlib.import_module(f"tree_sitter_{lang}")
        language = Language(mod.language())  # ty: ignore[deprecated]
        own = (files(mod) / "queries/highlights.scm").read_text()
        return Parser(language), Query(language, own + EXTRA.get(lang, ""))


@functools.lru_cache(maxsize=2000)
def _highlight(code: str, lang: str) -> Text:
    text = Text(code, no_wrap=False)
    with contextlib.suppress(Exception):  # colours are never a reason to show nothing
        for start, end, style in _spans(code, lang):
            text.stylize(style, start, end)
        return text
    return Text(code)


def fresh() -> None:
    """Forget what was coloured, since a plugin may have changed STYLES or EXTRA."""
    _parser.cache_clear()
    _highlight.cache_clear()


def highlight(code: str, lang: str) -> Text:
    """`code` as coloured Text."""
    return _highlight(str(code).expandtabs(4), (lang or "text").lower()).copy()


def settled(text: str) -> str:
    """Output as a terminal leaves it: what was written over after a carriage return is gone."""
    return "\n".join(x.rstrip("\r").rsplit("\r", 1)[-1] for x in text.split("\n")) if "\r" in text else text


def coloured(text: str, style: str = "") -> Text:
    """What a program printed, with its colours and no other orders to the terminal: a link, too, could hide one in its address."""
    return Text.from_ansi(
        re.sub(
            r"\x1b(?!\[[\d;:]*m)(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|[ -/]*[0-~])?", "", text
        ),
        style=style,
    )


class Output:
    """What a command printed. Lines that fit are drawn as they are, which is much faster than Text when there are thousands."""

    def __init__(self, text: str) -> None:
        self.code = text

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Segment | Text]:
        dim, end = console.get_style("dim"), Segment.line()
        for line in self.code.split("\n"):
            line = line.expandtabs()
            if "\x1b" in line or cell_len(line) > options.max_width:
                yield coloured(line, "dim")
            else:
                yield Segment(line, dim)
                yield end


def _spans(code: str, lang: str, depth: int = 0) -> list[tuple[int, int, str | Style]]:
    """[(start, end, style)] by character, in the order in which they apply."""
    lang = "bash" if lang in SHELLS else NAMES.get(lang, lang)
    ready = _parser(lang) if lang in EXTRA else None
    if ready is None:
        return _pygments(code, lang)
    from tree_sitter import QueryCursor

    parser, query = ready
    out: list[tuple[int, int, str | Style]] = []
    lines: list[re.Match[str]] = []
    data = code.encode("utf-8", "replace")
    root = parser.parse(data).root_node
    if lang == "python" and root.has_error:  # IPython: !command, %magic, help?
        for m in re.finditer(r"^[ \t]*(?:\w+\s*=\s*)?([!%][^\n]*)|^[ \t]*[\w.]+(\?\??)[ \t]*$", code, re.M):
            lines.append(m)
            if code[m.start(1) :].startswith("%%") and m.start(1) >= 0:
                break
        masked = list(code)
        for m in lines:
            a, b = m.span(1) if m[1] else m.span(2)
            if m[1] and m[1].startswith("%%"):
                b = len(code)
            masked[a:b] = [
                "0"
                if i == 0 and code[m.start() : a].strip()
                else "\n"
                if c == "\n"
                else " " * len(c.encode("utf-8", "replace"))
                for i, c in enumerate(code[a:b])
            ]
        if lines:
            data = "".join(masked).encode("utf-8", "replace")
            root = parser.parse(data).root_node
    if len(data) == len(code):
        char = lambda n: n
    else:
        table: list[int] = []
        for i, c in enumerate(code):
            table += [i] * len(c.encode("utf-8", "replace"))
        table.append(len(code))
        char = table.__getitem__
    found: list[tuple[int, int, int, int, str]] = []
    for pattern, captures in QueryCursor(query).matches(root):
        for name, nodes in captures.items():
            style = STYLES.get(name)
            if style:
                found += [
                    (n.start_byte - n.end_byte, pattern, n.start_byte, n.end_byte, style) for n in nodes
                ]
    out = [
        (char(a), char(b), style) for _, _, a, b, style in sorted(found)
    ]  # inner over outer, later rules over earlier ones

    def inside(a: int, b: int, other: str) -> None:
        out.append((a, b, Style.parse("default not bold not italic")))
        out.extend((a + x, a + y, s) for x, y, s in _spans(code[a:b], other, depth + 1))

    if depth < 3:
        for a, b, other in (_in_bash if lang == "bash" else _in_python)(root, code, char):
            inside(a, b, other)
        for m in lines:
            a = m.start(1) if m[1] else m.start(2)
            if not m[1]:
                out.append((a, m.end(2), STYLES["magic"]))
            elif m[1].startswith("!"):
                skip = len(m[1]) - len(m[1].lstrip("!"))
                out.append((a, a + skip, STYLES["magic"]))
                inside(a + skip, m.end(1), "bash")
            else:
                word = re.match(r"%+(\w*)", m[1])
                out.append((a, a + word.end(), STYLES["magic"]))
                if m[1].startswith("%%") and word[1] in ("bash", "sh"):
                    inside(m.end(1), len(code), "bash")
    return out


def _walk(node: tree_sitter.Node) -> Iterator[tree_sitter.Node]:
    yield node
    for c in node.children:
        yield from _walk(c)


def _content(node: tree_sitter.Node, char: Callable[[int], int]) -> tuple[int, int]:
    """The inside of a string, without its quotes."""
    a, b = char(node.start_byte), char(node.end_byte)
    if (
        node.type in ("raw_string", "string")
        and not node.child_by_field_name("x")
        and not any(c.type == "string_start" for c in node.children)
    ):
        return a + 1, b - 1
    inner = [c for c in node.children if c.type not in ("string_start", "string_end")]
    return (char(inner[0].start_byte), char(inner[-1].end_byte)) if inner else (a, a)


def _by_name(path: str) -> str:
    ext = path.strip("'\"").rsplit(".", 1)[-1].lower() if "." in path else ""
    return {"py": "python", "sh": "bash", "bash": "bash", "yml": "yaml", "md": "markdown", "rs": "rust"}.get(
        ext, ext
    )


def _in_bash(root: tree_sitter.Node, code: str, char: Callable[[int], int]) -> Iterator[tuple[int, int, str]]:
    for n in _walk(root):
        if n.type == "heredoc_body":
            a, b = char(n.start_byte), char(n.end_byte)
            line = code[:a].rstrip("\n").rsplit("\n", 1)[-1]
            command = re.split(r"&&|\|\||[;|]", line.split("<<")[0])[-1]
            target = re.search(r">>?\s*([^\s<>|;&]+\.\w+)", line)
            if re.search(r"(^|[\s/])(python[\d.]*|ipython|py)(\s|$)", command):
                yield a, b, "python"
            elif re.search(r"(^|[\s/])(bash|sh)(\s|$)", command):
                yield a, b, "bash"
            elif target and _by_name(target[1]):
                yield a, b, _by_name(target[1])
        elif n.type == "command":
            words = [(c, code[char(c.start_byte) : char(c.end_byte)]) for c in n.children]
            before = ""
            for i, (c, word) in enumerate(words):
                name = word.rsplit("/", 1)[-1]
                if (
                    c.type in ("raw_string", "string")
                    and i
                    and (words[i - 1][1] == "-c" and before or before == "py" and i == 1)
                ):
                    yield *_content(c, char), "bash" if before == "bash" else "python"
                elif re.fullmatch(r"python[\d.]*|py|bash|sh", name):
                    before = "py" if name == "py" else "bash" if name in ("bash", "sh") else "python"


def _in_python(
    root: tree_sitter.Node, code: str, char: Callable[[int], int]
) -> Iterator[tuple[int, int, str]]:
    for n in _walk(root):
        if n.type == "call":
            f, args = n.child_by_field_name("function"), n.child_by_field_name("arguments")
            if (
                f
                and args
                and code[char(f.start_byte) : char(f.end_byte)] in ("bash", "sh", "os.system")
                and args.named_children
            ):
                s = args.named_children[0]
                if s.type == "string" and not any(c.type == "interpolation" for c in s.children):
                    yield *_content(s, char), "bash"
        elif (
            n.type == "binary_operator"
            and n.child_by_field_name("right")
            and n.child_by_field_name("right").type == "string"
        ):
            left = n.child_by_field_name("left")  # bash("…") | "sort -u"
            if code[char(left.end_byte) :].lstrip().startswith("|") and re.match(
                r"bash\(", code[char(left.start_byte) :]
            ):
                yield *_content(n.child_by_field_name("right"), char), "bash"  # ty: ignore[invalid-argument-type]


def _pygments(code: str, lang: str) -> list[tuple[int, int, str | Style]]:
    text = Syntax("", lang, theme="ansi_dark").highlight(code)
    return [(s.start, s.end, s.style) for s in text.spans if s.start < len(code)]


numbers = itertools.count()


def written(text: str) -> Style:
    """For what stands on the screen in place of this text: whoever copies some of it gets the text."""
    return Style(meta={"written": (next(numbers), text)})


class _Fence(CodeBlock):
    written = ""  # as it was written, with its fence; "" if nothing is to be drawn for it, as long as that is not finished
    source = ""  # of a formula, with what stands around it

    @classmethod
    def create(cls, markdown: Markdown, token: Token) -> _Fence:
        out = super().create(markdown, token)
        out.written, out.source = token.meta.get("written", ""), token.meta.get("source", "")  # ty: ignore[missing-attribute]
        return out  # ty: ignore[invalid-explicit-return]

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Padding | Segment]:
        code, lang = str(self.text).rstrip(), self.lexer_name
        drawn = self.drawn(code, lang) if self.written else None
        if drawn is not None:
            yield from Segment.apply_style(
                console.render(Padding(drawn, (0, 1)), options), post_style=written(self.written)
            )
        else:
            yield Padding(Text(self.source) if self.source else highlight(code, lang), (0, 1))

    def drawn(self, code: str, lang: str) -> RenderableType | None:
        """What a plugin makes of it; of a formula else its letters."""
        for x in reversed(api.fences):
            if (
                x["lang"] == lang
                and (out := api.app.safely(x["do"], code, what=f"fence({lang!r})")) is not None
            ):
                return out
        return Text(said) if lang == "math" and (said := letters(code)) is not None else None


# as in a book: only lines across, heavy ones above, below the head and at the end
RULES = Box(" ━━ \n    \n ━━ \n    \n ── \n    \n    \n ━━ \n")
NUMBER = re.compile(r"[-+−~≈<>]?\s*[$€£]?\s*\d[\d.,' ]*\s*(%|[a-zA-Zµ]{1,3})?|[-–—]?")


GRID = 3  # what stands between two columns of it


def grid(columns: list[Text], rows: list[list[Text]], right: list[bool]) -> Table:
    """A table as lane draws it, from Text; right: for each column whether it is on the right, as numbers are."""
    t = Table(
        box=RULES, show_lines=True, pad_edge=False, padding=(0, 1), border_style="dim", header_style="bold"
    )
    for c, r in zip(columns, right, strict=True):
        t.add_column(c, justify="right" if r else "left", overflow="fold")
    for x in itertools.chain(columns, *rows):
        x.justify = None  # as the column
    for r in rows:
        t.add_row(*r)
    return t


class _Table(TableElement):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Table | Text]:
        columns = [c.content for c in self.header.row.cells] if self.header and self.header.row else []
        rows = [[c.content for c in r.cells] for r in self.body.rows] if self.body else []
        least = [
            min(3, max(x.cell_len for x in c)) + GRID for c in zip(columns, *rows, strict=True)
        ]  # with less room Rich leaves some out
        n = sum(x <= options.max_width + 1 for x in itertools.accumulate(least)) or 1
        yield grid(
            columns[:n],
            [r[:n] for r in rows],
            [
                columns[i].justify == "right"
                or bool(rows)
                and all(NUMBER.fullmatch(r[i].plain.strip()) for r in rows)
                for i in range(len(columns[:n]))
            ],
        )
        if n < len(columns):
            yield Text(f"{len(columns) - n} more columns", "dim")


def _named(tokens: list[Token], plain: bool) -> Iterator[Token]:
    """Pictures and formulas as text. Of a picture it is its name, where it stands; Rich puts them all before the paragraph."""
    linked = False  # then it leads where the link around it does
    styles: list[str] = []
    for t in tokens:
        if t.type in ("strong_open", "em_open"):
            styles.append({"strong": "bold", "em": "italic"}[t.tag])
        elif t.type in ("strong_close", "em_close"):
            styles.pop()
        linked = t.type == "link_open" or linked and t.type != "link_close"
        if t.type == "image":
            src = str(t.attrs.get("src", ""))
            name = Token("text", "", 0, content=f"🌆 {t.content or src.strip('/').rsplit('/', 1)[-1]}")
            yield from (
                [name]
                if linked
                else [Token("link_open", "a", 1, attrs={"href": src}), name, Token("link_close", "a", -1)]
            )
        elif t.type == "formula":
            said, style = None if plain else letters(t.content), Style.parse(" ".join(styles))
            said = Text(t.markup, style) if said is None else Text(said, style + written(t.markup))
            yield Token("text", "", 0, content=said)  # ty: ignore[invalid-argument-type]
        else:
            yield t


PARSER = formulas(
    MarkdownIt("commonmark", {"html": False, "maxNesting": 100}).enable(["strikethrough", "table"])
)  # Rich leaves out what looks like HTML


@functools.lru_cache(200)
def turns(text: str) -> bool:
    """Is there something in this Markdown that is not shown as it was written?"""
    drawn = {"math", *(x["lang"] for x in api.fences)}
    return any(
        t.type == "fence" and t.info in drawn or any(x.type == "formula" for x in t.children or ())
        for t in PARSER.parse(text)
    )


class Marked(Markdown):
    """Markdown whose code blocks have the same colours. plain: formulas and diagrams stay as they were written."""

    elements = {**Markdown.elements, "fence": _Fence, "code_block": _Fence, "table_open": _Table}

    def __init__(self, text: str, plain: bool = False, **kw: Any) -> None:
        super().__init__("", code_theme="ansi_dark", **kw)
        self.markup, self.parsed = text, PARSER.parse(text)
        rows = text.split("\n")
        for t in self.parsed:
            t.children = t.children and [*_named(t.children, plain)]
            if t.type == "fence" and not plain:
                its = rows[slice(*t.map)]  # ty: ignore[not-iterable]
                closed = len(its) > 1 and its[-1].strip(" >").startswith(t.markup)
                if t.meta.get("closed", t.markup and closed):
                    t.meta["written"] = "\n".join(its)
