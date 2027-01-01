"""Formulas in Markdown: $…$, \\(…\\), $$…$$ and \\[…\\], and the simple ones in letters: \\tau = 0.01 as τ = 0.01. What letters cannot say stays as it was written."""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from markdown_it import MarkdownIt
    from markdown_it.rules_block import StateBlock
    from markdown_it.rules_inline import StateInline

GREEK = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho varsigma sigma tau upsilon phi chi psi omega"
LOWER = dict(zip(GREEK.split(), "αβγδεζηθικλμνξοπρςστυφχψω", strict=True))
SIGNS = {
    **LOWER,
    **{name.title(): x.upper() for name, x in LOWER.items()},
    **{
        x.partition("=")[0]: x.partition("=")[2]
        for x in (
            "varepsilon=ε vartheta=ϑ varphi=φ ell=ℓ le=≤ leq=≤ ge=≥ geq=≥ ne=≠ neq=≠ approx=≈ sim=~ simeq=≃ equiv=≡ propto=∝ ll=≪ gg=≫ times=× cdot=· pm=± mp=∓ div=÷ "
            "circ=∘ ast=* star=⋆ oplus=⊕ otimes=⊗ odot=⊙ in=∈ notin=∉ subset=⊂ subseteq=⊆ cup=∪ cap=∩ setminus=∖ emptyset=∅ forall=∀ exists=∃ neg=¬ land=∧ lor=∨ "
            "to=→ rightarrow=→ leftarrow=← leftrightarrow=↔ Rightarrow=⇒ Leftarrow=⇐ iff=⇔ implies=⇒ mapsto=↦ infty=∞ partial=∂ nabla=∇ sum=∑ prod=∏ int=∫ top=⊤ perp=⊥ "
            "mid=| parallel=∥ langle=⟨ rangle=⟩ lfloor=⌊ rfloor=⌋ lceil=⌈ rceil=⌉ prime=′ dagger=† ldots=… dots=… cdots=⋯ |=‖ left= right= big= Big= != {={ }=} %=% $=$ _=_ #=# &=&"
        ).split()
    },
    **dict.fromkeys([",", ":", ";", " ", "quad"], " "),
    **{
        x: x
        for x in "log ln exp max min arg argmax argmin sup inf lim sin cos tan tanh det dim ker Pr".split()
    },
}
PLAIN = {*"text textbf textit mathrm mathbf mathit mathsf mathtt boldsymbol bm operatorname".split()}
ACCENTS = {"hat": "\u0302", "bar": "\u0304", "tilde": "\u0303", "vec": "\u20d7", "dot": "\u0307"}
ALPHABETS = {"mathcal": "SCRIPT", "mathbb": "DOUBLE-STRUCK"}
HIGH = dict(
    zip(
        "0123456789+−=()abcdefghijklmnoprstuvwxyzTN⊤*′†",
        "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᵀᴺᵀ*′†",
        strict=True,
    )
)
LOW = dict(zip("0123456789+−=()aehijklmnoprstuvxβγρφχ", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓᵦᵧᵨᵩᵪ", strict=True))


class Reader:
    """Reads a formula from left to right. What letters cannot say is a LookupError."""

    def __init__(self, tex: str) -> None:
        self.left = re.findall(r"\\[a-zA-Z]+|\\.|.", re.sub(r"\s+", " ", tex.strip()))[::-1]

    def all(self, end: str = "") -> str:
        """To the end, or to the end of the group."""
        out = ""
        while self.left and self.left[-1] != end:
            out += self.sign()
        if end:
            self.left.pop()
        return out

    def taken(self) -> str:
        """What a command or a ^ takes: a group or one sign."""
        while self.left[-1] == " ":
            self.left.pop()
        if self.left[-1] != "{":
            return self.sign()
        self.left.pop()
        return self.all("}")

    def simple(self) -> str:
        """The same, where more than a word or a number would need brackets."""
        if not (x := self.taken()).replace("_", "").isalnum():
            raise LookupError(x)
        return x

    def sign(self) -> str:
        x = self.left.pop()
        if x == "{":
            return self.all("}")
        if x in ("^", "_"):
            its, small = self.taken().replace(" ", ""), HIGH if x == "^" else LOW
            if x == "_" and its.isalnum() and not {*its} <= {*LOW}:
                return f"_{its}"  # as d_model
            return "".join(small[c] for c in its)
        if x in ("&", "}"):
            raise LookupError(x)
        if x[0] != "\\":
            return {"-": "−", "'": "′", "~": " "}.get(x, x)
        name = x[1:]
        if name in PLAIN:
            return self.taken()
        if name in ACCENTS:
            return unicodedata.normalize("NFC", self.simple() + ACCENTS[name])
        if name in ALPHABETS:
            capital = f"{ALPHABETS[name]} CAPITAL {self.taken()}"
            try:
                return unicodedata.lookup(capital)
            except LookupError:
                return unicodedata.lookup(f"MATHEMATICAL {capital}")
        if name == "frac":
            return f"{self.simple()}/{self.simple()}"
        if name == "sqrt":
            return f"√{self.simple()}"
        return SIGNS[name]


def letters(tex: str) -> str | None:
    """A formula in one line of letters, None if that cannot say all of it."""
    try:
        return Reader(tex).all()
    except LookupError:
        return None


INLINE = re.compile(
    r"\\\((.+?)\\\)|\\\[(.+?)\\\]|\$\$([^$]+)\$\$|(?<![\w$\\])\$(?!\s)([^$]*?[^$\s\\])\$(?![\w$])", re.S
)
TEX = re.compile(
    r"[\\^_={}<>+*/|]"
)  # else, with more than one word, it is hardly a formula but \(a remark\), or $5 to 10$


def inline(state: StateInline, silent: bool) -> bool:
    m = INLINE.match(state.src, state.pos) if state.src[state.pos] in "\\$" else None
    if not m:
        return False
    tex = next(filter(None, m.groups()))
    if not TEX.search(tex) and (m[2] or " " in tex.strip()):
        return False
    if not silent:
        t = state.push("formula", "", 0)
        t.content, t.markup = tex, m[0]
    state.pos = m.end()
    return True


def block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """One that stands alone, as a piece of code in the language `math`. Without its end, as while it is being written, it goes to the next empty line."""
    row = lambda n: state.src[state.bMarks[n] + state.tShift[n] : state.eMarks[n]].rstrip()
    begins = row(start)[:2]
    closes = {"$$": "$$", "\\[": "\\]"}.get(begins)
    if state.is_code_block(start) or not closes:
        return False
    rows, closed, n = [], False, start
    while (
        n < end and not closed and not (n > start and (state.isEmpty(n) or state.sCount[n] < state.blkIndent))
    ):
        text, found, rest = row(n)[2 * (n == start) :].partition(closes)
        if rest.strip(" .,;"):
            return False
        rows, closed, n = [*rows, text], bool(found), n + 1
    tex = "\n".join(rows).strip()
    if begins == "\\[" and not TEX.search(tex) and (closed or n < end):
        return False
    if not silent:
        t = state.push("fence", "code", 0)
        t.info, t.content, t.map, t.meta = "math", tex, [start, n], {}
        t.meta |= {"closed": closed, "source": f"{begins}\n{tex}\n{closes}" if closed else tex}
        state.line = n
    return True


def formulas(md: MarkdownIt) -> MarkdownIt:
    """Teach it to this parser."""
    md.inline.ruler.before("escape", "formula", inline)
    md.block.ruler.before(
        "fence", "formula", block, {"alt": ["paragraph", "reference", "blockquote", "list"]}
    )
    return md
