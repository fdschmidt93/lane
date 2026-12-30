"""Curves as text: each character has 2 x 4 dots."""
from rich.text import Text

from .choices import cut, safe

COLOURS = ("cyan", "yellow", "green", "magenta", "red", "blue")  # of the terminal; from the seventh on again, dim
DOTS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))  # [column][row] in U+2800


class Curves:
    """For Rich: as wide as there is room."""

    def __init__(self, b, height=None):
        self.b, self.height = b, height

    def __rich_console__(self, console, options):
        yield draw(self.b, options.max_width, self.height or max(6, min(options.max_width // 6, 20)))


def short(x, digits=4):
    return f"{x:.{digits}g}" if abs(x) < 9999.5 else f"{x:,.0f}" if abs(x) < 1e9 else f"{x:.{digits}g}"


def draw(b, width, height):
    """A picture of b["lines"] as Text: names with their last values, the curves with the axis at the left, and the ends of x."""
    lines = [(safe(o["name"]), o["points"], style(i)) for i, o in enumerate(b["lines"])]
    xs, ys = ([p[i] for _, points, _ in lines for p in points] for i in (0, 1))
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

    for _, points, colour in lines:
        at = [(round((x - left) / ((right - left) or 1) * (wide * 2 - 1)),
               round((high - y) / (high - low) * (height * 4 - 1)) if high > low else (height - 1) // 2 * 4 + 1) for x, y in points]
        dot(*at[0], colour)
        for (x0, y0), (x1, y1) in zip(at, at[1:], strict=False):
            n = max(abs(x1 - x0), abs(y1 - y0))
            for i in range(1, n + 1):
                dot(x0 + round((x1 - x0) * i / n), y0 + round((y1 - y0) * i / n), colour)
    out, room = Text(no_wrap=True), 0
    names = [(f"━ {name} {short(points[-1][1])}" + (f", nan from {o['nan']}" if "nan" in o else ""), colour) for (name, points, colour), o in zip(lines, b["lines"], strict=True)]
    for label, colour in [*names, *([(f"… {b['more']} more", "dim")] if b.get("more") else [])]:
        label = cut(label, width)
        if room and room + 2 + len(label) > width:
            out.append("\n")
            room = 0
        out.append("  " * bool(room)).append(label, colour)
        room += len(label) + 2 * bool(room)
    for y in range(height):
        mark = {0: marks[0], (height - 1) // 2: marks[1], height - 1: marks[2]}.get(y, "")
        out.append(f"\n{mark:>{edge - 1}} │", "dim")
        for x in range(wide):
            c = cells.get((y, x))
            out.append(chr(0x2800 + c[0]) if c else " ", c and c[1])
    first, last = (cut(safe(x), wide // 2) for x in b.get("ends") or (f"{left:.10g}", f"{right:.10g}"))
    gap = wide - len(first) - len(last)
    name = cut(safe(b.get("x", "")), max(1, gap - 2)) if gap > 3 else ""
    out.append(f"\n{'':{edge}}└{first}{name:^{max(1, gap)}}{last}", "dim")
    return out


def style(i):
    return COLOURS[i % len(COLOURS)] + (" dim" if i >= len(COLOURS) else "")
