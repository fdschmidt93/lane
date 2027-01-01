"""examples/ml/skills/kubernetes against a kubectl that is made up, whose pods are folders in which commands really run."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_supervisor import start, texts, until  # noqa: F401

HERE = Path(__file__).parent
GPU = "nvidia.com/gpu"


def pod(name, phase="Running", owner=None, gpus=1, node="n1", labels=None, status=None, **spec):
    meta = {"name": name, "creationTimestamp": "2026-01-01T00:00:00Z", "labels": labels or {"user": "ada"}}
    if owner:
        meta["ownerReferences"] = [{"kind": "Job", "name": owner, "apiVersion": "batch/v1"}]
    need = {"resources": {"requests": {GPU: str(gpus)}, "limits": {GPU: str(gpus)}}} if gpus else {}
    return {
        "metadata": meta,
        "spec": {"containers": [{"name": "main", **need}], "nodeName": node, **spec},
        "status": {"phase": phase, **(status or {})},
    }


def waiting(
    owner,
    message="insufficient unused quota for nvidia.com/gpu in flavor h100, 6 more needed",
    user="ada",
    gpus=8,
):
    inside = {"metadata": {"labels": {"user": user}}, "spec": pod("", gpus=gpus)["spec"]}
    return {
        "metadata": {
            "name": f"job-{owner}-1a2b3",
            "creationTimestamp": "2026-01-01T00:00:00Z",
            "ownerReferences": [{"kind": "Job", "name": owner, "apiVersion": "batch/v1"}],
        },
        "spec": {
            "queueName": "team",
            "podSets": [{"count": 2, "template": inside}],
            "priorityClassRef": {"name": "high"},
        },
        "status": {
            "conditions": [
                {"type": "QuotaReserved", "status": "False", "reason": "Pending", "message": message}
            ]
        },
    }


class Cluster:
    def __init__(self, folder):
        self.folder = folder
        self.set(pods=[pod("dev")])

    def set(self, **state):
        (self.folder / "new").write_text(json.dumps(state))
        (self.folder / "new").rename(self.folder / "state.json")

    def calls(self, verb):
        return [c for c in map(json.loads, (self.folder / "calls").read_text().splitlines()) if verb in c]


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    home, bin, work = tmp_path / "cluster", tmp_path / "bin", tmp_path / "here"
    for d in (home, bin, work):
        d.mkdir()
    (bin / "kubectl").write_text(f'#!/bin/sh\nexec {sys.executable} -S {HERE / "kubectl.py"} "$@"\n')
    (bin / "kubectl").chmod(0o755)
    monkeypatch.setenv("CLUSTER", str(home))
    monkeypatch.setenv("PATH", f"{bin}:{os.environ['PATH']}")
    monkeypatch.syspath_prepend(str(HERE.parent / "examples/ml/skills/kubernetes/lib"))
    monkeypatch.chdir(work)
    sys.modules.pop("k8s", None)
    return Cluster(home)


@pytest.fixture
def k8s(cluster, monkeypatch):
    from lane.live import state
    from lane.ui import api

    state.live = state.live or api.live
    monkeypatch.setattr(state, "loop", state.loop or SimpleNamespace())
    from lane.live import jobs

    monkeypatch.setitem(sys.modules, "lane_kit", jobs)
    import k8s

    monkeypatch.setattr(
        k8s, "time", SimpleNamespace(**{**vars(time), "sleep": lambda s: time.sleep(s / 10)})
    )  # between its questions to the cluster
    return k8s


def test_what_runs_and_why_something_does_not(cluster, k8s):
    oom = {"containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}]}
    image = {
        "containerStatuses": [
            {"state": {"waiting": {"reason": "ImagePullBackOff", "message": "no such image"}}}
        ]
    }
    full = {
        "conditions": [
            {
                "type": "PodScheduled",
                "status": "False",
                "message": "0/9 nodes are available: 9 Insufficient nvidia.com/gpu.",
            }
        ]
    }
    cluster.set(
        pods=[
            pod("a-x1", owner="a", labels={"user": "ada", k8s.QUEUE: "team", k8s.PRIORITY: "low"}),
            pod("b", "Failed", status=oom),
            pod("c", "Pending", status=image),
            pod("d", "Pending", node=None, status=full),
            pod("e", labels={"user": "bob"}),
        ],
        workloads=[waiting("big"), waiting("a"), waiting("his", user="bob")],
    )
    rows = {r["name"]: r for r in k8s.pods("user=ada")}
    assert {n: r["state"] for n, r in rows.items()} == {
        "b": "failed",
        "c": "failed",
        "d": "pending",
        "big": "queued",
        "a-x1": "running",
    }
    assert (
        "OOMKilled" in rows["b"]["why"]
        and "no such image" in rows["c"]["why"]
        and "Insufficient" in rows["d"]["why"]
        and "6 more" in rows["big"]["why"]
    )
    assert (
        rows["a-x1"]["queue"],
        rows["a-x1"]["priority"],
        rows["big"]["gpus"],
        rows["big"]["priority"],
    ) == ("team", "low", 16, "high")
    assert {"e", "his"} <= {r["name"] for r in k8s.pods("")}
    k8s.MINE = "user=bob"
    assert {r["name"] for r in k8s.pods()} == {"e", "his"}


def test_without_kueue(cluster, k8s):
    assert [r["name"] for r in k8s.pods()] == ["dev"]


def node(name, kind, n, ready="True", **spec):
    return {
        "metadata": {"name": name, "labels": {"nvidia.com/gpu.product": kind}},
        "spec": spec,
        "status": {"allocatable": {GPU: str(n)}, "conditions": [{"type": "Ready", "status": ready}]},
    }


QUEUES = {
    "localqueues": [{"metadata": {"name": "team"}, "spec": {"clusterQueue": "lab"}}],
    "clusterqueues": [
        {
            "metadata": {"name": "lab"},
            "spec": {
                "resourceGroups": [
                    {
                        "flavors": [
                            {
                                "name": "h100",
                                "resources": [
                                    {"name": "cpu", "nominalQuota": "9"},
                                    {"name": GPU, "nominalQuota": "16"},
                                ],
                            }
                        ]
                    }
                ]
            },
            "status": {
                "pendingWorkloads": 3,
                "flavorsReservation": [
                    {"name": "h100", "resources": [{"name": GPU, "total": "10", "borrowed": "0"}]}
                ],
            },
        }
    ],
    "resourcequotas": [
        {
            "metadata": {"name": "cap"},
            "status": {"hard": {f"requests.{GPU}": "32", "cpu": "5"}, "used": {f"requests.{GPU}": "4"}},
        }
    ],
}


def test_free_gpus_in_the_queue_and_the_cluster(cluster, k8s, capsys):
    nodes = [
        node("n1", "H100", 8),
        node("n2", "H100", 8),
        node("n3", "H100", 8, unschedulable=True),
        node("n4", "A100", 4, ready="False"),
        node("cpu", "", 0),
    ]
    cluster.set(pods=[pod("a", gpus=6), pod("b", gpus=1, node="n2"), pod("c", gpus=0)], nodes=nodes, **QUEUES)
    rows = {r["where"] + "/" + (r["type"] or ""): r for r in k8s.gpus()}
    q = rows["queue team/h100"]
    assert (q["total"], q["used"], q["free"], q["waiting"]) == (16, 10, 6, 3)
    assert rows["quota cap/"]["free"] == 28
    h = rows["cluster/H100"]
    assert (h["total"], h["used"], h["free"], h["most on one node"]) == (
        24,
        7,
        9,
        7,
    )  # a closed node has none that are free
    assert rows["cluster/A100"]["free"] == 0


def test_who_may_not_see_the_nodes_still_sees_the_queue(cluster, k8s, capsys):
    cluster.set(pods=[], nodes=[], forbidden=["nodes"], **QUEUES)
    assert [r["where"] for r in k8s.gpus()] == ["queue team", "quota cap"]
    assert "forbidden" in capsys.readouterr().out


def test_a_command_there(cluster, k8s):
    dev = k8s.Pod("dev", cwd="/work/app")
    (cluster.folder / "dev/work/app").mkdir(parents=True)
    x = dev.sh("pwd; echo 'a b' \"$HOME\" | wc -w; echo bad >&2; exit 3")
    assert (
        x.lines[0].endswith("dev/work/app")
        and x.lines[1:] == ["3", "bad"]
        and (x.returncode, x.ok) == (3, False)
    )
    assert dev.sh("printf 'x\\n\\n'") == "x\n"
    assert dev.sh("cat") == ""  # nothing to read, and it does not hang
    assert [c["exit"] for c in dev.commands()] == [3, 0, 0]
    with pytest.raises(RuntimeError, match="no command"):
        dev.attach("nothing")
    with pytest.raises(LookupError, match="has no pod"):
        k8s.Pod("other").sh("true")


def test_a_folder_that_is_not_there(cluster, k8s):
    x = k8s.Pod("dev", cwd="/work/none").sh("echo hi")
    assert not x.ok and "hi" not in x.lines


def test_a_command_goes_on_when_the_connection_breaks(cluster, k8s, capsys):
    (cluster.folder / "cut").write_text("7")
    x = k8s.Pod("dev").sh("echo once >>ran; for i in 1 2 3 4 5 6; do echo line $i; sleep 0.2; done")
    assert x.lines == [f"line {i}" for i in range(1, 7)] and x.ok
    assert (cluster.folder / "dev/ran").read_text() == "once\n"
    assert "connection reset" in capsys.readouterr().out


def test_the_cluster_cannot_be_reached_for_a_while(cluster, k8s, capsys):
    away = cluster.folder / "away"
    threading.Timer(0.6, away.touch).start()
    (cluster.folder / "cut").write_text("1")
    threading.Timer(4, away.unlink).start()
    assert k8s.Pod("dev").sh("sleep 1; echo a; sleep 1; echo b") == "a\nb"


def test_a_command_that_was_killed(cluster, k8s):
    with pytest.raises(RuntimeError, match="killed"):
        k8s.Pod("dev").sh('sh -c "sleep 0.3; kill -9 -$(ps -o pgid= $$ | tr -d " ")"; sleep 5')


def test_files_there_and_back(cluster, k8s):
    there = cluster.folder / "dev/work/app"
    subprocess.run(["git", "init", "-q"], check=True)
    os.makedirs("src/deep")
    for f, text in {
        "src/a b.py": "1",
        "src/deep/c.py": "2",
        "src/old.py": "3",
        "src/big.bin": "4",
        ".gitignore": "*.bin\n",
    }.items():
        Path(f).write_text(text)
    dev = k8s.Pod("dev", cwd="/work/app")
    assert dev.push("src").startswith("3 of 3 files")  # and the folder is made
    assert sorted(str(p.relative_to(there)) for p in there.rglob("*") if p.is_file()) == [
        "src/a b.py",
        "src/deep/c.py",
        "src/old.py",
    ]
    (there / "src/made_there.txt").write_text("x")
    Path("src/old.py").unlink()
    Path("src/deep/c.py").write_text("new")
    assert dev.push("./src/").startswith("1 of 2 files") and "1 removed" not in dev.push("src")
    assert (
        not (there / "src/old.py").exists()
        and (there / "src/made_there.txt").exists()
        and (there / "src/deep/c.py").read_text() == "new"
    )
    assert dev.push("src/big.bin").startswith("1 of 1")  # one that is named counts
    assert (
        dev.push("src").startswith("0 of 2") and (there / "src/big.bin").exists()
    )  # it is still here, so it stays there
    assert dev.pull("src").startswith("1 of 4") and Path("src/made_there.txt").read_text() == "x"
    with pytest.raises(OSError, match="there is no"):
        dev.pull("nothing")
    for wrong in ("/etc", "../x"):
        with pytest.raises(ValueError):
            dev.push(wrong)


def test_logs_until_the_end(cluster, k8s, capsys):
    stamp = "2026-01-01T00:00:0{}.{}Z {}\n".format
    (cluster.folder / "logs").write_text(
        newline="",
        data=stamp(1, 1, "start")
        + stamp(1, 2, "10%\r20%")
        + stamp(1, 2, "same time")
        + stamp(2, 1, "{'loss': 1}"),
    )
    (cluster.folder / "cut").write_text("3")
    done = pod("run-1", "Succeeded", owner="run")
    cluster.set(pods=[done])
    k8s.Pod("run").logs()
    assert capsys.readouterr().out.splitlines() == [
        "start",
        "20%",
        "same time",
    ]  # the pod had ended when the connection broke

    cluster.set(pods=[pod("run-1", owner="run")])
    (cluster.folder / "cut").write_text("3")
    threading.Timer(1, lambda: cluster.set(pods=[done])).start()
    k8s.Pod("run").logs()
    assert capsys.readouterr().out.splitlines() == ["start", "20%", "same time", "{'loss': 1}"]

    cluster.set(
        pods=[
            pod(
                "run-1",
                "Failed",
                owner="run",
                status={
                    "containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}]
                },
            )
        ]
    )
    with pytest.raises(RuntimeError, match="OOMKilled"):
        k8s.Pod("run").logs()


def of_a_deployment(name, **status):
    x = pod(f"{name}-7d9f8c-x2k4q", labels={"pod-template-hash": "7d9f8c"}, status=status)
    x["metadata"]["ownerReferences"] = [
        {"kind": "ReplicaSet", "name": f"{name}-7d9f8c", "apiVersion": "apps/v1"}
    ]
    return x


def test_a_deployment_or_a_stateful_set_by_its_name(cluster, k8s):
    db = pod("db-0")
    db["metadata"]["ownerReferences"] = [{"kind": "StatefulSet", "name": "db", "apiVersion": "apps/v1"}]
    cluster.set(pods=[of_a_deployment("vllm-server"), db])
    assert k8s.Pod("vllm-server").sh("echo hi") == "hi"
    assert k8s.Pod("db").raw["metadata"]["name"] == "db-0"
    assert {r["job"] for r in k8s.pods("")} == {"vllm-server", "db"}
    k8s.Pod("vllm-server").delete()
    assert (cluster.folder / "deleted").read_text() == "deployment.apps vllm-server --wait=false"


def test_the_log_of_a_pod_that_crashes_again_and_again(cluster, k8s, capsys):
    why = {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s"}}
    cluster.set(pods=[of_a_deployment("vllm", containerStatuses=[{"state": why}])])
    (cluster.folder / "logs").write_text("")
    (cluster.folder / "previous").write_text("2026-01-01T00:00:01Z ValueError: no such model\n")
    with pytest.raises(RuntimeError, match="CrashLoopBackOff"):
        k8s.Pod("vllm").logs()
    assert "no such model" in capsys.readouterr().out


async def test_a_sweep_goes_on_where_it_was(start, cluster):  # noqa: F811
    """A row for each setting; what has ended is not launched again; a failure wakes the agent."""
    (cluster.folder / "logs").write_text("2026-01-01T00:00:01Z accuracy 0.9\n")
    main, out = await run(
        start,
        """
def make(name, s):
    failed = {"conditions": [{"type": "Failed", "status": "True"}]}
    return {"kind": "Job", "metadata": {"name": name}, "spec": {}, **({"status": failed} if s["lr"] > 1 else {})}
rows = k8s.sweep([{"lr": 0.1}, {"lr": 0.2}], make, "out/lr.jsonl", every=0.1)
print([(r["lr"], r["state"], r["last"][-12:]) for r in rows])
import os
os.remove("out/lr.jsonl")  # as after a restart that came before a row was written
rows = k8s.sweep([{"lr": 0.1}, {"lr": 0.2}, {"lr": 5}], make, "out/lr.jsonl", every=0.1)
print([r["state"] for r in rows])
""",
    )
    assert "[(0.1, 'done', 'accuracy 0.9'), (0.2, 'done', 'accuracy 0.9')]" in out[0]
    assert "['done', 'done', 'failed']" in out[0]
    assert len(json.loads((cluster.folder / "state.json").read_text())["jobs"]) == 3
    s = [str(b) for b in main.blocks.values()]
    assert any("'lr': 5} failed" in b for b in s)


async def test_the_watch_of_the_skill_is_there_after_a_restart(start, cluster):  # noqa: F811
    code = (
        (HERE.parent / "examples/ml/skills/kubernetes/SKILL.md")
        .read_text()
        .split("```python\n")[2]
        .split("```")[0]
    )
    lib = str(HERE.parent / "examples/ml/skills/kubernetes/lib")
    code = f"import sys; sys.path.insert(0, {lib!r})\n" + code.replace("timer(600", "timer(0.3")
    cluster.set(pods=[pod("run-1", owner="run")])
    write = (
        f"(me.folder / 'plugins').mkdir(exist_ok=True); write(str(me.folder / 'plugins/watch.py'), {code!r})"
    )
    sup = await start({"main": [{"python": write}, "I watch"]})
    main = sup.new()
    sup.steer(main, "go")
    await until(lambda: "I watch" in texts(main) and main.status == "idle", 40)
    await sup.close()
    cluster.set(pods=[pod("run-1", "Failed", owner="run")])
    sup = await start({"main": ["I look after it", "hm", "hm"]})
    sup.reopen()
    main = sup.sessions["main"]
    await until(lambda: "I look after it" in texts(main), 40)
    assert not (main.dir / "plugins/watch.py").exists()


def test_waiting_in_the_queue(cluster, k8s, capsys):
    cluster.set(pods=[], workloads=[waiting("run")])
    threading.Timer(
        1, lambda: cluster.set(pods=[pod("run-1", owner="run")], workloads=[waiting("run")])
    ).start()
    assert k8s.Pod("run").wait().raw["metadata"]["name"] == "run-1"
    assert "6 more needed" in capsys.readouterr().out


def test_a_job_that_ends_by_itself(cluster, k8s):
    job = {"kind": "Job", "metadata": {"name": "run"}, "spec": {"template": {}}}
    assert k8s.launch(job, hours=0.5).name == "run"
    assert json.loads((cluster.folder / "created").read_text())["spec"]["activeDeadlineSeconds"] == 1800
    k8s.launch({**job, "metadata": {"name": "other"}})
    assert "activeDeadlineSeconds" not in (cluster.folder / "created").read_text()
    with pytest.raises(ValueError):
        k8s.launch({**job, "kind": "Deployment"}, hours=1)


@pytest.mark.parametrize(
    "pods, waits, name, gone",
    [
        ([pod("run-1", owner="run")], [], "run", "job.batch run --wait=false"),
        ([pod("dev")], [], "dev", "pod dev --wait=false"),
        ([], [waiting("run")], "run", "job.batch run --wait=false"),
    ],
)
def test_delete(cluster, k8s, pods, waits, name, gone):
    cluster.set(pods=pods, workloads=waits)
    k8s.Pod(name).delete()
    assert (cluster.folder / "deleted").read_text() == gone


def test_how_busy_it_is(cluster, k8s, tmp_path):
    smi = tmp_path / "bin/nvidia-smi"
    smi.write_text(
        "#!/bin/sh\necho '0, NVIDIA H100, 97, 71000, 81559, 640.5'\necho '1, NVIDIA H100, 0, 4, 81559, [N/A]'\n"
    )
    smi.chmod(0o755)
    rows = k8s.Pod("dev").usage()
    assert [(r["what"], r["busy %"], r["GB"], r["W"]) for r in rows[:2]] == [
        ("gpu 0", 97.0, 69.3, 640.5),
        ("gpu 1", 0.0, 0.0, 0.0),
    ]


def test_it_keeps_to_the_first_context(cluster, k8s):
    k8s.pods(), k8s.pods()
    assert len(cluster.calls("config")) == 1


BEGIN = f"import sys; sys.path.insert(0, {str(HERE.parent / 'examples/ml/skills/kubernetes/lib')!r})\nimport time, k8s\nfrom k8s import Pod\npod = Pod('dev')\n"


def cells(sup):
    return [b.get("output", "") for b in sup.sessions["main"].blocks.values() if b["kind"] == "tool"]


async def run(start, *code):  # noqa: F811
    sup = await start(
        {"main": [*({"python": c} for c in (BEGIN + code[0], *code[1:])), "all done", "all done", "all done"]}
    )
    main = sup.new()
    sup.steer(main, "go")
    await until(lambda: "all done" in texts(main) and main.status == "idle", 40)
    return main, cells(sup)


async def test_beside_the_agent(start, cluster):  # noqa: F811
    """In bg() the output comes as it is written, and only once; stopping the job ends the command there."""
    main, out = await run(
        start,
        """
got = []
job = bg(pod.sh, "for i in 1 2 3; do echo step $i; sleep 0.3; done; exit 4", name="train").on_line("step 2", got.append)
x = job.wait()
print(job.out.lines, got, x.returncode, x.lines[-1])
""",
        """
job = bg(pod.sh, "echo $$; exec sleep 77", name="long")
while not job.out.strip(): time.sleep(0.1)
pid = int(job.out.lines[0])
job.stop()
import os
for _ in range(200):
    try: os.kill(pid, 0); time.sleep(0.1)
    except ProcessLookupError: print("it is gone"); break
print(pod.commands()[-1]["command"])
""",
    )
    assert "['step 1', 'step 2', 'step 3'] ['step 2'] 4 step 3" in out[0]
    assert "it is gone" in out[1] and "exec sleep 77" in out[1]


async def test_a_command_is_found_again(start, cluster):  # noqa: F811
    _, out = await run(
        start,
        """
import threading
job = bg(pod.sh, "for i in 1 2 3 4 5; do echo step $i; sleep 0.4; done", name="train")
while not job.out.strip(): time.sleep(0.1)
print(pod.attach(pod.commands()[0]["id"]))
""",
    )
    assert "step 1\nstep 2\nstep 3\nstep 4\nstep 5" in out[0]


async def test_a_tunnel_comes_back_until_the_pod_is_gone(start, cluster):  # noqa: F811
    _, out = await run(
        start,
        """
import socket
url = pod.forward(8000)
port = int(url.rpartition(":")[2])
n = 0
for _ in range(80):
    with socket.socket() as s: n += not s.connect_ex(("127.0.0.1", port))
    if n == 3: break
    time.sleep(0.1)
print("connected", n, [*me.jobs])
""",
        f"""
import json, os
json.dump({{"pods": []}}, open({str(cluster.folder / "state.json")!r}, "w"))
job = me.jobs["tunnel-dev-8000"]
while job.status == "running":  # as kubectl it sees that a pod is gone when somebody connects
    with socket.socket() as s: s.connect_ex(("127.0.0.1", port))
    time.sleep(0.1)
print(job.status, job.out)
""",
    )
    assert "connected 3" in out[0] and "exit 1" in out[1] and "gone" in out[1]


def test_the_skill_as_it_is_written(lane, cluster, tmp_path):
    """Installed as `lane add` does it, the example of the text runs: the user has the tables and the curve, and what fails wakes the agent."""
    (tmp_path / "user/packages").mkdir(parents=True)
    (tmp_path / "user/packages/ml").symlink_to(HERE.parent / "examples/ml")
    (cluster.folder / "logs").write_text(
        "".join(f"2026-01-01T00:00:0{i}Z {{'loss': {1 / i}, 'step': {i}}}\n" for i in (1, 2, 4))
        + "2026-01-01T00:00:05Z RuntimeError: CUDA out of memory\n"
    )
    root = tmp_path / "p"
    (root / "src").mkdir(parents=True)
    (root / "out").mkdir()
    (root / "src/train.py").write_text("import time\nprint('begins', flush=True)\ntime.sleep(60)\n")
    s = lane(tmp=root, config={"userDir": str(tmp_path / "user")})
    s.turn("hi")  # skills are looked up before each
    code = (
        (HERE.parent / "examples/ml/skills/kubernetes/SKILL.md")
        .read_text()
        .split("```python\n")[1]
        .split("```")[0]
    )
    code = code.replace("python -m pytest -q tests/test_loader.py", "ls src").replace("timer(10", "timer(0.5")
    manifest = {"kind": "Job", "metadata": {"name": "run"}, "spec": {}}
    out = s.py(f"import ast, json\nmanifest = {manifest}\n{code}", 40)
    assert "Traceback" not in out and "1 of 1 files to dev:/workspace/app" in out and "dev" in out
    s.wait_for(lambda: {b.get("pane") for b in s.blocks.values()} >= {"gpus", "pods", "usage", "loss"}, 20)
    s.wait_for(
        lambda: (log := root / "out/loss.jsonl").exists() and len(log.read_text().splitlines()) == 3, 20
    )
    s.wait_for(lambda: any("CUDA out of memory" in str(b) for b in s.blocks.values()), 10)
    assert "begins" in s.py("train.stop(); train.out")
