"""The only process with your keys. It passes the requests of a harness on as they are, only with the key, and only to the models that were chosen,
and writes down what each has used: so all harnesses are measured in the same way, whatever they say themselves.

`python -m lane.bench.relay JSON` listens on a unix socket at /RUN/MODEL/…, where MODEL is a number, and prints what a harness may know of the models."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2

from lane.core import config
from lane.providers import OWN, ProviderError, Registry, common, levels
from lane.providers.registry import ready

if TYPE_CHECKING:
    from lane.providers.registry import Model

KEY = "the-relay-has-it"  # what the harness takes for the key; it says in which header the real one belongs
KNOWN = (
    "id",
    "name",
    "api",
    "reasoning",
    "contextWindow",
    "maxTokens",
    "cost",
    "thinkingLevelMap",
    "input",
    "samplingParams",
    "samplingParamsByThinkingLevel",
)


def shown(model: Model) -> dict[str, Any]:
    """The model for a harness: what lane guesses from its address is said, since there it has another one."""
    guessed = OWN[model["api"]].compat(model)
    return {k: model[k] for k in KNOWN if model.get(k) is not None} | {
        "compat": {k: v for k, v in guessed.items() if v is not None}
    }


def usage(event: dict[str, Any]) -> dict[str, int]:
    """What an event of any of the APIs says about tokens."""
    for x in (event, event.get("response"), event.get("message"), *(event.get("choices") or [])[:1]):
        if isinstance(x, dict) and (u := x.get("usage") or x.get("usageMetadata")):
            return common.told(u)
    return {}


ENDED = re.compile(rb'"finish_?[rR]eason": ?"|message_stop|response\.(completed|incomplete)')
OURS = 400, 413, 422  # the harness asked for something impossible, such as more than fits into the context


class Relay(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Server  # ty: ignore[incompatible-mutable-override]

    def address_string(self) -> str:
        return "local"

    def log_message(self, *a: object) -> None:  # ty: ignore[incompatible-method-override]
        pass

    def do_POST(self) -> None:
        s, began, self.close_connection = self.server, time.time(), True
        raw = self.rfile.read(int(self.headers["content-length"]))
        run, _, rest = self.path.removeprefix("/").partition("/")
        if not re.fullmatch("[0-9a-f]{6}", run) or not (Path(s.out) / run).is_dir():
            return self.end("", {}, 400, "there is no such run")
        number, _, rest = rest.partition("/")
        model, body = s.models[int(number)], json.loads(raw)
        row = {
            "at": began,
            "model": f"{model['provider']}/{model['id']}",
            "messages": len(body.get("messages") or body.get("input") or body.get("contents") or []),
            "size": len(raw),
        }
        if {body.get("model"), *re.findall(r"models/([^:/?]+)", rest)} - {None} != {model["id"]}:
            return self.end(run, row, 400, "this model was not chosen for the benchmark")
        if s.cap and s.spent.get(run, 0) >= s.cap:
            return self.end(run, row | {"cap": True}, 402, f"the cap of ${s.cap:g} for a run is reached")
        used: dict[str, int] = {}
        tail, whole, first, status, ended = b"", b"", None, 502, False
        try:
            key = (
                s.registry.key(model) or ""
            )  # each time, as lane does it: one from a command may be valid only for an hour
            m = ready(model, key)
            given = {k.lower() for k in m["headers"]} | {
                "host",
                "content-length",
                "connection",
                "accept-encoding",
            }
            head = {
                **{k: v.replace(KEY, key) for k, v in self.headers.items() if k.lower() not in given},
                **m["headers"],
                "accept-encoding": "identity",
            }
            base, _, query = m["baseUrl"].partition("?")
            url = f"{base.rstrip('/').replace('{run}', run)}/{rest.replace(KEY, key)}"
            with s.client.stream(
                "POST", url + (query and f"{'&' if '?' in url else '?'}{query}"), headers=head, content=raw
            ) as r:
                status = r.status_code
                pieces = (
                    r.iter_raw()
                    if status == 200
                    else [common.hide(r.read().decode(errors="replace"), m["secrets"]).encode()]
                )  # some quote the key
                self.send_response(status)
                for h in ("content-type", "retry-after", "retry-after-ms", "x-should-retry"):
                    if h in r.headers:
                        self.send_header(h, r.headers[h])
                self.send_header("connection", "close"), self.end_headers()
                stream = "event-stream" in r.headers.get("content-type", "event-stream")
                for piece in pieces:
                    first = first or time.time()
                    self.wfile.write(piece), self.wfile.flush()
                    whole = whole + piece if status != 200 or not stream else b""
                    *lines, tail = (tail + piece).split(b"\n")
                    for line in lines:
                        ended = ended or bool(ENDED.search(line))
                        if line.startswith(b"data:") and b"sage" in line:
                            with contextlib.suppress(ValueError, AttributeError):
                                used |= usage(json.loads(line[5:]))
            if status != 200:
                row["refused" if status in OURS else "fault"] = f"{status} {whole.decode()[:200]}"
            elif whole:
                with contextlib.suppress(ValueError, AttributeError):
                    used = usage(json.loads(whole))
            elif not ended:
                row["fault"] = "the reply broke off"
        except OSError:
            row["stopped"] = True  # by the harness
        except (ProviderError, httpx2.HTTPError) as e:
            row["fault"] = type(e).__name__
        u = OWN[model["api"]].usage(model, used) if used else None
        given = u.pop("cost", None) if u else None
        self.note(
            run,
            row
            | {
                "status": status,
                "usage": u,
                "cost": given if given is not None else common.cost(model, u) or 0,
                "seconds": round(time.time() - began, 3),
                "first": round((first or time.time()) - began, 3),
            },
        )

    def end(self, run: str, row: dict[str, Any], status: int, why: str) -> None:
        text = json.dumps({"error": {"message": why}}).encode()
        (
            self.send_response(status),
            self.send_header("content-type", "application/json"),
            self.send_header("content-length", str(len(text))),
            self.send_header("connection", "close"),
            self.end_headers(),
        )
        self.wfile.write(text)
        if run:
            self.note(run, row | {"status": status, "refused": f"{status} {why}", "usage": None, "cost": 0})

    def note(self, run: str, row: dict[str, Any]) -> None:
        s = self.server
        with s.lock:
            s.spent[run] = s.spent.get(run, 0) + row["cost"]
            with open(Path(s.out) / run / "requests.jsonl", "a") as f:
                f.write(json.dumps(row) + "\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads, request_queue_size = True, 512
    out: str
    models: list[Model]
    registry: Registry
    cap: float | None
    spent: dict[str, float]  # {run: dollars}
    lock: threading.Lock
    client: httpx2.Client


def main(out: str, socket: str, models: list[str | None], cap: float | None) -> None:
    """models: names as for lane -m; None is your default. All that is wrong with them is said now."""
    registry = Registry(config.user_dir())
    if models == [None]:
        s, _ = config.load(Path.cwd())
        if not s.get("defaultModel"):
            raise SystemExit("no model is chosen; add -m NAME (`lane models` lists them)")
        models = ["/".join(filter(None, (s.get("defaultProvider"), s["defaultModel"])))]
    try:
        found = [registry.find(m) for m in models]  # ty: ignore[invalid-argument-type]
        for m in found:
            if m["api"] not in OWN:
                raise SystemExit(f"{m['provider']}/{m['id']}: lane bench cannot measure the API {m['api']}")
            ready(m, registry.key(m))
    except ProviderError as e:
        raise SystemExit(str(e)) from None
    server = Server(socket, Relay)
    server.out, server.models, server.registry, server.cap, server.spent, server.lock = (
        out,
        found,
        registry,
        cap,
        {},
        threading.Lock(),
    )
    server.client = httpx2.Client(
        timeout=httpx2.Timeout(600, connect=30, pool=None), limits=httpx2.Limits(max_connections=None)
    )
    print(
        json.dumps([{"provider": m["provider"], "model": shown(m), "levels": levels(m)} for m in found]),
        flush=True,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.read(0, 1)  # it ends with the bench


if __name__ == "__main__":
    main(**json.loads(sys.argv[1]))
