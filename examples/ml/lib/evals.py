"""What evals have written, as one row for each sample, whatever tool it was; and what differs between two runs."""

import itertools
import json
import math
import re
import statistics
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

Rows = str | Path | Iterable[Mapping[str, Any]]  # a run: the path of its files, or its rows
RUN = re.compile(
    r"_?\d{4}-\d\d-\d\dT[\d.+-]+_?|_[^\W_]{22}$"
)  # what differs in the names of files when a task runs again: the time, and the id of Inspect
LETTERS = {"C": 1.0, "P": 0.5, "I": 0.0, "N": 0.0}  # of Inspect: correct, partial, incorrect, no answer


def samples(path: str | Path) -> list[dict[str, Any]]:
    """Rows with id, input, target, answer and the scores as numbers, from a file or a folder of lm-eval (samples_*.jsonl),
    lighteval (details_*.parquet), Inspect (.json, .eval), or from any JSON, JSONL, CSV or Parquet file, whose rows stay as they are.
    A gs:// address of one file is fetched first.
    Of a task that ran several times in a folder only the newest file of each model counts; its name stands before the id, as each task counts from 0.

    show(samples("out/samples_gsm8k_2026.jsonl"), "gsm8k")
    """
    if str(path).startswith("gs://"):
        from lane.live import display

        path = display._fetched(str(path))
    path = Path(path)
    if path.is_dir():
        files = [
            f for end in ("samples_*.jsonl", "details_*.parquet", "*.eval") for f in sorted(path.rglob(end))
        ]
        files = files or [
            f
            for f in sorted(path.rglob("*.json"))
            if "samples" in (x := json.loads(f.read_text())) and "eval" in x
        ]
        if not files:
            raise FileNotFoundError(f"there are no samples in {path}")
        newest = {
            (RUN.sub("", str(f.relative_to(path).with_suffix(""))), _model(f)): f for f in files
        }  # they are sorted, so the last one stays
        models = Counter(task for task, _ in newest)
        return [
            {
                "file": str(f.relative_to(path)),
                **r,
                "id": " ".join([Path(task).name, *[model] * (models[task] > 1), str(r.get("id"))]),
            }
            for (task, model), f in newest.items()
            for r in samples(f)
        ]
    return [_row(r) for r in _rows(path)]


def summary(runs: str | Path | Mapping[str, Rows] | Iterable[str | Path]) -> list[dict[str, Any]]:
    """One row for each run: how many samples, and the mean of each score with its standard error; "of" says how many samples have
    the score, if not all. runs: paths, or {name: path or rows}.

    show(summary({"base": "out/base.jsonl", "tuned": "out/tuned.jsonl"}), "evals")
    """
    runs = [runs] if isinstance(runs, (str, Path)) else runs
    out = []
    for name, x in (runs if isinstance(runs, dict) else {str(p): p for p in runs}).items():
        rows = _load(x)
        row = {"run": name, "samples": len(rows)}
        for k in scores(rows):
            v = [float(r[k]) for r in rows if _number(r.get(k))]
            row |= {
                k: statistics.fmean(v),
                f"{k} ±": statistics.stdev(v) / math.sqrt(len(v)) if len(v) > 1 else None,
                **({f"{k} of": len(v)} if len(v) < len(rows) else {}),
            }
        out.append(row)
    return out


def compare(a: Rows, b: Rows, score: str | None = None, on: str = "id") -> list[dict[str, Any]]:
    """The samples whose score differs between two runs (paths or rows), what got worse most first. score: which one, if there are several.

    show(compare("out/base.jsonl", "out/tuned.jsonl"), "flips")
    """
    a, b = _load(a), _load(b)
    both = [k for k in scores(a) if k in scores(b) and k != on]
    if score is None and len(both) != 1:
        raise ValueError(f"which score? There are {', '.join(both) or 'none that both have'}")
    score = score or both[0]
    one, two = _by(a, on), _by(b, on)
    if not one.keys() & two.keys():
        raise ValueError(
            f"no {on} is in both runs, such as {next(iter(one), None)!r} and {next(iter(two), None)!r}; on= names another column"
        )
    pairs = [
        (k, one[k], two[k])
        for k in one.keys() & two.keys()
        if _number(one[k].get(score)) and _number(two[k].get(score))
    ]
    out = []
    for k, x, y in pairs:
        if x[score] != y[score]:
            out.append(
                {
                    on: k,
                    "a": x[score],
                    "b": y[score],
                    "change": y[score] - x[score],
                    "input": x.get("input"),
                    "target": x.get("target"),
                    "answer a": x.get("answer"),
                    "answer b": y.get("answer"),
                }
            )
    if lost := len(one.keys() | two.keys()) - len(pairs):
        print(f"{lost} samples do not have {score} in both runs and are left out")
    return sorted(out, key=lambda r: (r["change"], str(r[on])))


def scores(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The columns that hold a score: numbers, but no id, no count of tokens and the like."""
    names = dict.fromkeys(k for r in rows for k in r)
    return [
        k
        for k in names
        if k not in NOT
        and any(_number(r.get(k)) for r in rows)
        and all(isinstance(r.get(k), (int, float, type(None))) for r in rows)
    ]


NOT = {"id", "doc_id", "epoch", "index", "seed", "step", "n", "tokens", "seconds"}


def _number(x: object) -> bool:
    return isinstance(x, (int, float)) and not (isinstance(x, float) and not math.isfinite(x))


def _load(x: Rows) -> list[dict[str, Any]]:
    return samples(x) if isinstance(x, (str, Path)) else [_row(r) for r in x]


def _by(rows: Sequence[dict[str, Any]], on: str) -> dict[Any, dict[str, Any]]:
    out = {r.get(on): r for r in rows}
    if None in out:
        raise ValueError(f"there are rows without {on!r}; on= names the column that is the same in both runs")
    if len(out) < len(rows):
        raise ValueError(
            f"{len(rows) - len(out)} rows have the same {on!r} as another; on= names a column that tells them apart"
        )
    return out


def _rows(path: Path) -> Iterable[dict[str, Any]]:
    kind = path.suffix.lower()
    if kind == ".parquet":
        import polars

        return polars.read_parquet(path).to_dicts()
    if kind == ".eval":
        from inspect_ai.log import read_eval_log

        return _inspect(read_eval_log(str(path)).model_dump(mode="json"))
    if kind in (".csv", ".tsv"):
        from lane.live import tables

        with tables.Lines(path) as f:  # not tables.read(), which ends where the screen has enough
            columns = {
                name: tables._numbers(cells)
                for name, *cells in itertools.zip_longest(*tables._records_of(f, kind), fillvalue="")
            }
        return [dict(zip(columns, r, strict=True)) for r in zip(*columns.values(), strict=True)]
    if kind == ".json":
        x = json.loads(path.read_text())
        if isinstance(x, dict):
            return (
                _inspect(x)
                if "samples" in x and "eval" in x
                else next(
                    (v for v in x.values() if isinstance(v, list) and v and isinstance(v[0], dict)), [x]
                )
            )
        return x
    return [json.loads(x) for x in path.read_text().split("\n") if x.strip()]


def _model(f: Path) -> str:
    """The model of a log of Inspect, which writes those of all models into one folder. For other tools the path names it."""
    if f.suffix == ".eval":
        from inspect_ai.log import read_eval_log

        return read_eval_log(str(f), header_only=True).eval.model
    return json.loads(f.read_text())["eval"].get("model", "") if f.suffix == ".json" else ""


def _inspect(log: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    for s in log.get("samples") or []:
        out = s.get("output") or {}
        row = {
            "id": f"{s['id']}" + (f" #{s['epoch']}" if s.get("epoch", 1) > 1 else ""),
            "input": s.get("input"),
            "target": s.get("target"),
            "answer": out.get("completion"),
        }
        for name, x in (s.get("scores") or {}).items():
            v = x.get("value")
            row |= (
                {f"{name}.{k}": LETTERS.get(y, y) for k, y in v.items()}
                if isinstance(v, dict)
                else {name: LETTERS.get(v, v) if isinstance(v, str) else v}
            )
        yield row


def _row(r: Mapping[str, Any]) -> dict[str, Any]:
    """The same columns for all; what is not known stays as it is."""
    if "doc_id" in r and "filtered_resps" in r:  # lm-eval
        args = r.get("arguments")
        first = next(iter(args.values()), {}) if isinstance(args, dict) else {}
        said, name = r["filtered_resps"], r.get("filter") if r.get("filter") != "none" else None
        return {
            "id": f"{r['doc_id']}" + (f" {name}" if name else ""),
            "input": first.get("arg_0") if isinstance(first, dict) else None,
            "target": r.get("target"),
            "answer": said[0] if isinstance(said, list) and len(said) == 1 else said,
            **{f"{k},{name}" if name else k: r[k] for k in r.get("metrics") or [] if k in r},
        }  # named as in the results of lm-eval
    d, m = r.get("doc") or r.get("__doc__"), r.get("model_response") or r.get("__model_response__")
    if isinstance(d, dict) and isinstance(m, dict):  # lighteval
        gold, choices = d.get("gold_index"), d.get("choices") or []
        golds = [
            choices[i].strip()
            for i in (gold if isinstance(gold, list) else [gold])
            if isinstance(i, int) and i < len(choices)
        ]
        said = m.get("text_post_processed") or m.get("text") or []
        return {
            "id": d.get("id"),
            "input": d.get("query"),
            "target": golds[0] if len(golds) == 1 else golds,
            "answer": said[0] if len(said) == 1 else said,
            **(r.get("metric") or r.get("__metric__") or {}),
        }
    return dict(r)
