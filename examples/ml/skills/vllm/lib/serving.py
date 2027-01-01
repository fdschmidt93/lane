"""A running vLLM server: is it there, how busy is it, how much can it do. Each takes its address, such as that of a tunnel."""

import http.client
import json
import random
import re
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from typing import Any

WORDS = "time year people way day man thing woman life child world school state family student group country problem hand part place case week".split()


def ready(url: str = "http://localhost:8000", patience: float = 1800) -> dict[str, Any]:
    """Wait until the server answers, and say what it serves: {"id": …, "max_model_len": …}. Loading a large model takes minutes.

    bg(ready, url, name="ready")  # you are told when it is
    """
    end = time.monotonic() + patience
    while True:
        try:
            return json.loads(_get(url, "/v1/models"))["data"][0]
        except (OSError, http.client.HTTPException, ValueError) as e:
            if time.monotonic() > end:
                raise TimeoutError(f"{url} did not answer for {patience:.0f} s: {e}") from None
        time.sleep(2)


def load(url: str = "http://localhost:8000", seconds: float = 5) -> dict[str, float | None]:
    """What the server does now, measured over some seconds.

    loop.timer(15, lambda: show([load(url)], "server"), repeat=True)
    """
    a, t = metrics(url), time.monotonic()
    time.sleep(seconds)
    b, t = metrics(url), time.monotonic() - t

    def more(name: str) -> float:
        return b.get(name, 0) - a.get(name, 0)

    def mean(name: str) -> float | None:  # of the requests that got there meanwhile
        n = more(f"{name}_count")
        return round(1000 * more(f"{name}_sum") / n, 1) if n else None

    asked = more("prefix_cache_queries_total")
    return {
        "running": int(b.get("num_requests_running", 0)),
        "waiting": int(b.get("num_requests_waiting", 0)),
        "cache full %": round(100 * b.get("kv_cache_usage_perc", b.get("gpu_cache_usage_perc", 0)), 1),
        "read tok/s": round(more("prompt_tokens_total") / t),
        "written tok/s": round(more("generation_tokens_total") / t),
        "first token ms": mean("time_to_first_token_seconds"),
        "next token ms": mean("inter_token_latency_seconds") or mean("time_per_output_token_seconds"),
        "prefix hits %": round(100 * more("prefix_cache_hits_total") / asked, 1) if asked else None,
        "preempted": int(
            b.get("num_preemptions_total", 0)
        ),  # since it started: requests thrown out as the cache was full
    }


def metrics(url: str = "http://localhost:8000") -> dict[str, float]:
    """All numbers of /metrics, {name without "vllm:": value}, summed over the engines; histograms only as _sum and _count."""
    out: dict[str, float] = {}
    for name, _, value in re.findall(r"^vllm:(\w+)(\{.*\})? (\S+)", _get(url, "/metrics"), re.M):
        if not name.endswith(("_bucket", "_created", "_info")):
            out[name] = out.get(name, 0) + float(value)
    return out


def bench(
    url: str = "http://localhost:8000",
    rates: Iterable[float] = (1, 4, 16),
    *,
    seconds: float = 30,
    words: int = 500,
    tokens: int = 200,
    prompts: Sequence[str] | None = None,
    model: str | None = None,
    out: str | None = None,
) -> list[dict[str, Any]]:
    """How the server does at so many new requests per second: a row for each rate, printed as it is done; in `out` as JSONL, too.

    Without `prompts` each has about `words` words by chance, so that no prefix is in the cache; each answer has exactly `tokens` tokens.
    It has enough when "done/s" stays behind the rate and "first p90" grows. Through a tunnel this is good enough to compare settings of the
    server; for numbers to publish run `vllm bench serve` on the pod.

    job = bg(bench, url, (1, 2, 4, 8, 16), out="bench.jsonl"); show("bench.jsonl", "bench")
    """
    model, rows = model or ready(url, 0)["id"], []
    if out:
        open(out, "w").close()
    for rate in rates:
        results: list[dict[str, Any]] = []
        threads: list[threading.Thread] = []
        began = time.monotonic()
        while (at := time.monotonic() - began) < seconds:
            text = random.choice(prompts) if prompts else " ".join(random.choices(WORDS, k=words))
            t = threading.Thread(
                target=lambda text=text: results.append(_one(url, model, text, tokens)), daemon=True
            )
            t.start(), threads.append(t)
            time.sleep(
                random.expovariate(rate) if len(threads) > 1 else min(1 / rate, max(0, seconds - at))
            )  # as people come: not evenly
        for t in threads:
            t.join()
        took, good = time.monotonic() - began, [r for r in results if "error" not in r]
        row = {
            "rate": rate,
            "requests": len(results),
            "failed": len(results) - len(good),
            "done/s": round(len(good) / took, 2),
            "tok/s": round(sum(r["tokens"] for r in good) / took),
            **{
                f"{what} {name} ms": _part([r[key] for r in good], p)
                for what, key in (("first", "first"), ("next", "next"))
                for name, p in (("p50", 50), ("p90", 90))
            },
        }
        if len(good) < len(results):
            row["error"] = next(r["error"] for r in results if "error" in r)
        rows.append(row)
        print(json.dumps(row), flush=True)
        if out:
            with open(out, "a") as f:
                f.write(json.dumps(row) + "\n")
    return rows


def _one(url: str, model: str, text: str, tokens: int) -> dict[str, Any]:
    """One streamed answer: seconds until its first token, and between the tokens after it."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": tokens,
        "min_tokens": tokens,
        "ignore_eos": True,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    began, first, last, n = time.monotonic(), None, None, 0
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/v1/chat/completions",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=600) as r:
            for line in r:
                if not line.startswith(b"data: {"):
                    continue
                x = json.loads(line[6:])
                if "error" in x:
                    return {"error": str(x["error"])[:300]}
                if x.get("usage"):
                    n = x["usage"]["completion_tokens"]
                if any(v for c in x.get("choices", []) for k, v in c["delta"].items() if k != "role"):
                    last = time.monotonic()
                    first = first or last
    except urllib.error.HTTPError as e:
        return {"error": f"{e.code} {e.read().decode(errors='replace')[:300]}"}
    except (OSError, http.client.HTTPException, ValueError) as e:
        return {"error": f"{type(e).__name__}: {e}"}
    if first is None:
        return {"error": "an answer without text"}
    return {"first": 1000 * (first - began), "next": 1000 * (last - first) / max(1, n - 1), "tokens": n}


def _part(values: Sequence[float], p: int) -> float | None:
    if len(values) < 2:
        return round(values[0], 1) if values else None
    return round(statistics.quantiles(values, n=100, method="inclusive")[p - 1], 1)


def _get(url: str, path: str) -> str:
    with urllib.request.urlopen(url.rstrip("/") + path, timeout=10) as r:
        return r.read().decode()
