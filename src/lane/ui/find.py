"""Searching as you type, the same everywhere: in the list above the message box, in dialogs and in the history.

What makes it quick: all that does not depend on the query is done once, when the texts come; what can be asked with `in` is asked
first; only if that finds too little, the letters of a word may be apart; and with one letter more, only what was left is searched. No
more is listed than you would look through, since drawing costs more than searching.
"""

import functools
import re
import time
import unicodedata
from collections.abc import Collection, Iterable, Sequence

MOST = 30


@functools.lru_cache
def loose(word: str) -> re.Pattern[str]:
    """The letters of a word in this order, from the beginning of a word on, each at most three others behind the last or the
    beginning of a word again, not far on: "msgbx" is in "msg_box", and "srcmain" in "src/app/main.py"."""
    first, *rest = map(re.escape, word)
    return re.compile(
        rf"({first})(?<![^\W_].)" + "".join(rf"(?>(?:\S{{0,3}}?|\S{{0,60}}?(?<![^\W_]))({c}))" for c in rest),
        re.S,
    )


def places(word: str, low: str) -> list[tuple[int, int]]:
    """[(start, end)] of a word in a text in lower case, or else of its letters close together."""
    if word in low:
        return [m.span() for m in re.finditer(re.escape(word), low)]
    near = loose(word).search(low) if len(word) > 2 else None
    return [near.span(i + 1) for i in range(len(word))] if near else []


def marks(text: str, words: Iterable[str]) -> list[tuple[int, int]]:
    """[(start, end)] of all that fits, to have it stand out."""
    low = text.lower()
    return [x for w in words for x in places(w, low)]


class Texts:
    """Texts to search in. What it finds are their numbers, in their order."""

    def __init__(self, texts: Iterable[str]) -> None:
        self.low = [t.lower() for t in texts]
        # a query, what was found for it, and what is left to search
        self.left: tuple[str, list[tuple[int, int]], Sequence[int]] = "", [], range(len(self.low))
        self.more = False  # whether there was no time for all of them; asked again, it goes on

    def having(self, words: Iterable[str]) -> Sequence[int]:
        """Those that have all words."""
        low, out = self.low, range(len(self.low))
        for w in words:
            out = [i for i in out if w in low[i]]
        return out

    def near(self, words: Collection[str], most: int, seconds: float | None = None) -> list[int]:
        """Those that have all words or their letters, the closest first. It ends when it has found so many, or after so long; asked
        the same again, it goes on."""
        if any(len(w) < 3 for w in words):  # one or two letters are nearly everywhere
            return []
        query, low = " ".join(words), self.low
        before, out, left = self.left
        if (
            query != before
        ):  # with more letters only what has fitted before can fit, and what was not searched yet
            out, left = [], [*(i for _, i in out), *left] if query.startswith(before) else range(len(low))
        seen, end = 0, seconds and time.thread_time() + seconds
        for i in left:
            if len(out) == most or end and seen and time.thread_time() > end:
                break
            seen += 1
            x, far = low[i], 0
            for w in words:
                if w not in x:
                    if not (m := loose(w).search(x)):
                        break
                    far += m.end() - m.start()
            else:
                out.append((far, i))
        self.left = query, out, left[seen:]
        self.more = seen < len(left) and len(out) < most
        return [i for _, i in sorted(out)]


class Names(Texts):
    """Names or paths. What fits in the last part comes first, and of two that fit alike the shorter one."""

    def __init__(self, names: Iterable[str]) -> None:
        names = list(names)
        self.order = sorted(
            range(len(names)), key=lambda i: len(names[i])
        )  # sorted once, so the first that fit are the best
        super().__init__(
            unicodedata.normalize("NFC", names[i]) for i in self.order
        )  # a Mac writes an accent behind its letter, and you do not
        self.last = [re.split("[/:]", x.rstrip("/"))[-1] for x in self.low]

    def best(self, query: str, most: int = MOST, seconds: float | None = None) -> list[int]:
        self.more = False
        words = unicodedata.normalize("NFC", query).lower().replace("/", " ").replace(":", ": ").split()
        if not words:
            return [*range(len(self.order))][:most]
        w, last, hits, out = words[-1], self.last, self.having(words), {}
        begins = re.compile(rf"(?<![^\W_]){re.escape(w)}").search
        for some in (
            lambda: [i for i in hits if last[i].partition(".")[0] == w or last[i] == w],
            lambda: [i for i in hits if last[i].startswith(w)],
            lambda: [i for i in hits if w in last[i] and begins(last[i])],
            lambda: [i for i in hits if w in last[i]],
            lambda: hits,
            lambda: self.near(words, most, seconds),
        ):
            out.update(dict.fromkeys(some()[:most]))
            if len(out) >= most:
                break
        return [self.order[i] for i in out][:most]
