"""A made-up kubectl for the tests: the cluster is $CLUSTER/state.json, and each pod a folder beside it, in which commands really run."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.environ["CLUSTER"])
state = json.loads((HOME / "state.json").read_text())
args = sys.argv[1:]
with open(HOME / "calls", "a") as f:
    f.write(json.dumps(args) + "\n")


def flag(name, default=None, has=True):
    if name not in args:
        return default
    i = args.index(name)
    return args.pop(i) and (args.pop(i) if has else True)


def fail(text):
    sys.exit(f"Error from server ({text}")


rest = args[args.index("--") :] if "--" in args else []
args = args[: len(args) - len(rest)]
context, namespace, out = flag("--context"), flag("-n"), flag("-o", "")
if (HOME / "away").exists() and args[0] != "config":
    sys.exit("The connection to the server 10.0.0.1 was refused")
if args[:2] == ["config", "view"]:
    print(
        json.dumps(
            {"current-context": "lab", "contexts": [{"name": "lab", "context": {"namespace": "research"}}]}
        )
    )
    sys.exit()
everywhere = flag("-A", has=False)
assert context == "lab" and (
    namespace == "research" or everywhere or args[1:2] in (["nodes"], ["clusterqueues.kueue.x-k8s.io"])
), sys.argv
if args[0] == "get":
    kind, labels = args[1].split(".")[0].replace("pod", "pods").replace("podss", "pods"), flag("-l")
    if kind in state.get("forbidden", []) or everywhere and "all pods" in state.get("forbidden", []):
        fail(f'Forbidden): {kind} is forbidden: User "me" cannot list it')
    if kind not in state:
        sys.exit(f'error: the server doesn\'t have a resource type "{kind}"')
    items = state[kind]
    if out.startswith("jsonpath"):
        for p in items:
            print(
                p["spec"].get("nodeName", ""),
                " ".join(
                    str(c["resources"]["requests"]["nvidia.com/gpu"])
                    for c in p["spec"]["containers"]
                    if c.get("resources")
                ),
                sep="\t",
            )
    elif len(args) > 2 and not args[2].startswith("-"):
        one = [x for x in items if x["metadata"]["name"] == args[2]]
        print(json.dumps(one[0])) if one else fail(f'NotFound): {kind} "{args[2]}" not found')
    else:
        want = [x.split("=") for x in (labels or "").split(",") if x]
        print(
            json.dumps(
                {
                    "items": [
                        x for x in items if all(x["metadata"].get("labels", {}).get(k) == v for k, v in want)
                    ]
                }
            )
        )
elif args[0] == "exec":
    assert "-i" in args or rest[-2:-1], sys.argv
    pod = next(a for a in args[1:] if not a.startswith("-"))
    root = HOME / pod
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    # /tmp/lane and paths under /work and /workspace are folders of this pod
    cmd = [re.sub(r"(/tmp/lane|/work(space)?)\b", lambda m: f"{root}{m[0]}", a) for a in rest[1:]]
    cut = HOME / "cut"  # the connection breaks after so many bytes
    p = subprocess.Popen(
        cmd, cwd=root, stdin=sys.stdin if "-i" in args else subprocess.DEVNULL, stdout=subprocess.PIPE
    )
    n = 0
    while data := p.stdout.read1(65536):
        limit = int(cut.read_text()) if cut.exists() and "setsid" in " ".join(cmd) else None
        if limit is not None and n + len(data) > limit:
            sys.stdout.buffer.write(data[: limit - n]), sys.stdout.flush()
            cut.unlink(), p.kill()
            sys.exit("error: read tcp 10.0.0.2: connection reset by peer")
        n += len(data)
        sys.stdout.buffer.write(data), sys.stdout.flush()
    sys.exit(p.wait())
elif args[0] == "logs":
    f, since, pod = (
        HOME / "logs",
        (flag("--since-time") or next((a.split("=")[1] for a in args if a.startswith("--since-time")), "")),
        args[-1],
    )
    broken, lines = HOME / "cut", f.read_bytes().decode().split("\n")[:-1]
    if flag("--previous", has=False):
        lines = (HOME / "previous").read_text().splitlines()
    if any(a == "--tail=1" for a in args):
        lines = lines[-1:]
    for i, line in enumerate(lines):
        if line.split()[0] >= since.rstrip("Z"):
            if broken.exists() and i == int(broken.read_text()):
                broken.unlink()
                sys.exit(1)
            print(line, flush=True)
elif args[0] == "create":
    text = sys.stdin.read()
    if flag("--dry-run=client", has=False):
        print(text)
    else:
        (HOME / "created").write_text(text)
        x = json.loads(text)
        name, jobs = x["metadata"]["name"], state.get("jobs", [])
        if name in [j["metadata"]["name"] for j in jobs]:
            fail(f'AlreadyExists): jobs.batch "{name}" already exists')
        print(f"job.batch/{name}")
        x.setdefault("status", {"conditions": [{"type": "Complete", "status": "True"}]})
        job = {
            "metadata": {
                "name": f"{name}-1",
                "creationTimestamp": "2026-01-01T00:00:00Z",
                "ownerReferences": [{"kind": "Job", "name": name, "apiVersion": "batch/v1"}],
            },
            "spec": {"containers": [{"name": "main"}]},
            "status": {"phase": "Succeeded"},
        }
        (HOME / "state.json").write_text(
            json.dumps({**state, "pods": [*state["pods"], job], "jobs": [*jobs, x]})
        )
elif args[0] == "port-forward":
    import socket

    if args[1].removeprefix("pod/") not in [p["metadata"]["name"] for p in state["pods"]]:
        fail("NotFound): pods not found")
    here, there = map(int, args[2].split(":"))
    s = socket.create_server(("127.0.0.1", here))
    c, _ = s.accept()  # one connection, then it breaks
    time.sleep(0.05)
elif args[0] == "delete":
    (HOME / "deleted").write_text(" ".join(args[1:]))
