"""examples/ml: inference against a server that is made up, and what evals have written."""

import base64
import http.server
import json
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ML = Path(__file__).parent.parent / "examples/ml"
LIB = ML / "skills/vllm/lib"


@pytest.fixture(autouse=True)
def lib(monkeypatch):
    monkeypatch.syspath_prepend(str(ML / "lib"))
    monkeypatch.syspath_prepend(str(LIB))


@pytest.fixture
def server():
    """As much of vLLM as is used. server.fail(body) → a status instead of an answer."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                it.asked.append((self.path, body))
            code, out = it.fail(body) or 200, {"error": "no"}
            if code == "drop":
                self.close_connection = True
                return self.connection.close()
            if code == 200:
                if self.path == "/score":
                    out = {
                        "data": [{"index": i, "score": len(d)} for i, d in enumerate(body["documents"])][::-1]
                    }
                elif self.path == "/v1/embeddings":
                    out = {
                        "data": [
                            {
                                "embedding": base64.b64encode(
                                    struct.pack("<2f", 1, len(body["input"]))
                                ).decode()
                            }
                        ]
                    }
                else:
                    out = {
                        "choices": [
                            {
                                "message": {"content": body["messages"][-1]["content"].upper()},
                                "finish_reason": "stop",
                            }
                        ]
                    }
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    lock, it = threading.Lock(), http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    it.asked, it.fail, it.url = [], lambda body: None, f"http://127.0.0.1:{it.server_port}"
    threading.Thread(target=it.serve_forever, daemon=True).start()
    yield it
    it.shutdown()


def lines(f):
    return [json.loads(x) for x in Path(f).read_text().splitlines()]


def test_only_what_is_missing_is_asked(server, tmp_path):
    from infer import infer

    out, rows = str(tmp_path / "runs/a.jsonl"), [{"id": i, "prompt": f"text {i}"} for i in range(60)]
    server.fail = lambda b: 400 if int(b["messages"][0]["content"].split()[1]) % 3 == 0 else None
    r = infer(rows, out, "m", url=server.url, max_tokens=5)
    assert (r["rows"], r["new"], r["failed"]) == (60, 40, 20) and server.asked[0][1]["max_tokens"] == 5
    want = {i: f"TEXT {i}" if i % 3 else None for i in range(60)}
    assert {x["id"]: x.get("answer") for x in lines(out)} == want
    r = infer(rows, out, "m", url=server.url, max_tokens=5)  # only what never works is left
    assert (r["new"], r["failed"]) == (0, 20)
    with open(out, "a") as f:
        f.write('{"id": 9, "ans')  # it was killed while it wrote
    server.asked.clear()
    server.fail = lambda b: None
    r = infer([*rows, rows[0]], out, "m", url=server.url, max_tokens=5)
    assert r["new"] == 21 == len(server.asked)  # what failed, and one more sample
    assert len(lines(out)) == 61 and not any("error" in x for x in lines(out))
    assert infer(rows, out, "m", url=server.url, max_tokens=6)["new"] == 60  # another question


def test_scores(server, tmp_path):
    from infer import infer

    row = {"query": "q", "documents": ["a", "bbb"]}
    infer([row], str(tmp_path / "s"), "m", "score", server.url, instruction="Which fits?")
    assert lines(tmp_path / "s")[0]["scores"] == [1, 3]
    asked = {"model": "m", "queries": "q", "documents": ["a", "bbb"], "instruction": "Which fits?"}
    assert server.asked[0] == ("/score", asked)


def test_the_server_goes_away_and_comes_back(server, tmp_path, monkeypatch):
    import infer

    monkeypatch.setattr(infer.random, "uniform", lambda a, b: 0.01)
    left = iter(["drop", 503, 429, "drop"] * 10)
    server.fail = lambda b: next(left, None)
    assert (
        infer.infer([{"prompt": str(i)} for i in range(30)], str(tmp_path / "a"), "m", url=server.url)["new"]
        == 30
    )
    server.fail = lambda b: (
        500 if b["messages"][0]["content"] == "3" else None
    )  # one that breaks it does not end the others
    r = infer.infer([{"prompt": str(i)} for i in range(30)], str(tmp_path / "b"), "m", url=server.url)
    assert (r["new"], r["failed"]) == (29, 1)
    server.fail = lambda b: 404
    with pytest.raises(RuntimeError, match="first 20 requests have all failed: 404"):
        infer.infer([{"prompt": str(i)} for i in range(30)], str(tmp_path / "c"), "m", url=server.url)
    with pytest.raises(ConnectionError, match="for 0 s"):
        infer.infer([{"prompt": "x"}], str(tmp_path / "d"), "m", url="http://127.0.0.1:9", patience=0.05)
    with pytest.raises(FileNotFoundError):
        infer.infer("typo.jsonl", str(tmp_path / "d"), "m")


def test_a_file_that_is_not_that_of_this_run_stays(server, tmp_path):
    from infer import File, infer

    f = File(tmp_path / "a")
    with pytest.raises(BlockingIOError, match="another run writes into"):
        infer([{"prompt": "x"}], str(tmp_path / "a"), "m", url=server.url)
    f.add({"key": "1"}), f.close()
    assert lines(tmp_path / "a") == [{"key": "1"}]
    out = tmp_path / "a.json"
    # infer() has not written these: one line without an end, as json.dump() writes it
    for text in '{"id": 1, "acc": 0.5}', '[{"id": 1, "acc": 0.5}]':
        out.write_text(text)
        with pytest.raises((KeyError, TypeError)):
            infer([], str(out), "m", url=server.url)
        assert out.read_text() == text
    # an editor has left the empty line, a kill the half one
    out.write_text('{"id": 1, "answer": "x", "key": "k"}\n\n{"id": 2, "ans')
    infer([], str(out), "m", url=server.url)
    assert [x["id"] for x in lines(out)] == [1]


def test_no_column_is_overwritten(server, tmp_path):
    from infer import infer

    for kind, row in (
        ("chat", {"prompt": "2+2", "answer": "4"}),
        ("score", {"query": "q", "documents": [], "scores": [1]}),
        ("embed", {"text": "x", "key": "mine"}),
    ):
        with pytest.raises(ValueError, match=f"rename {[*row][-1]} in your rows"):
            infer([row], str(tmp_path / "a"), "m", kind, server.url)
    assert not server.asked


def test_vectors_belong_to_their_lines(server, tmp_path):
    from infer import infer, read, vectors

    out = str(tmp_path / "a")
    server.fail = lambda b: 400 if b["input"] == "xx" else None
    infer([{"text": "x" * i} for i in range(1, 5)], out, "m", "embed", server.url)
    with pytest.raises(ValueError, match="1 of 4 lines have an error"):
        vectors(out)
    pytest.importorskip("numpy")
    good = [x for x in read(out) if "error" not in x]
    assert vectors(good)[:, 1].tolist() == [len(x["text"]) for x in good]


GCLOUD = """#!%s
import glob, os, shutil, sys
root, (_, what, *a) = os.environ["FAKE_GCS"], sys.argv[1:]
at = lambda u: root + "/" + u.removeprefix("gs://")
bucket = next(x for x in a if x.startswith("gs://")).split("/")[2]
if not os.path.exists(root + "/" + bucket):
    sys.exit("ERROR: gs://" + bucket + " not found: 404.")
open(root + "/log", "a").write(" ".join([what, *a]) + "\\n")
if what == "cp":
    a = [x if x == "-" else at(x) if x.startswith("gs://") else x for x in a]
    os.makedirs(os.path.dirname(a[1]), exist_ok=True)
    data = sys.stdin.read() if a[0] == "-" else open(a[0]).read()
    open(a[1], "w").write(data)
else:
    found = [f for u in a for f in sorted(glob.glob(at(u)))]
    if not found:
        sys.exit("ERROR: The following URLs matched no objects or files:\\n" + a[0])
    for f in found:
        if what == "ls": print("gs://" + f.removeprefix(root + "/"))
        elif what == "cat": sys.stdout.write(open(f).read())
        elif what == "rm": os.remove(f)
"""


@pytest.fixture
def gcs(tmp_path, monkeypatch):
    """The folder that is GCS, with the bucket b."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/gcloud").write_text(GCLOUD % sys.executable)
    (tmp_path / "bin/gcloud").chmod(0o755)
    monkeypatch.setenv("FAKE_GCS", str(tmp_path / "gcs"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    (tmp_path / "gcs/b").mkdir(parents=True)
    return tmp_path / "gcs"


def test_a_file_of_a_bucket_is_shown(lane, gcs):
    """As it is at that moment; one that is not there says so."""
    (gcs / "b/run").mkdir()
    (gcs / "b/run/a.jsonl").write_text('{"step": 1, "loss": 0.5}\n')
    (gcs / "b/run/train.py").write_text("lr = 3e-4\n")
    s = lane()
    assert "0.5" in s.py("show('gs://b/run/a.jsonl', 'loss')")
    with open(gcs / "b/run/a.jsonl", "a") as f:
        f.write('{"step": 2, "loss": 0.25}\n')
    assert "0.25" in s.py("show('gs://b/run/a.jsonl', 'loss')")
    assert "3e-4" in s.py("show('gs://b/run/train.py')")
    assert "gs://b/none.jsonl" in s.py("show('gs://b/none.jsonl')")
    (gcs / "b/run/evals.jsonl").write_text('{"id": 1, "score": 1.0}\n{"id": 2, "score": 0.0}\n')
    code = f"import sys; sys.path.insert(0, {str(ML / 'lib')!r}); import evals\n"
    assert "0.5" in s.py(code + "evals.summary(['gs://b/run/evals.jsonl'])")
    assert "gs://b/run/none.jsonl" in s.py("evals.samples('gs://b/run/none.jsonl')")


def test_on_the_pod_and_back(server, tmp_path, monkeypatch, gcs):
    """infer.py there writes into the bucket, fetch() here follows it; also in a folder with a space."""
    from infer import Bucket, fetch

    (gcs / "b/my run").mkdir()
    (gcs / "b/my run/rows.jsonl").write_text(
        "".join(json.dumps({"query": f"q{i}", "documents": ["a"]}) + "\n" for i in range(50))
    )
    server.fail = lambda b: 400 if b["queries"] == "q3" else None
    there, here = "gs://b/my run/out", tmp_path / "a.jsonl"
    run = [sys.executable, str(LIB / "infer.py"), "gs://b/my run/rows.jsonl", there, "m"]
    run += ["--kind", "score", "--url", server.url, "--params", '{"instruction": "x"}']
    got = []
    t = threading.Thread(target=lambda: got.append(fetch(there, str(here), every=0.1)), daemon=True)
    t.start()
    p = subprocess.run(run, capture_output=True, text=True)
    assert p.returncode == 0 and json.loads(p.stdout)["new"] == 49, p.stderr
    t.join(20)
    assert got[0]["new"] == 49 and len(lines(here)) == 50
    server.fail, n = lambda b: None, len(server.asked)
    p = subprocess.run(run, capture_output=True, text=True)
    assert json.loads(p.stdout)["new"] == 1 == len(server.asked) - n
    assert fetch(there, str(here))["new"] == 1
    assert len(lines(here)) == 50 and not any("error" in x for x in lines(here))
    monkeypatch.setattr(Bucket, "EVERY", 0)
    b = Bucket("gs://b/c")
    b.add({"key": "1"}), time.sleep(0.01), b.add({"key": "2"})
    assert len(b.parts()) == 2


def within(seconds, f, *a):
    """What f returns or raises; None if it is not done by then."""
    got = []

    def work():
        try:
            got.append(f(*a))
        except Exception as e:
            got.append(e)

    t = threading.Thread(target=work, daemon=True)
    t.start(), t.join(seconds)
    return got[0] if got else None


def test_fetch_ends_when_infer_has_failed(server, tmp_path, gcs):
    from infer import fetch, infer

    server.fail = lambda b: 404
    with pytest.raises(RuntimeError, match="all failed: 404"):
        infer([{"prompt": str(i)} for i in range(30)], "gs://b/a", "m", url=server.url)
    assert "infer() has ended with RuntimeError: the first 20" in str(
        within(20, fetch, "gs://b/a", str(tmp_path / "a"), 0.1)
    )
    assert "gs://typo not found" in str(within(20, fetch, "gs://typo/a", str(tmp_path / "a"), 0.1))


LM = {
    "doc_id": 3,
    "doc": {"question": "2+2"},
    "target": "4",
    "arguments": {"gen_args_0": {"arg_0": "Q: 2+2", "arg_1": {}}},
    "resps": [["It is 4"]],
    "filtered_resps": ["4"],
    "filter": "strict",
    "metrics": ["exact_match"],
    "doc_hash": "x",
    "exact_match": 1.0,
}
INSPECT = {
    "version": 2,
    "eval": {"task": "t"},
    "samples": [
        {
            "id": 1,
            "epoch": 1,
            "input": "2+2",
            "target": "4",
            "output": {"completion": "4"},
            "scores": {"match": {"value": "C"}, "judge": {"value": {"tone": 3}}},
        },
        {
            "id": 1,
            "epoch": 2,
            "input": "2+2",
            "target": "4",
            "output": {},
            "scores": {"match": {"value": "I"}},
        },
    ],
}


def test_samples_of_each_tool(tmp_path):
    from evals import _row, samples

    (tmp_path / "samples_t_2026.jsonl").write_text(json.dumps(LM) + "\n")
    row = {"id": "3 strict", "input": "Q: 2+2", "target": "4", "answer": "4", "exact_match,strict": 1.0}
    assert samples(tmp_path / "samples_t_2026.jsonl") == [row] and samples(tmp_path) == [
        {"file": "samples_t_2026.jsonl", **row, "id": "samples_t_2026 3 strict"}
    ]
    (tmp_path / "i").mkdir()
    (tmp_path / "i/log.json").write_text(json.dumps(INSPECT))
    assert (
        samples(tmp_path / "i/log.json")
        == [
            {"id": "1", "input": "2+2", "target": "4", "answer": "4", "match": 1.0, "judge.tone": 3},
            {"id": "1 #2", "input": "2+2", "target": "4", "answer": None, "match": 0.0},
        ]
        and len(samples(tmp_path / "i")) == 2
    )
    assert _row(
        {
            "doc": {"id": "7", "query": "2+2", "choices": [" 4"], "gold_index": 0},
            "model_response": {"text": ["4"]},
            "metric": {"em": 1},
        }
    ) == {"id": "7", "input": "2+2", "target": "4", "answer": "4", "em": 1}
    with pytest.raises(FileNotFoundError):
        samples(LIB)


def test_what_differs(tmp_path, capsys):
    from evals import compare, summary

    a = [{"id": i, "input": f"q{i}", "answer": "x", "acc": 1.0} for i in range(4)]
    b = [{**r, "answer": "y", "acc": s} for r, s in zip(a, (1.0, 0.0, 0.5), strict=False)]
    got = compare(a, b)
    assert [(r["id"], r["change"], r["answer b"]) for r in got] == [
        (1, -1.0, "y"),
        (2, -0.5, "y"),
    ] and "1 samples do not have acc in both" in capsys.readouterr().out
    assert summary({"a": a, "b": b})[1] == {
        "run": "b",
        "samples": 3,
        "acc": 0.5,
        "acc ±": pytest.approx(0.2887, abs=1e-3),
    }
    for x, y, text in (
        ([{"id": 1, "a": 1, "b": 2}], [{"id": 1, "a": 1, "b": 2}], "which score"),
        (a, [{"id": "z", "acc": 1}], "no id is in both"),
        ([*a, a[0]], a, "same 'id'"),
    ):
        with pytest.raises(ValueError, match=text):
            compare(x, y)
    # a score that is missing counts neither as right nor as wrong
    a, b = (
        [{"id": i, "acc": s} for i, s in enumerate(x)]
        for x in ((1.0, 1.0, None, 1.0), (1.0, None, None, float("nan")))
    )
    assert summary({"a": a, "b": b}) == [
        {"run": "a", "samples": 4, "acc": 1.0, "acc ±": 0.0, "acc of": 3},
        {"run": "b", "samples": 4, "acc": 1.0, "acc ±": None, "acc of": 1},
    ]
    assert compare(a, b) == [] and "3 samples do not have acc in both" in capsys.readouterr().out


def test_a_csv_file_is_read_as_a_whole(tmp_path):
    from evals import samples, summary

    for end, sep in (("csv", ","), ("tsv", "\t")):
        (tmp_path / f"a.{end}").write_text(
            f"id{sep}acc{sep}note\n" + "".join(f"{i:05}{sep}{int(i >= 10_000)}\n" for i in range(20_000))
        )
        assert (
            summary([tmp_path / f"a.{end}"])[0]["samples"] == 20_000
            and summary([tmp_path / f"a.{end}"])[0]["acc"] == 0.5
        )
        assert samples(tmp_path / f"a.{end}")[7] == {"id": "00007", "acc": 0, "note": ""}


def test_filters_stay_apart():
    from evals import compare, summary

    rows = lambda strict: [
        {**LM, "doc_id": i, "filter": f, "exact_match": s}
        for i in range(5)
        for f, s in (("strict", strict), ("flexible", 1.0))
    ]
    got = summary({"a": rows(0.0)})[0]
    assert (got["exact_match,strict"], got["exact_match,flexible"], got["exact_match,strict of"]) == (
        0,
        1,
        5,
    ) and "exact_match" not in got
    assert len(compare(rows(0.0), rows(1.0), "exact_match,strict")) == 5


def test_of_a_task_the_newest_file_counts(tmp_path):
    from evals import compare, samples, summary

    for run, right in (("a", 1.0), ("b", 0.0)):
        (tmp_path / run / "m").mkdir(parents=True)
        for name, score in (
            ("x_2026-01-01T09-00-00.123456", 0.5),
            ("x_2026-01-02T08-00-00.5", right),
            ("y_2026-01-01T09-00-00.1", 1.0),
        ):
            (tmp_path / run / "m" / f"samples_{name}.jsonl").write_text(
                json.dumps({**LM, "exact_match": score}) + "\n"
            )
    assert summary([tmp_path / "a"])[0]["samples"] == 2
    assert [(r["id"], r["change"]) for r in compare(tmp_path / "a", tmp_path / "b")] == [
        ("samples_x 3 strict", -1.0)
    ]
    (tmp_path / "i").mkdir()  # of Inspect, where the model stands only in the file
    for hour, model in ((9, "x/a"), (10, "x/b"), (11, "x/b")):
        name = f"2026-01-01T{hour:02}-00-00+00-00_gsm8k_{str(hour)[-1] * 22}.json"
        (tmp_path / "i" / name).write_text(json.dumps({**INSPECT, "eval": {"model": model}}))
    assert [(r["file"][11:13], r["id"]) for r in samples(tmp_path / "i")] == [
        ("09", "gsm8k x/a 1"),
        ("09", "gsm8k x/a 1 #2"),
        ("11", "gsm8k x/b 1"),
        ("11", "gsm8k x/b 1 #2"),
    ]
