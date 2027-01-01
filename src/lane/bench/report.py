"""What lane bench prints: a line per case, what failed and why, one run step by step, and two results side by side."""

from __future__ import annotations

import json
import math
import os
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from lane.core import past
from lane.core.config import LEVELS

from .case import Call, Calls, Run

Row = dict[str, Any]  # a line of results.jsonl: what one run of a case came to
# [(old values, new values)], one for each case, model and level
Pairs = Sequence[Sequence[Sequence[float]]]
HEAD = f"{'case':<28} {'outcome':>7} {'manner':>7} {'new in':>7} {'cached':>7} {'output':>7} {'cost':>9} {'seconds':>7} {'steps':>6} {'MiB':>5}"
GROUP = "case", "with", "model", "think"
NUMBERS = "new", "cached", "output", "cost", "seconds", "steps", "memory"  # new: input that no cache had


def mean(x: Sequence[float]) -> float:
    return sum(x) / len(x)


def lines(path: Path | str) -> list[Row]:
    return list(past.read(path))


def ran(row: Row) -> bool:
    """If the provider broke, a run says nothing about what is tested, and is left out."""
    return not row["status"].startswith("broken")


def held(row: Row, kind: str) -> bool:
    """A run that did not come to its end has not passed, whatever its files look like."""
    return all(row[kind].values()) and (kind == "manner" or row["status"] == "done")


def groups(rows: Iterable[Row], by: Sequence[str] = GROUP) -> dict[tuple[str, ...], list[Row]]:
    out: dict[tuple[str, ...], list] = {}
    for r in rows:
        out.setdefault(tuple(r[k] for k in by), []).append(r)
    return out


def short(names: Iterable[str]) -> dict[str, str]:
    """{name: its shortest end that no other has}, for folders and models."""
    ends = {
        n: ["/".join(n.rstrip("/").split("/")[i:]) for i in range(n.rstrip("/").count("/"), -1, -1)]
        for n in names
    }
    return {
        n: next((e for e in mine if sum(e in x for x in ends.values()) == 1), n) for n, mine in ends.items()
    }


def totals(rows: Iterable[Row]) -> dict[tuple[str, str], int]:
    """{(case, task): how many hidden tests it has}. A run that broke the imports of the tests has fewer, so the most counts."""
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        for what, (_, n) in r.get("tests", {}).items():
            out[r["case"], what] = max(n, out.get((r["case"], what), 1))
    return out


def share(row: Row, most: dict[tuple[str, str], int]) -> float:
    """The part of the hidden tests that pass, for each task and then for all."""
    return mean(
        [
            row["tests"][k][0] / most[row["case"], k] if k in row["tests"] else float(ok)
            for k, ok in row["outcome"].items()
        ]
        or [0]
    )


def line(name: str, rows: list[Row]) -> str:
    """The runs of one case, or of all with one variant, model and level."""
    good = [x for x in rows if ran(x)]
    avg = lambda k: mean([x["numbers"][k] for x in good] or [0])
    if not rows[0]["model"]:  # it measures
        out = f"{cut(name, 28):<28} " + ", ".join(
            f"{k} {number(k, avg(k))}" for k in (good[0]["numbers"] if good else ())
        )
    else:
        of = lambda kind: (
            f"{sum(held(x, kind) for x in good)}/{len(good)}" if any(x[kind] for x in good) else "–"
        )
        k = lambda x: f"{avg(x) / 1000:.{0 if avg(x) > 1e5 else 1}f}k"
        out = f"{cut(name, 28):<28} {of('outcome'):>7} {of('manner'):>7} {k('new'):>7} {k('cached'):>7} {k('output'):>7} {number('cost', avg('cost')):>9} {avg('seconds'):>7.0f} {avg('steps'):>6.1f} {avg('memory'):>5.0f}"
    more: list[str] = []
    if tasks := [x for x in good if "tests" in x]:
        more = [
            f"tasks {sum(sum(x['outcome'].values()) for x in tasks)}/{sum(len(x['outcome']) for x in tasks)}, hidden tests {mean([share(x, totals(tasks)) for x in tasks]):.0%}"
        ]
    for n, what in (
        (sum(x["status"] != "done" for x in good), "not done"),
        (len(rows) - len(good), "left out as broken"),
        (sum(x["numbers"].get("uncounted", 0) for x in rows), "requests without a count of tokens"),
    ):
        more += [f"{n} {what}"] if n else []
    return out + ("\n    " + "; ".join(more) if more else "")


def number(what: str, x: float) -> str:
    return f"${x:.{2 if x >= 100 else 4}f}" if what == "cost" else f"{x:.3g}" if x < 100 else f"{x:.0f}"


def planned(folder: Path) -> int:
    """How many runs a result was to have."""
    return json.loads((folder / "about.json").read_text()).get("runs", 0)


def summary(rows: list[Row], folder: Path) -> str:
    """A table for each variant, model and level, and what failed."""
    level = lambda t: LEVELS.index(t) if t in LEVELS else -1
    names, models, out = (
        short({r["with"] for r in rows}),
        short({r["model"] for r in rows}),
        [HEAD] if any(r["model"] for r in rows) else [],
    )
    for (w, m, t), those in sorted(
        groups(rows, GROUP[1:]).items(), key=lambda g: (*g[0][:2], level(g[0][2]))
    ):
        cases = sorted(groups(those, GROUP[:1]).items())
        out += ["", " · ".join(filter(None, (names[w], models[m], t))), *(line(c, x) for (c,), x in cases)]
        out += [line("all", those)] if m and len(cases) > 1 else []
    cost, missing = sum(r["numbers"].get("cost", 0) for r in rows), planned(folder) > len(rows)
    out += [
        "",
        f"{len(rows)}{f' of {planned(folder)}' if missing else ''} runs"
        + (f", {number('cost', cost)} in all" if cost else ""),
    ]
    return "\n".join(
        [
            *out,
            failures(rows, names, folder)
            or ("what is missing says nothing" if missing else "everything held"),
        ]
    )


def failures(rows: list[Row], names: Mapping[str, str], folder: Path) -> str:
    """Each check that did not hold, with the shortest reason; further runs with the same one are only named."""
    found: dict[tuple[str, ...], list[tuple[Row, str]]] = {}
    for r in rows:
        if r["status"] != "done":
            found.setdefault(("broken" if not ran(r) else "not done", r["case"], ""), []).append(
                (r, r["status"])
            )
        for kind in ("outcome", "manner") if ran(r) else ():
            for what, ok in r[kind].items():
                if not ok:
                    found.setdefault((kind, r["case"], what), []).append((r, r["why"][what]))
    order, out = ["broken", "not done", "outcome", "manner"], []
    for (kind, name, what), those in sorted(found.items(), key=lambda g: order.index(g[0][0])):
        r, why = min(those, key=lambda x: len(x[1]))
        more = [x["id"] for x, _ in those if x is not r]
        out += [
            f"\n{kind}: {cut(name + (' · ' + what if what else ''), 60)}  {r['id']} ({names[r['with']]} {r['think']})"
        ]
        out += (
            [f"    also {' '.join(more[:10])}{f' and {len(more) - 10} more' if len(more) > 10 else ''}"]
            if more
            else []
        )
        out += [f"    {x}" for x in why.split("\n")]
    return "\n".join(
        [*out, f"\n`lane bench show {os.path.relpath(folder)}/ID` prints a run step by step"] if out else []
    )


def cut(text: object, n: int) -> str:
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def excerpt(against: object) -> str:
    """What a check found, in a few lines."""
    if isinstance(against, Calls):
        rows = []
        for c in against[:2]:
            hit = re.search(against.regex, c.code, re.M) if against.regex else None
            text = (
                c.error or f"printed {len(c.output)} characters: {' '.join(c.code.split())}"
                if hit is None
                else c.code[c.code.rfind("\n", 0, hit.end()) + 1 :].split("\n")[0].strip()
            )
            rows.append(f"step {c.step} {c.tool}: " + cut(text, 160))
        return "\n".join(rows + ([f"and {len(against) - 2} more"] if len(against) > 2 else []))
    if isinstance(against, list | tuple | set):
        return cut(", ".join(map(str, sorted(against, key=str))), 300)
    return "it does not hold (the check gives no reason)" if against is True else cut(against, 500)


# -- one run ---------------------------------------------------------------------------------------------------------


def show(folder: Path, row: Row) -> str:
    run, n = Run.load(json.loads((folder / "trace.json").read_text())), row["numbers"]
    out = [
        f"{row['id']}  {row['case']}  {row['with']}, {row['model']} {row['think']}, seed {row['seed']}: {row['status']}",
        ", ".join(f"{k} {number(k, v)}" for k, v in n.items()),
        "",
        *_run(run, ""),
        "",
    ]
    for kind in ("outcome", "manner"):
        for what, ok in row[kind].items():
            out += [f"{'held  ' if ok else 'MISSED'} {kind}: {what}"] + (
                [] if ok else [f"         {x}" for x in row["why"][what].split("\n")]
            )
    return "\n".join([*out, "", f"files: {folder}"])


def _run(run: Run, pad: str) -> list[str]:
    out, step = [], 0
    for x in run.log:
        if x.step != step:
            step = x.step
            out.append(f"{pad}── {step}")
        if isinstance(x, Call):
            out += _block(
                f"{pad}{x.tool}{''.join(f' {k}={v}' for k, v in x.args.items() if x.code != json.dumps(x.args, ensure_ascii=False))}  ",
                x.code,
                40,
            )
            out += _block(
                f"{pad}  → {x.seconds:.1f} s{', went to the background' if x.background else ''}{', ' + x.error if x.error else ''}  ",
                x.output,
                14,
            )
        else:
            out += _block(f"{pad}{x.kind}: ", x.text, 6 if x.kind == "thought" else 30)
    for a in run.agents:
        out += [
            "",
            f"{pad}subagent {a.name}: {a.status}, {a.steps} steps, {a.ended - a.began:.0f} s",
            *_run(a, pad + "  │ "),
        ]
    return out


def _block(head: str, text: str, most: int) -> list[str]:
    rows = [cut(r, 200) for r in text.rstrip("\n").split("\n")]
    if len(rows) > most:
        rows = [*rows[: most * 2 // 3], f"… {len(rows) - most} lines …", *rows[-(most - most * 2 // 3) :]]
    pad = re.match(r"[ │]*", head)[0]
    return [head + rows[0]] if len(rows) == 1 else [head.rstrip(), *[f"{pad}    {r}" for r in rows]]


# -- two results -----------------------------------------------------------------------------------------------------


def diff(pairs: Pairs) -> float:
    """How much larger the new values are within the pairs. The result and its chance both come from this."""
    size = [min(len(a), len(b)) for a, b in pairs]
    return sum((mean(b) - mean(a)) * n for (a, b), n in zip(pairs, size, strict=True)) / sum(size)


def chance(pairs: Pairs, rounds: int = 4000) -> float:
    """How often a difference at least this large comes from chance alone: old and new runs are shuffled within each pair.
    pairs: [(old values, new values)], one for each case, model and level."""
    dice, real, hits = random.Random(0), abs(diff(pairs)), 0
    for _ in range(rounds):
        mixed: list[tuple[list[float], list[float]]] = []
        for a, b in pairs:
            x = [*a, *b]
            dice.shuffle(x)
            mixed.append((x[: len(a)], x[len(a) :]))
        hits += abs(diff(mixed)) >= real - 1e-9
    return (hits + 1) / (rounds + 1)


TOO_FEW = "too few runs to tell from chance"


def verdict(pairs: Pairs) -> str:
    if 2 / math.prod(math.comb(len(a) + len(b), len(a)) for a, b in pairs) > 0.05:
        return TOO_FEW
    p = chance(pairs)
    return f"hardly chance (p = {p:.3f})" if p < 0.05 else f"could be chance (p = {p:.2f})"


def compare(old: tuple[str, list[Row]], new: tuple[str, list[Row]]) -> str:
    """What is better or worse in the new one. Each is (name, rows). Runs are compared where case, model and level are the same;
    what the two have nothing in common of, such as the model, is what is compared."""
    many = lambda f: " → ".join(str(sum(map(f, rows))) for _, rows in (old, new))
    out = [
        f"{old[0]} → {new[0]}",
        f"runs     {many(ran)}, of them not done {many(lambda r: ran(r) and r['status'] != 'done')}; broken and left out {many(lambda r: not ran(r))}",
    ]
    a, b = ([r for r in rows if ran(r)] for _, rows in (old, new))
    most, by = totals(a + b), [k for k in GROUP if k == "case" or {r[k] for r in a} & {r[k] for r in b}]
    a, b = groups(a, by), groups(b, by)
    both = [k for k in b if k in a]
    if not both:
        return "\n".join([*out, "they have no case in common"])
    pairs = lambda f, keys: [([f(r) for r in a[k]], [f(r) for r in b[k]]) for k in keys]
    flat = lambda ps, i: [x for p in ps for x in p[i]]
    has = lambda kind, keys: [k for k in keys if all(any(r.get(kind) for r in side[k]) for side in (a, b))]
    talks = [k for k in both if b[k][0]["model"]]
    for kind in "outcome", "manner":
        if keys := has(kind, talks):
            out.append(f"{kind:<8} {_better(pairs(lambda r, kind=kind: held(r, kind), keys))}")
    if keys := has("tests", talks):
        n = [sum(len(r["outcome"]) for r in flat(pairs(lambda r: r, keys), i)) for i in (0, 1)]
        ps = pairs(lambda r: mean([*r["outcome"].values()] or [0]), keys)
        out.append(
            f"tasks    {_better(ps, *(f'{sum(sum(r["outcome"].values()) for k in keys for r in side[k])}/{m}' for side, m in zip((a, b), n, strict=True)))}"
        )
        ps = pairs(lambda r: share(r, most), keys)
        out.append(f"tests    {_better(ps, *(f'{mean(flat(ps, i)):.0%}' for i in (0, 1)))}")
    out += [
        f"{what:<8} {x}"
        for what in NUMBERS
        if talks and (x := _times(what, pairs(lambda r, what=what: r["numbers"][what], talks)))
    ]
    rows: list[str] = []
    for k in both:
        where = " ".join(
            [k[0], *(short([x])[x] for i, x in enumerate(k) if i and len({y[i] for y in both}) > 1)]
        )
        for kind in "outcome", "manner":
            for what in b[k][0][kind]:
                ps = pairs(lambda r, kind=kind, what=what: r[kind].get(what), [k])
                if None not in flat(ps, 0) + flat(ps, 1) and diff(ps):
                    rows.append(f"  {cut(f'{where}: {what}', 60)}  {_better(ps)}")
        for what in b[k][0]["numbers"] if k not in talks else ():
            if x := _times(what, pairs(lambda r, what=what: r["numbers"].get(what, 0), [k])):
                rows.append(f"  {where}: {what}  {x}")
    if rows:
        out += [
            "one by one (of twenty that are the same, one seems hardly chance by chance):",
            *(r.removesuffix(f", {TOO_FEW}") for r in rows),
        ]
    left = [" ".join(k) for k in {**a, **b} if k not in both]
    return "\n".join(
        out + ([f"only in one of them, not counted: {cut(', '.join(left), 300)}"] if left else [])
    )


def _better(pairs: Pairs, x: str = "", y: str = "") -> str:
    d, (a, b) = diff(pairs), ([v for p in pairs for v in p[i]] for i in (0, 1))
    against = " case by case" if d * (mean(b) - mean(a)) < 0 else ""  # they have unequal numbers of runs
    return f"{x or f'{sum(a)}/{len(a)}'} → {y or f'{sum(b)}/{len(b)}'}: {_word(d, 'better' + against, 'worse' + against, pairs)}"


def _times(what: str, pairs: Pairs) -> str:
    """Numbers are compared as ratios, so that one large case does not decide for all."""
    x, y = (mean([mean(p[i]) for p in pairs]) for i in (0, 1))
    log = lambda v, p: math.log(
        max(v, mean([*p[0], *p[1]]) / 100) or 1
    )  # a zero has no ratio, so it counts as a hundredth of the others
    logs = [[[log(v, p) for v in side] for side in p] for p in pairs] if x + y else None
    return (
        f"{number(what, x)} → {number(what, y)}, ×{math.exp(diff(logs)):.2f}: {_word(diff(logs), 'more', 'less', logs)}"
        if logs
        else ""
    )


def _word(d: float, up: str, down: str, pairs: Pairs) -> str:
    return "the same" if abs(d) < 1e-9 else f"{up if d > 0 else down}, {verdict(pairs)}"
