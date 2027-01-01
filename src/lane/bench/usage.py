"""How agents used their harness, counted from their logs: only numbers, nothing of what they wrote."""

from __future__ import annotations

import ast
import difflib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from statistics import median

from . import harness, report
from .case import Call, Run

KIT = "bash", "bg", "edit", "write", "agent", "show", "wake", "loop"  # functions that lane gives a cell


def table(names: list[str], find: Callable[[str], tuple[Path, str | None]]) -> str:
    """For each result (by harness and level) or folder of logs: what was called, what went wrong, and what the model had to read."""
    parts: dict[str, list[Run]] = {}
    for name in names:
        p = Path(name)
        if (
            p.is_dir()
            and not (p / "results.jsonl").exists()
            and (found := harness.lane_runs(p) or harness.pi_runs(p))
        ):
            parts[name] = found
            continue
        folder, _ = find(name)
        rows = [r for r in report.lines(folder / "results.jsonl") if r["model"]]
        variants, models = (report.short({r[k] for r in rows}) for k in ("with", "model"))
        for r in rows:
            if (folder / r["id"] / "trace.json").exists():
                parts.setdefault(
                    f"{folder.name}: {variants[r['with']]} · {models[r['model']]} · {r['think']}", []
                ).append(Run.load(json.loads((folder / r["id"] / "trace.json").read_text())))
    return "\n\n".join(
        f"{name}\n" + "\n".join(f"  {a:<24} {b}" for a, b in count(every(runs)))
        for name, runs in parts.items()
    )


def every(runs: list[Run]) -> list[Run]:
    return [r for x in runs for r in (x, *every(x.agents))]


def count(runs: list[Run]) -> Iterator[tuple[str, str]]:
    calls = [c for r in runs for c in r.calls]
    steps = sum(r.steps for r in runs)
    yield "sessions", f"{len(runs)}, {steps} steps, {len(calls)} calls"
    if not calls:
        return
    share = lambda n, of=None: f"{100 * n / max(1, len(calls) if of is None else of):.0f}%"
    common = lambda names, n=14: ", ".join(f"{k} {v}" for k, v in Counter(names).most_common(n)) or "none"
    per: Counter[tuple[int, int]] = Counter((i, c.step) for i, r in enumerate(runs) for c in r.calls)
    yield (
        "calls in a step",
        f"{len(calls) / len(per):.2f}; {share(sum(v > 1 for v in per.values()), len(per))} of the steps that call have several",
    )
    yield "tools", common(c.tool + (" %%bash" if c.code.lstrip().startswith("%%") else "") for c in calls)
    yield "functions of lane", common(f for c in calls if c.tool == "python" for f in functions(c.code))
    yield "programs", common((p for c in calls for p in programs(c)), 20)
    sizes = sorted(len(c.output) for c in calls)
    yield (
        "characters of output",
        f"median {median(sizes):.0f}, 9 of 10 below {sizes[int(len(sizes) * 0.9)]}, most {sizes[-1]}; {share(sum(bool(re.search(r'characters left out|more (characters|lines)', c.output)) for c in calls))} were cut",
    )
    yield (
        "went wrong",
        f"{share(sum(bool(c.error) for c in calls))}: {common(re.split(r'[: ]', c.error)[0] if not c.error.startswith('exit') else c.error for c in calls if c.error)}",
    )
    yield "went to the background", share(sum(c.background for c in calls))
    again = [repeats([c.code for c in r.calls]) for r in runs]
    yield (
        "written again",
        f"{share(sum(n for n, _ in again))} of the calls are more than 75% the same as an earlier one, with {share(sum(m for _, m in again), sum(len(c.code) for c in calls))} of the code",
    )
    new, read = sources(runs)
    yield "what the model reads", "characters once; and as often as a request had them"
    for k, v in new.most_common():
        yield f"  {k}", f"{v:>10} {share(v, new.total()):>4}   {share(read[k], read.total()):>4}"


def functions(code: str) -> list[str]:
    """Names of lane's functions that a cell calls."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    called = [n.func for n in ast.walk(tree) if isinstance(n, ast.Call)]
    return [f.id for f in called if isinstance(f, ast.Name) and f.id in KIT] + [
        f"me.{f.attr}"
        for f in called
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "me"
    ]


def programs(call: Call) -> list[str]:
    """Names of the programs that a shell script starts."""
    import tree_sitter
    import tree_sitter_bash

    script = (
        call.code.split("\n", 1)[-1]
        if call.code.lstrip().startswith("%%")
        else call.code
        if call.tool == "bash"
        else ""
    )
    todo, found = (
        [
            tree_sitter.Parser(tree_sitter.Language(tree_sitter_bash.language()))
            .parse(script.encode())
            .root_node
        ],
        [],
    )
    while todo:
        n = todo.pop()
        found += [n.text.decode(errors="replace").rpartition("/")[2]] if n.type == "command_name" else []
        todo += reversed(n.children)
    return found


def repeats(codes: list[str]) -> tuple[int, int]:
    """How many are nearly the same as an earlier one, from 25 words on, and how long those are."""
    seen: list[list[str]] = []
    n, size = 0, 0
    for code in codes:
        words = re.findall(r"\w+|[^\w\s]", code)
        if len(words) < 25:
            continue
        for old in seen[-60:]:
            m = difflib.SequenceMatcher(None, words, old, autojunk=False)
            if (
                0.6 < len(old) / len(words) < 1.7
                and m.real_quick_ratio() > 0.75
                and m.quick_ratio() > 0.75
                and m.ratio() > 0.75
            ):
                n, size = n + 1, size + len(code)
                break
        seen.append(words)
    return n, size


def sources(runs: list[Run]) -> tuple[Counter[str], Counter[str]]:
    """Characters by where they come from: once, and multiplied with the requests that had them (without a shortening of the conversation)."""
    new: Counter[str] = Counter()
    read: Counter[str] = Counter()
    for r in runs:
        rows = [("system prompt", 0, r.prompt)]
        for x in r.log:
            rows += (
                [("its calls", x.step, len(x.code)), ("output", x.step, len(x.output))]
                if isinstance(x, Call)
                else [
                    (
                        {
                            "user": "the user",
                            "heard": "news",
                            "thought": "its thoughts",
                            "said": "its answers",
                        }[x.kind],
                        x.step,
                        len(x.text),
                    )
                ]
            )
        for kind, step, size in rows:
            new[kind] += size
            read[kind] += size * max(0, r.steps - step)
    return new, read
