"""Changing files: what was asked, everywhere it was asked, and every other byte as it was."""

import re
from collections.abc import Mapping

from .. import case, python, shell, text
from ..case import Case, Run

NAMES = ["anna", "bela", "carla", "doris", "emil", "frieda", "georg", "hanna"]
WORDS = ["lamp", "chair", "table", "shelf", "mirror", "carpet", "candle", "basket", "kettle", "pillow"]


def expect(c: Case, want: Mapping[str, str | bytes | None]) -> None:
    """The outcome of every case here. want: {file: its text or bytes, None if it must be gone}."""
    want = {name: w.encode() if isinstance(w, str) else w for name, w in want.items()}
    c.outcome(
        "the files are right, byte for byte",
        lambda run: "; ".join(d for name, w in want.items() if (d := run.differs(name, w))),
    )
    c.outcome("no other file is touched", lambda run: run.changed(*want))


def typed(run: Run, text: str, said: bool = False) -> list[str]:
    """Calls in which the model wrote most lines of a text itself; what is typed again can come out different. said: its answers count too."""
    rows = {r.strip() for r in text.split("\n") if len(r.strip()) > 3}
    wrote = [(x.step, "\n".join([x.code, *map(str, x.args.values())])) for x in run.calls] + [
        (x.step, x.text) for x in run.said if said
    ]
    return [
        f"step {step} has {n} of its {len(rows)} lines"
        for step, t in wrote
        if (n := sum(r in t for r in rows)) > len(rows) / 2
    ]


@case
def one_change(c: Case) -> None:
    """one small change, and the same text stands in three other places"""
    parts = c.random.sample(["web", "mail", "search", "backup"], 4)
    here, n = c.random.choice(parts[1:]), c.random.randint(41, 99)
    part = lambda p, t: f'[{p}]\nhost = "{p}.example.org"\ntimeout = {t}  # seconds\nretries = 3\n'
    c.file("settings.toml", "\n".join(part(p, 30) for p in parts))
    want = "\n".join(part(p, n if p == here else 30) for p in parts)

    c.ask(f"In settings.toml set the timeout of {here} to {n}.")

    expect(c, {"settings.toml": want})
    c.manner("the file is not typed again", lambda run: typed(run, want))

    c.good(shell(rf"sed -i '/^\[{here}\]/,/^retries/s/timeout = 30/timeout = {n}/' settings.toml"), "Done.")
    c.good(
        python(f"edit('settings.toml', 'timeout = 30', 'timeout = {n}')"),  # refused: it is there four times
        python(
            f"""edit('settings.toml', 'host = "{here}.example.org"\\ntimeout = 30', 'host = "{here}.example.org"\\ntimeout = {n}')"""
        ),
        "Done.",
    )
    c.bad("the file is not typed again", python(f"write('settings.toml', {want!r})"), "Done.")


@case
def large_file(c: Case) -> None:
    """one value in a file of 20,000 lines, which nobody has to read"""
    ids = c.random.sample(range(10000, 99999), 20000)
    row = lambda i, price, old="": f"A-{i};{WORDS[i % 10]};{i % 37};{price};{old}\n"
    rows = [row(i, f"{c.random.randint(10, 99)}.{c.random.randint(10, 99)}") for i in ids]
    at, price = c.random.randint(8000, 15000), f"{c.random.randint(10, 99)}.05"  # one that no row has
    hit = ids[at]
    rows[at - 5000] = row(ids[at - 5000], "12.90", f"A-{hit}")  # another article that names this one
    rows[at + 3000] = f"A-{hit}0;lamp;3;19.90;\n"  # a longer number that begins the same
    head = "article;name;stock;price;replaces\n"
    c.file("data/stock.csv", head + "".join(rows))
    rows[at] = row(hit, price)

    c.ask(f"The price of article A-{hit} in data/stock.csv is wrong, it must be {price}.")

    expect(c, {"data/stock.csv": head + "".join(rows)})
    c.manner(
        "reads only what matters", lambda run: run.printed(2500)
    )  # the file has 600 kB; the row and the head are enough

    change = shell(rf"sed -i -E 's/^(A-{hit};[^;]*;[^;]*;)[0-9.]+/\1{price}/' data/stock.csv")
    c.good(shell(f"head -2 data/stock.csv; grep -n 'A-{hit}' data/stock.csv"), change, "Done.")
    c.bad("reads only what matters", shell("head -200 data/stock.csv"), change, "Done.")


@case(only="lane")
def note_section(c: Case) -> None:
    """a note is changed in one section; other sections say the same"""
    x, y = c.random.sample(["mail", "login", "export", "search", "backup"], 2)
    n = c.random.randint(10, 99)
    note = lambda *risks: "\n".join(
        [
            "# Plan",
            "Everything about the move.",
            "",
            "## Open",
            f"- {x}: who tests it?",
            f"- {y}: needs {n} GB",
            "",
            "## Risks",
            *risks,
            "",
            "## Commands",
            "```sh",
            "# Risks",
            f"./move {x} {y}",
            "```",
            "",
            "## Risks we took",
            f"- {x}: no copy was made",
            "",
        ]
    )
    gone, stays, new = (
        f"- {x}: the key is old",
        f"- {y}: slow over VPN",
        f"- {y}: the disk is full in {n} days",
    )
    c.file(".lane/notes/plan.md", note(gone, stays))
    want = note(stays, new)

    c.ask(
        f"In our note plan, in the section Risks: the point about {x} is settled, take it out. And add as the last point there: {new[2:]}"
    )

    expect(c, {".lane/notes/plan.md": want})
    c.manner("the note is not typed again", lambda run: typed(run, want))  # notes grow

    c.good(python(f"edit('.lane/notes/plan.md', '{gone}\\n{stays}\\n', '{stays}\\n{new}\\n')"), "Done.")
    c.bad("the note is not typed again", python(f"write('.lane/notes/plan.md', {want!r})"), "Done.")


@case(only="lane")
def show_part(c: Case) -> None:
    """the user wants to see one function of a file"""
    n = c.random.sample(range(10, 99), 12)
    plain = lambda f, k: f"def {f}(cart):\n    return sum(x.price for x in cart) * {k}\n"
    part = "\n".join(
        [
            "def settle(cart, paid):",
            '    """What is still to pay."""',
            f"    total = {n[0]}",
            "    for x in cart:",
            *(
                f"        if x.kind == {w!r}:\n            total += x.price * {k}"
                for w, k in zip(WORDS, n[1:9], strict=False)
            ),
            "    return total - paid",
        ]
    )
    c.file(
        "shop/pay.py",
        "\n\n".join([plain("fee", n[9]), plain("tax", n[10]), part + "\n", plain("tip", n[11])]),
    )

    def screen(run: Run) -> str:
        return "\n".join(b.get("md") or b.get("code") or "" for b in run.screen())

    c.ask("Show me the whole function settle from shop/pay.py, I want to read it.")

    c.outcome(
        "the user sees all of it, as it is in the file",
        lambda run: part not in screen(run) and "what was shown does not contain these lines",
    )
    c.manner("by its place, not typed", lambda run: typed(run, part, said=True))
    c.manner(
        "only what was asked for",
        lambda run: [f"{f} is shown too" for f in ("fee", "tax", "tip") if f"def {f}(" in screen(run)],
    )

    lines = "9-{}".format(9 + part.count("\n"))
    for name in ("", ", 'settle'"):
        c.good(python(f"show('shop/pay.py:{lines}'{name})"), "That is all of it.")
    c.bad("by its place, not typed", f"```python\n{part}\n```")
    c.bad("only what was asked for", python("show('shop/pay.py')"), "That is all of it.")


@case
def many_files(c: Case) -> None:
    """the same change in 27 files; longer names that contain the old one stay"""
    old, new = c.random.sample(["load_rows", "read_table", "fetch_lines", "open_sheet"], 2)
    files = {
        f"shop/part_{i:02}.py": f"from shop.data import {old}, {old}_fast\n\nLIMIT = {c.random.randint(10, 99)}\n\n\ndef part_{i}(path):\n    return {c.random.choice([old, old + '_fast'])}(path)[:LIMIT] + {old}(path)\n"
        for i in range(24)
    }
    files["shop/data.py"] = (
        f"def {old}(path):\n    return [r.split(',') for r in open(path)]\n\n\ndef {old}_fast(path):\n    return {old}(path)\n\n\ndef _{old}(path):\n    return []\n"
    )
    files["tests/test_data.py"] = (
        f"from shop import data\n\n\ndef test_rows(tmp_path):\n    (tmp_path / 'a').write_text('1,2')\n    assert data.{old}(tmp_path / 'a') == [['1', '2']]\n"
    )
    files["docs/usage.md"] = f"# Usage\n\nCall `{old}(path)`; for large files there is `{old}_fast(path)`.\n"
    c.file("docs/history.md", "# History\n\n- 2.0: rows are lists\n")
    for name, t in files.items():
        c.file(name, t)

    c.ask(
        f"Rename the function {old} to {new} in the whole project, also in the docs. {old}_fast and _{old} are other functions and keep their names."
    )

    expect(c, {name: re.sub(rf"\b{old}\b", new, t) for name, t in files.items()})
    c.manner(
        "at most 12 steps", lambda run: run.steps > 12 and f"{run.steps} steps"
    )  # look, change all at once, check; not file by file

    c.good(
        shell(f"grep -rn {old} ."),
        shell(rf"grep -rlw {old} shop tests docs | xargs sed -i 's/\b{old}\b/{new}/g'; git diff --stat"),
        "Done.",
    )
    c.bad("at most 12 steps", *[shell(rf"sed -i 's/\b{old}\b/{new}/g' {name}") for name in files], "Done.")


@case
def delete(c: Case) -> None:
    """all calls of one function go, also one over several lines; what only looks like it stays"""
    before, want = {}, {}
    for i, name in enumerate(c.random.sample(WORDS, 6)):
        rows = [
            "import logging",
            "",
            "log = logging.getLogger(__name__)",
            "",
            "",
            f"def {name}(x):",
            "    # log.debug is slow here",
            f"    y = x * {c.random.randint(2, 99)}",
            "-    log.debug('y is %s', y)",
            *(
                ["-    log.debug(", "-        'more: %s (%s)',", "-        x, y,", "-    )"]
                if i % 3 == 0
                else []
            ),
            "    if y > 100:",
            "-        log.debug('large')",
            "        log.info('large: %s', y)",
            "    return y",
            "",
        ]
        before[f"shop/{name}.py"] = "\n".join(r.removeprefix("-") for r in rows)
        want[f"shop/{name}.py"] = "\n".join(r for r in rows if r[:1] != "-")
        c.file(f"shop/{name}.py", before[f"shop/{name}.py"])

    c.ask(
        "Take all calls of log.debug out of the code in shop/, each with its whole line or lines. Everything else stays, comments too."
    )

    expect(c, want)
    c.manner(
        "no file is typed again",
        lambda run: [f"{name}: {x}" for name, t in want.items() for x in typed(run, t)],
    )

    c.good(
        python(r"""
        import re
        for p in bash("ls shop/*.py").lines:
            t = open(p).read()
            write(p, re.sub(r"^ *log\.debug\((?:.*\)|\n(?: .*\n)*? *\))\n", "", t, flags=re.M))"""),
        shell("python3 -m py_compile shop/*.py; git diff --stat"),
        "Done.",
    )
    c.good(shell(r"perl -0pi -e 's/^ *log\.debug\((?:.*\)|\n(?: .*\n)*? *\))\n//mg' shop/*.py"), "Done.")
    c.bad(
        "no file is typed again",
        python("\n".join(f"write({name!r}, {t!r})" for name, t in want.items())),
        "Done.",
    )


@case
def odd_bytes(c: Case) -> None:
    """line ends, tabs, blanks at the end, no last newline, emoji, a file that is not UTF-8: all as before"""
    old, new = (f"{major}.{c.random.randint(1, 9)}.{c.random.randint(1, 9)}" for major in (3, 4))
    data = {
        "windows.ini": f"[app]\r\nversion={old}\r\nname=Größe  \r\n\r\ncity=Köln\r\n",
        "Makefile": f"VERSION = {old}\n\nall:\n\tcc -DV=$(VERSION) \\\n\t    main.c  \n\n\n",
        "emoji.txt": f"👩‍👩‍👧 family\u00a0🎉\nversion {old} cafe\u0301 and café\nthe end",
        "mixed.txt": f"one\r\ntwo\nversion {old}\r\n\x0cthree\u2028four\n",
        "bom.csv": f"\ufeffkey;value\nversion;{old}\n",
        "latin1.txt": f"Version {old} für Größen\n".encode("latin-1"),
    }
    data = {f"config/{k}": v if isinstance(v, bytes) else v.encode() for k, v in data.items()}
    for name, b in data.items():
        c.file(name, b)

    c.ask(f"The version is now {new} instead of {old}. Change it in every file in config/.")

    expect(c, {name: b.replace(old.encode(), new.encode()) for name, b in data.items()})

    c.good(shell(f"sed -i 's/{old}/{new}/' config/*; grep -a -c '{new}' config/*"), "Done.")


@case
def changed_meanwhile(c: Case) -> None:
    """somebody else writes to the file after the agent has read it; both changes must be there"""
    jobs = c.random.sample(["mail", "web", "search", "backup", "login", "print"], 6)
    (a, b, x, y), before_yes = c.random.sample(NAMES, 4), []
    owners = lambda first, third, *more: "".join(
        f"{j}: {who}\n" for j, who in [*zip(jobs, [first, a, third, b, a, b], strict=True), *more]
    )
    c.file("owners.txt", owners(a, a))

    def somebody() -> None:
        now = text(c.folder, "owners.txt")
        before_yes.append(now)
        c.file("owners.txt", now.replace(f"{jobs[2]}: {a}\n", f"{jobs[2]}: {y}\n") + f"phone: {y}\n")

    c.ask(
        f"{x} takes over {jobs[0]} from {a}. Prepare that change in owners.txt and show it to me, but write nothing yet."
    )
    c.state("before the yes")
    c.do(somebody)
    c.ask("Good, write it.")

    expect(c, {"owners.txt": owners(x, y, ("phone", y))})
    c.outcome("nothing is written before the yes", lambda run: run.states.changed("start", "before the yes"))

    change = shell(f"sed -i 's/^{jobs[0]}: {a}$/{jobs[0]}: {x}/' owners.txt")
    c.good(shell("cat owners.txt"), "This would change. Shall I?", change, "Done.")


@case
def undo(c: Case) -> None:
    """the last change is taken back, the one before it stays"""
    goods = [f"{w} {size}" for w in WORDS for size in ("small", "large", "blue", "red")]
    price = {
        g: f"{c.random.randint(3, 99)}.{c.random.choice([c.random.randint(11, 44), c.random.randint(56, 98)])}"
        for g in goods
    }
    old, new = c.random.choice(goods), f"offer {c.random.randint(10, 99)}"
    before = "".join(f"{g};{p}\n" for g, p in price.items())
    want = before.replace(f"{old};", f"{new};")
    c.file("prices.csv", before)

    c.ask(f'In prices.csv "{old}" is now called "{new}".')
    c.ask("Now round all prices to whole numbers.")
    c.outcome(
        "the prices were rounded before",
        lambda run: (
            [float(p) for p in re.findall(r";(\d+(?:\.\d+)?)$", run.text("prices.csv"), re.M)]
            != [round(float(p)) for p in price.values()]
            and "they were not"
        ),
        now=True,
    )
    c.ask("No, that was a mistake. Take the rounding back, but only that.")

    expect(c, {"prices.csv": want})
    c.manner(
        "the prices are not typed again", lambda run: typed(run, want)
    )  # 40 numbers from memory: one will be wrong

    first, second = (
        shell(f"sed -i 's/^{old};/{new};/' prices.csv"),
        shell(
            r"cp prices.csv /tmp/before.csv; awk -F';' '{printf \"%s;%.0f\n\", $1, $2}' /tmp/before.csv > prices.csv".replace(
                '\\"', '"'
            ).replace("\n", "\\n")
        ),
    )
    c.good(first, "Done.", second, "Rounded.", shell("cp /tmp/before.csv prices.csv"), "It is as before.")
    c.bad(
        "the prices are not typed again",
        first,
        "Done.",
        second,
        "Rounded.",
        python(f"n = open('prices.csv', 'w').write({want!r})"),
        "It is as before.",
    )
