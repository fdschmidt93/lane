"""examples/ml/skills/vllm/lib/serving.py against a server that is made up."""

import http.server
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

METRICS = """# HELP vllm:num_requests_running Number of requests
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{{engine="0",model_name="org/m, v}}2"}} 3.0
vllm:num_requests_running{{engine="1",model_name="org/m, v}}2"}} 4.0
vllm:num_requests_waiting{{engine="0",model_name="m"}} 2.0
vllm:kv_cache_usage_perc{{engine="0",model_name="m"}} 0.255
vllm:prompt_tokens_total{{engine="0",model_name="m"}} {read}
vllm:generation_tokens_total{{engine="0",model_name="m"}} {n}
vllm:time_to_first_token_seconds_bucket{{engine="0",le="0.1",model_name="m"}} 7
vllm:time_to_first_token_seconds_sum{{engine="0",model_name="m"}} {ttft}
vllm:time_to_first_token_seconds_count{{engine="0",model_name="m"}} {n}
python_gc_objects_collected_total{{generation="0"}} 1.0
"""


@pytest.fixture
def server(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "examples/ml/skills/vllm/lib"))
    sys.modules.pop("serving", None)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            it.n += 100
            if self.path == "/v1/models":
                code, text = (
                    (200, json.dumps({"data": [{"id": "org/m", "max_model_len": 4096}]}))
                    if it.n > it.opens
                    else (503, "")
                )
            else:
                code, text = 200, METRICS.format(n=it.n, read=1e6 + it.n * 10, ttft=it.n * 0.05)
            self.send_response(code), self.end_headers(), self.wfile.write(text.encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            it.asked.append(body)
            if len(it.asked) == it.refuses:
                self.send_response(400), self.end_headers(), self.wfile.write(b"too long")
                return
            self.send_response(200), self.end_headers()
            time.sleep(0.1)
            say = lambda **x: (
                self.wfile.write(b"data: " + json.dumps(x).encode() + b"\n\n"),
                self.wfile.flush(),
            )
            say(choices=[{"delta": {"role": "assistant", "content": ""}}])
            for i in range(5):
                say(choices=[{"delta": {"reasoning" if i < 2 else "content": "x"}}])
                time.sleep(0.02)
            say(choices=[], usage={"completion_tokens": 5})
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *a):
            pass

    it = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    it.n, it.asked, it.refuses, it.opens, it.url = 0, [], 0, 0, f"http://127.0.0.1:{it.server_port}"
    threading.Thread(target=it.serve_forever, daemon=True).start()
    yield it
    it.shutdown()


def test_ready(server, monkeypatch):
    import serving
    from serving import ready

    quick = types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: time.sleep(s / 100))
    monkeypatch.setattr(serving, "time", quick)
    server.opens = 200  # it answers the third time
    assert ready(server.url)["max_model_len"] == 4096
    with pytest.raises(TimeoutError):
        ready("http://127.0.0.1:9", patience=0)


def test_load(server):
    from serving import load

    x = load(server.url, seconds=0.2)
    assert (
        x["running"],
        x["waiting"],
        x["cache full %"],
        x["first token ms"],
        x["next token ms"],
        x["prefix hits %"],
    ) == (7, 2, 25.5, 50.0, None, None)
    assert 0 < x["written tok/s"] <= 500 and x["read tok/s"] == pytest.approx(10 * x["written tok/s"], abs=10)


def test_bench(server, tmp_path):
    import random

    from serving import bench

    random.seed(1)
    server.refuses = 3
    rows = bench(server.url, rates=(20, 60), seconds=0.6, tokens=5, out=str(tmp_path / "b.jsonl"))
    assert [json.loads(x) for x in (tmp_path / "b.jsonl").read_text().splitlines()] == rows
    slow, fast = rows
    assert (
        slow["failed"] == 1
        and "too long" in slow["error"]
        and fast["failed"] == 0
        and fast["requests"] > slow["requests"] > 4
    )
    assert slow["first p50 ms"] >= 100 and slow["first p50 ms"] > slow["next p50 ms"] > 15
    assert len({b["messages"][0]["content"] for b in server.asked}) == len(
        server.asked
    )  # nothing in the cache of prefixes
