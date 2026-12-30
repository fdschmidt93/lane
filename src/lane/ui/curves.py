"""Curves as text: each character has 2 x 4 dots."""
from rich.cells import cell_len
from rich.text import Text

from .choices import cut, safe

COLOURS = ("cyan", "yellow", "green", "magenta", "red", "blue")  # of the terminal; from the seventh on again, dim
DOTS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))  # [column][row] in U+2800


class Curves:
    """For Rich: as wide as there is room. room: the lines they may take, and whether they take them all."""

    def __init__(self, b, room=(None, False)):
        self.b, self.room = b, room

    def __rich_console__(self, console, options):
        yield draw(self.b, options.max_width, *self.room)


def short(x, digits=4):
    return f"{x:.{digits}g}" if abs(x) < 9999.5 else f"{x:,.0f}" if abs(x) < 1e9 else f"{x:.{digits}g}"


def legend(b, width):
    """The names with their last values. If one is too long its middle goes, as names of runs often differ at the end."""
    names = []
    for i, o in enumerate(b["lines"]):
        name, now = f"━ {safe(o['name'])}", [short(y) for _, y in o["points"][-1:]]
        if "nan" in o:
            now.append(f"nan from {safe(o['nan'])}")
        last = f" {', '.join(now)}"
        if cell_len(name) > (left := max(8, width - cell_len(last))):
            name = cut(name, left // 2) + cut(name, left - left // 2 + 1, end=True)[1:]
        names.append((name + last, style(i)))
    rest = [f"… {b['more']} more"] if b.get("more") else []
    rest += [f"no column so far: {safe(', '.join(b['later']))}"] if b.get("later") else []
    out, room = Text(no_wrap=True), 0
    for label, colour in [*names, *((cut(x, width), "dim") for x in rest)]:
        if room and room + 2 + cell_len(label) > width:
            out.append("\n")
            room = 0
        out.append("  " * bool(room)).append(label, colour)
        room += cell_len(label) + 2 * bool(room)
    return out


def draw(b, width, room=None, full=False):
    """A picture of b["lines"] as Text: names with their last values, the curves with the axis at the left, and the ends of x."""
    out, height = legend(b, width), max(6, min(width // 6, 20))
    if room:
        rest = max(4, room - out.plain.count("\n") - 2)  # without the names and the ends of x
        height = rest if full else min(rest, height)
    lines = [(o["points"], style(i)) for i, o in enumerate(b["lines"]) if o["points"]]
    xs, ys = ([p[i] for points, _ in lines for p in points] for i in (0, 1))
    (left, right), (low, high) = (min(xs), max(xs)), (min(ys), max(ys))
    marks = ["", short(low), ""]
    if high > low:
        marks = next(m for d in range(4, 18) if len({*(m := [short(high - (high - low) * i / 2, d) for i in range(3)])}) == 3 or d == 17)
    edge = max(map(len, marks)) + 1
    wide = max(4, width - edge - 1)
    cells = {}  # (line, column) -> [dots, style]

    def dot(x, y, colour):
        c = cells.setdefault((y // 4, x // 2), [0, colour])
        c[0], c[1] = c[0] | DOTS[x % 2][y % 4], colour

    for points, colour in lines:
        at = [(round((x - left) / ((right - left) or 1) * (wide * 2 - 1)),
               round((high - y) / (high - low) * (height * 4 - 1)) if high > low else (height - 1) // 2 * 4 + 1) for x, y in points]
        dot(*at[0], colour)
        for (x0, y0), (x1, y1) in zip(at, at[1:], strict=False):
            n = max(abs(x1 - x0), abs(y1 - y0))
            for i in range(1, n + 1):
                dot(x0 + round((x1 - x0) * i / n), y0 + round((y1 - y0) * i / n), colour)
    for y in range(height):
        mark = {0: marks[0], (height - 1) // 2: marks[1], height - 1: marks[2]}.get(y, "")
        out.append(f"\n{mark:>{edge - 1}} │", "dim")
        for x in range(wide):
            c = cells.get((y, x))
            out.append(chr(0x2800 + c[0]) if c else " ", c and c[1])
    first, last = (cut(safe(x), wide // 2) for x in b.get("ends") or (f"{left:.10g}", f"{right:.10g}"))
    gap = wide - cell_len(first) - cell_len(last)
    name = cut(safe(b.get("x", "")), max(1, gap - 2)) if gap > 3 else ""
    before = max(1, gap - cell_len(name)) // 2
    out.append(f"\n{'':{edge}}└{first}{'':{before}}{name}{'':{max(1, gap) - before - cell_len(name)}}{last}", "dim")
    return out


def style(i):
    return COLOURS[i % len(COLOURS)] + (" dim" if i >= len(COLOURS) else "")
