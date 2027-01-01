"""Pods as second machines: run commands there, move files, follow logs, see what is free. Uses kubectl with the context it has at the first call."""

import codecs
import functools
import hashlib
import io
import json
import os
import re
import shlex
import socket
import subprocess
import tarfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lane.api import Output, bash, bg
from lane.live import cells

MINE = ""  # which pods are yours, as for `kubectl -l`: "user=somebody"
GPU = "nvidia.com/gpu"
TYPES = ("nvidia.com/gpu.product", "cloud.google.com/gke-accelerator")  # labels of a node that name its GPUs
QUEUE, PRIORITY = "kueue.x-k8s.io/queue-name", "kueue.x-k8s.io/priority-class"
NEVER = {
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
    "CrashLoopBackOff",
}  # it does not start by waiting


# -- the cluster --------------------------------------------------------------------------------------------------------------------


def pods(select: str | None = None) -> list[dict[str, Any]]:
    """Pods and what waits in the queue, failed first, each with why it does not run. select: labels such as "team=a,app=b" instead of MINE; "" for all.

    show(pods(), "pods")
    """
    select = MINE if select is None else select
    found = [_row(p) for p in _get("pods", *["-l", select] if select else [])]
    here, want = {r["job"] for r in found}, [x.split("=", 1) for x in select.split(",") if x]
    for w in _get("workloads.kueue.x-k8s.io", ok=True):
        inside = w["spec"]["podSets"][0]["template"]
        labels = {**inside.get("metadata", {}).get("labels", {}), **w["metadata"].get("labels", {})}
        name = _owner(w) or w["metadata"]["name"]
        if (
            name not in here
            and all(labels.get(k) == v for k, v in want)
            and not {"Finished", "Admitted"} & _true(w)
        ):
            found.append(
                {
                    "name": name,
                    "job": name,
                    "state": "queued",
                    "why": _waits(w),
                    "gpus": sum(
                        _gpus(s["template"]["spec"]) * s.get("count", 1) for s in w["spec"]["podSets"]
                    ),
                    "queue": w["spec"].get("queueName"),
                    "priority": (w["spec"].get("priorityClassRef") or {}).get("name")
                    or w["spec"].get("priorityClassName"),
                    "age": _age(w),
                    "node": None,
                }
            )
    order = ("failed", "pending", "queued", "running", "done")
    return sorted(found, key=lambda r: order.index(r["state"]))


def gpus() -> list[dict[str, Any]]:
    """Free GPUs by type: in each queue or quota of the namespace, then in the whole cluster, with the most that are free on one node.

    show(gpus(), "gpus")
    """
    rows: list[dict[str, Any]] = []
    quotas: dict[str, str] = {}
    try:
        for q in _get("localqueues.kueue.x-k8s.io", ok=True):
            name = q["spec"]["clusterQueue"]
            if name not in quotas:
                quotas[name] = _kubectl("get", "clusterqueues.kueue.x-k8s.io", name, "-o", "json", all=True)
            c = json.loads(quotas[name])
            used = {
                f["name"]: _number(r["total"])
                for f in c["status"].get("flavorsReservation") or []
                for r in f["resources"]
                if r["name"] == GPU
            }
            for f in (f for g in c["spec"].get("resourceGroups") or [] for f in g["flavors"]):
                for total in (_number(r["nominalQuota"]) for r in f["resources"] if r["name"] == GPU):
                    u = used.get(f["name"], 0)
                    rows.append(
                        {
                            "where": f"queue {q['metadata']['name']}",
                            "type": f["name"],
                            "total": total,
                            "used": u,
                            "free": max(0, total - u),
                            "most on one node": None,
                            "waiting": c["status"].get("pendingWorkloads", 0),
                        }
                    )
        for q in _get("resourcequotas"):
            hard, used = (q.get("status", {}).get(k) or {} for k in ("hard", "used"))
            for k in (k for k in hard if k.endswith(GPU)):
                total, u = _number(hard[k]), _number(used.get(k, 0))
                rows.append(
                    {
                        "where": f"quota {q['metadata']['name']}",
                        "type": None,
                        "total": total,
                        "used": u,
                        "free": max(0, total - u),
                        "most on one node": None,
                        "waiting": None,
                    }
                )
    except OSError as e:
        print(f"[queues: {e}]")
    try:
        nodes = json.loads(_kubectl("get", "nodes", "-o", "json", all=True))["items"]
        each = '{range .items[*]}{.spec.nodeName}{"\\t"}{.spec.containers[*].resources.requests.nvidia\\.com/gpu}{"\\n"}{end}'
        taken: dict[str, int] = {}
        for line in _kubectl(
            "get",
            "pods",
            "-A",
            "--field-selector=status.phase!=Succeeded,status.phase!=Failed",
            "-o",
            f"jsonpath={each}",
            all=True,
        ).splitlines():
            node, _, n = line.partition("\t")
            taken[node] = taken.get(node, 0) + sum(map(int, n.split()))
    except OSError as e:
        print(f"[the whole cluster: {e}]")
        return rows
    types: dict[str, list[tuple[int, int, int]]] = {}
    for n in nodes:
        if total := int(n["status"].get("allocatable", {}).get(GPU, 0)):
            u = taken.get(n["metadata"]["name"], 0)
            open_ = "Ready" in _true(n) and not n["spec"].get("unschedulable")
            kind = next((v for k in TYPES if (v := n["metadata"].get("labels", {}).get(k))), "?")
            types.setdefault(kind, []).append((total, u, max(0, total - u) if open_ else 0))
    for kind, x in sorted(types.items()):
        total, used, free = (sum(c) for c in zip(*x, strict=True))
        rows.append(
            {
                "where": "cluster",
                "type": kind,
                "total": total,
                "used": used,
                "free": free,
                "most on one node": max(f for _, _, f in x),
                "waiting": None,
            }
        )
    return rows


def launch(manifest: Mapping[str, Any] | str, hours: float | None = None) -> "Pod":
    """Create a Job or Pod from a manifest, a dict or YAML. hours: after that the cluster ends it, so that a forgotten one keeps no GPUs."""
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    if hours:
        x = json.loads(_kubectl("create", "--dry-run=client", "-o", "json", "-f", "-", input=text))
        if x["kind"] not in ("Job", "Pod"):
            raise ValueError(f"hours= is for a Job or a Pod, not for a {x['kind']}")
        x["spec"]["activeDeadlineSeconds"] = int(hours * 3600)
        text = json.dumps(x)
    name = _kubectl("create", "-f", "-", "-o", "name", input=text).split()[0]
    return Pod(name.split("/")[-1])


def sweep(
    settings: Sequence[Mapping[str, Any]],
    manifest: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    out: str,
    hours: float | None = None,
    every: float = 60,
) -> list[dict[str, Any]]:
    """Launch a Job for each setting and wait for all: a row for each, with the last line of its log. manifest(name, setting) makes the
    Job of that name. Rows go into `out` (JSONL; its name begins those of the jobs) as jobs end, and run again it does only the rest.
    You are woken for each that fails or cannot start.

    bg(sweep, [{"lr": 1e-4}, {"lr": 3e-4}], make, "runs/lr.jsonl", name="sweep"); show("runs/lr.jsonl", "sweep")
    """
    from lane.api import wake

    path, told = Path(out), set()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = {r["run"]: r for r in map(json.loads, path.read_text().splitlines())} if path.exists() else {}
    runs = {
        f"{path.stem}-{hashlib.md5(json.dumps(s, sort_keys=True).encode()).hexdigest()[:6]}": s
        for s in settings
    }
    for name in runs.keys() - rows.keys():
        try:
            launch(manifest(name, runs[name]), hours)
        except OSError as e:
            if "AlreadyExists" not in str(e):  # it was launched before a restart
                raise
    while left := runs.keys() - rows.keys():
        for j in _get("jobs"):
            name, end = j["metadata"]["name"], _true(j) & {"Complete", "Failed"}
            if name in left and end:
                last = _kubectl("logs", "--tail=1", f"job/{name}", ok=True).strip()
                rows[name] = {
                    **runs[name],
                    "run": name,
                    "state": "done" if "Complete" in end else "failed",
                    "last": last,
                }
                with path.open("a") as f:
                    f.write(json.dumps(rows[name]) + "\n")
                if "Failed" in end:
                    wake(f"{name} {runs[name]} failed: {last}")
        for p in map(_row, _get("pods")):
            if p["job"] in left - told and p["why"].split(":")[0] in NEVER:
                told.add(p["job"])
                wake(f"{p['job']} {runs[p['job']]} does not start: {p['why']}")
        time.sleep(every)
    return [rows[name] for name in runs]


# -- one pod ------------------------------------------------------------------------------------------------------------------------


class Pod:
    """A pod by its name, or by that of its job or Deployment. Commands run in `cwd`, and files keep the paths that they have here.

    pod = Pod("dev", cwd="/workspace/app")

    def attempt(command: str) -> str:  # edit here, run there
        pod.push("src")
        return pod.sh(command)

    train = bg(pod.sh, "python src/train.py", name="train").on_line("Traceback|CUDA", wake)
    """

    def __init__(self, name: str, cwd: str = "", container: str = "") -> None:
        self.name, self.cwd, self.container = name, cwd, container
        self._pod: str | None = None  # the name of the pod itself, once it is known

    def __repr__(self) -> str:
        r = _row(self.raw)
        return f"<Pod {r['name']}: {r['state']}{r['why'] and ', '}{r['why']}>"

    @property
    def raw(self) -> dict[str, Any]:
        """All that Kubernetes knows about it; LookupError if there is none."""
        x = self._pod and json.loads(_kubectl("get", "pod", self._pod, "-o", "json", ok=True) or "null")
        if x and x["status"].get("phase") in ("Pending", "Running"):
            return x
        every = _get("pods")
        mine = [p for p in every if p["metadata"]["name"] == self.name] or [
            p for p in every if _owner(p) == self.name
        ]
        if not mine:
            queued = [
                w
                for w in _get("workloads.kueue.x-k8s.io", ok=True)
                if _owner(w) == self.name and "Finished" not in _true(w)
            ]
            raise LookupError(
                f"{self.name} has no pod" + (f": queued, {_waits(queued[0])}" if queued else "")
            )
        # a job that failed before has old pods, too; of several that run beside each other the first
        alive = [p for p in mine if p["status"].get("phase") in ("Pending", "Running")]
        x = (
            min(alive, key=lambda p: p["metadata"]["name"])
            if alive
            else max(mine, key=lambda p: p["metadata"]["creationTimestamp"])
        )
        self._pod = x["metadata"]["name"]
        return x

    @property
    def labels(self) -> dict[str, str]:
        return self.raw["metadata"].get("labels", {})

    @property
    def priority(self) -> str | None:
        return _row(self.raw)["priority"]

    def wait(self) -> "Pod":
        """Until it runs, also in the queue. bg(pod.wait) tells you when that is. RuntimeError if it has ended or cannot start."""
        said: str | None = None
        while True:
            try:
                r = _row(self.raw)
            except LookupError as e:
                if "queued" not in str(e):
                    raise
                r = {"state": "queued", "why": str(e).partition("queued, ")[2]}
            if r["state"] == "running":
                return self
            if r["state"] in ("failed", "done"):
                raise RuntimeError(f"{self.name} has ended: {r['why'] or r['state']}")
            if r["why"] and r["why"] != said:
                said = r["why"]
                print(f"[{self.name}: {r['state']}, {said}]")
            time.sleep(3)

    def sh(self, command: str) -> Output:
        """Run a shell command there, like bash() here. It goes on when the connection breaks, and you still get all of its output.
        In bg() the output comes as it is written; stopping the job ends the command."""
        return self._follow(f"{datetime.now():%m%d-%H%M%S-%f}", command)

    def commands(self) -> list[dict[str, Any]]:
        """What sh() has started there: id, command, and how it ended. attach(id) follows one again."""
        out = self._exec(
            'cd /tmp/lane 2>/dev/null || exit 0; for d in */; do [ -e "$d/sh" ] || continue; printf "%s\\t%s\\t%s\\n" "${d%/}" "$(cat "$d/code" 2>/dev/null)" "$(head -c 200 "$d/sh" | tr "\\n\\t" "  ")"; done'
        )
        return [
            {"id": i, "exit": int(code) if code else None, "command": c}
            for i, code, c in (x.split("\t", 2) for x in out.decode().splitlines())
        ]

    def attach(self, id: str) -> Output:
        """The output of a command that sh() has started, from its beginning, until it ends."""
        return self._follow(id, "")

    def logs(self) -> None:
        """Print what the pod itself writes until it ends. RuntimeError with the reason if it fails; of one that crashes again and again
        the log of the container before is printed first. Stopping this stops nothing there.

        def loss(line: str) -> None:  # a curve that grows
            with open("loss.jsonl", "a") as f: f.write(json.dumps(ast.literal_eval(line)) + "\\n")
        bg(pod.logs, name="train").on_line(r"^{'loss'", loss)
        show("loss.jsonl", "loss", y="loss", x="epoch")
        """
        try:
            self._begun()
        except RuntimeError:
            if self._pod and _row(self.raw)["why"].startswith("CrashLoopBackOff"):
                said = _kubectl("logs", "--previous", self._pod, *self._c(), ok=True, raw=True)
                print(said.decode(errors="replace"), end="", flush=True)
            raise
        last = ""
        while True:
            before = last  # after a break the last second comes again
            p = _start(
                "logs",
                "-f",
                "--timestamps",
                *([f"--since-time={last[:19]}Z"] if last else []),
                self._pod,
                *self._c(),
            )
            try:
                for line in io.TextIOWrapper(p.stdout, "utf-8", "replace", newline="\n"):
                    at, _, text = line.rstrip("\r\n").partition(" ")
                    if at > before:
                        last = max(at, last)
                        print(text.split("\r")[-1], flush=True)
            finally:
                p.kill()
            r = self._state()
            if r["state"] == "done":
                return
            if r["state"] == "failed":
                raise RuntimeError(f"{self.name} failed: {r['why']}")
            time.sleep(2)

    def push(self, *paths: str) -> str:
        """Bring files or folders to the same paths there, only those that differ; of a folder in a git repository not what git ignores.
        What was pushed before and is deleted here is deleted there, too."""
        files = sorted({f for p in paths for f in _files(p)})
        if self.cwd:
            Pod(self.name, container=self.container)._exec('mkdir -p "$1"', self.cwd)
        there, before = self._sums(files, "pushed")
        new = [f for f in files if there.get(f) != _sum(f)]
        inside = lambda f: any(
            f == p or p == "." or f.startswith(f"{p}/") for p in map(os.path.normpath, paths)
        )
        gone = [f for f in before if f not in files and inside(f) and not os.path.lexists(f)]
        if new or gone:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz", compresslevel=1) as t:
                notes = "\n".join(sorted({*before, *files} - {*gone})).encode() + b"\n"
                for name, text in (("gone", "\n".join(gone).encode() + b"\n"), ("pushed", notes)):
                    info = tarfile.TarInfo(f".lane-push/{name}")
                    info.size = len(text)
                    t.addfile(info, io.BytesIO(text))
                for f in new:
                    t.add(f, recursive=False)
            self._exec(
                'tar -xzf - && while IFS= read -r f; do [ -z "$f" ] || rm -f -- "$f"; done < .lane-push/gone && mkdir -p /tmp/lane && mv .lane-push/pushed "/tmp/lane/$1" && rm -r .lane-push',
                self._note("pushed"),
                input=data.getvalue(),
            )
        return f"{len(new)} of {len(files)} files to {self.name}:{self.cwd or '.'}" + (
            f", {len(gone)} removed" if gone else ""
        )

    def pull(self, *paths: str) -> str:
        """Bring files or folders from there to the same paths here, only those that differ. For much data take a bucket."""
        paths = [_inside(p) for p in paths]
        there = self._exec(
            'for p in "$@"; do [ -e "$p" ] || { echo "there is no $p" >&2; exit 1; }; find "$p" -type f -exec md5sum {} +; done',
            *paths,
        ).decode()
        sums = {os.path.normpath(f): s for s, f in (x.split(maxsplit=1) for x in there.splitlines())}
        new = [f for f, s in sums.items() if not os.path.isfile(f) or _sum(f) != s]
        if new:
            data = self._exec("tar -czf - -T -", input="\n".join(new).encode() + b"\n")
            with tarfile.open(fileobj=io.BytesIO(data)) as t:
                t.extractall(".", filter="data")
        return f"{len(new)} of {len(sums)} files from {self.name}:{self.cwd or '.'}"

    def forward(self, port: int) -> str:
        """The address here of a port there. The tunnel is a job of yours that connects again when it breaks: me.jobs["tunnel-…"].stop()"""
        self.wait()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            here = s.getsockname()[1]
        tunnel, there = (
            shlex.join(_command("port-forward", f"pod/{self._pod}", f"{here}:{port}")),
            shlex.join(_command("get", "pod", self._pod)),
        )
        job = bg(
            bash,
            f'while :; do {tunnel}; case $({there} 2>&1) in *NotFound*) echo "the pod is gone"; exit 1; esac; sleep 1; done',
            name=f"tunnel-{self.name}-{port}",
        )
        for _ in range(150):
            with socket.socket() as s:
                if not s.connect_ex(("127.0.0.1", here)):
                    return f"http://127.0.0.1:{here}"
            time.sleep(0.1)
        job.stop()
        raise ConnectionError(f"no tunnel to {self.name}:{port}: {job.out[-500:]}")

    def usage(self) -> list[dict[str, Any]]:
        """How busy its GPUs, CPUs and memory are now.

        loop.timer(10, lambda: show(pod.usage(), "usage"), repeat=True)
        """
        text = self._exec(USAGE).decode()
        rows: list[dict[str, Any]] = []
        for line in text.splitlines():
            kind, *x = [y.strip() for y in line.split(",")]
            if kind == "gpu":
                i, name, busy, used, total, watts = x
                rows.append(
                    {
                        "what": f"gpu {i}",
                        "busy %": _float(busy),
                        "GB": round(_float(used) / 1024, 1),
                        "of GB": round(_float(total) / 1024, 1),
                        "W": _float(watts),
                        "is": name,
                    }
                )
            elif kind == "cpu":
                a, b, n = map(float, x)
                rows.append(
                    {
                        "what": "cpu",
                        "busy %": round((b - a) / 1e4 / n, 1),
                        "GB": None,
                        "of GB": None,
                        "W": None,
                        "is": f"{n:g} cores",
                    }
                )
            elif kind == "ram":
                rows.append(
                    {
                        "what": "ram",
                        "busy %": None,
                        "GB": round(int(x[0]) / 2**30, 1),
                        "of GB": round(int(x[1]) / 2**30, 1) if x[1].isdigit() else None,
                        "W": None,
                        "is": "",
                    }
                )
        return rows

    def delete(self) -> None:
        """Remove it from the cluster, with its job if it has one; by the name of a Deployment, that."""
        try:
            owner = next(iter(self.raw["metadata"].get("ownerReferences") or []), {})
            if owner.get("kind") == "ReplicaSet" and _owner(self.raw) == self.name:
                owner = {"kind": "Deployment", "name": self.name, "apiVersion": "apps/v1"}
            ref = (
                owner
                if owner.get("kind") == "Job" or owner.get("name") == self.name
                else {"kind": "Pod", "name": self._pod, "apiVersion": "v1"}
            )
        except LookupError:  # still in the queue
            ref = next(w for w in _get("workloads.kueue.x-k8s.io", ok=True) if _owner(w) == self.name)[
                "metadata"
            ]["ownerReferences"][0]
        group = ref["apiVersion"].partition("/")[0] if "/" in ref["apiVersion"] else ""
        _kubectl("delete", f"{ref['kind'].lower()}{group and '.'}{group}", ref["name"], "--wait=false")

    # -- how -----------------------------------------------------------------------------------------------------------------------

    def _begun(self) -> None:
        """As wait(), but one that has ended is fine, too: its logs are still there."""
        try:
            self.wait()
        except RuntimeError:
            if self._pod is None or _row(self.raw)["why"].split(":")[0] in NEVER:
                raise

    def _state(self) -> dict[str, Any]:
        try:
            return _row(self.raw)
        except LookupError as e:
            return {"state": "failed", "why": str(e)}
        except OSError:  # the cluster cannot be reached; that says nothing about the pod
            return {"state": "running", "why": ""}

    def _c(self) -> list[str]:
        return ["-c", self.container] if self.container else []

    def _note(self, what: str) -> str:
        return f"{what}-{hashlib.md5(self.cwd.encode()).hexdigest()[:8]}"

    def _exec(self, script: str, *args: str, input: bytes | None = None) -> bytes:
        """What a short script writes there, in cwd."""
        if not self._pod:
            self.wait()
        cd = 'cd "$0" || exit 1; ' if self.cwd else ""
        return _kubectl(
            "exec",
            "-i",
            self._pod,
            *self._c(),
            "--",
            "sh",
            "-c",
            cd + script,
            self.cwd or "sh",
            *args,
            input=input or b"",
            raw=True,
        )

    def _sums(self, files: Sequence[str], note: str) -> tuple[dict[str, str], list[str]]:
        """({file: its MD5 there}, the files that were pushed before)."""
        out = self._exec(
            'cat "/tmp/lane/$1" 2>/dev/null; echo; echo --; while IFS= read -r f; do [ ! -f "$f" ] || md5sum -- "$f"; done',
            self._note(note),
            input="\n".join(files).encode() + b"\n",
        ).decode()
        before, _, sums = out.partition("\n--\n")
        return {f: s for s, f in (x.split(maxsplit=1) for x in sums.splitlines())}, [
            x for x in before.splitlines() if x
        ]

    def _follow(self, id: str, command: str) -> Output:
        self.wait()
        out = cells.sink()
        live = bool(out and out.job.backgrounded)  # called by bg()
        parts: list[bytes] = []
        got, lost, text = 0, False, codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while True:
                script = command.encode()
                p = _start(
                    "exec",
                    "-i",
                    self._pod,
                    *self._c(),
                    "--",
                    "sh",
                    "-c",
                    RUN,
                    id,
                    str(got),
                    self.cwd,
                    str(len(script)),
                    stdin=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    p.stdin.write(script), p.stdin.close()
                    while data := p.stdout.read1(65536):
                        got, lost = got + len(data), False
                        parts.append(data)
                        if live:
                            print(text.decode(data), end="", flush=True)
                    said = p.stderr.read().decode(errors="replace")
                except BrokenPipeError:
                    said = p.stderr.read().decode(errors="replace")
                finally:
                    p.kill(), p.wait()
                if end := re.search(r"^lane: (\w+) ?(.*)$", said, re.M):
                    break
                if not got and re.search(
                    r"executable file not found|container not found|is not valid for pod|orbidden|cd:|can't cd",
                    said,
                ):
                    raise OSError(said.strip()[-1000:])
                if (r := self._state())["state"] != "running":
                    raise RuntimeError(f"{self.name} is gone: {r['why'] or r['state']}")
                if not lost:
                    lost = True
                    print(
                        f"[{self.name}: {said.strip()[-200:] or 'the connection broke'}; the command goes on, trying again]"
                    )
                time.sleep(2)
        except BaseException as e:
            if command and not isinstance(e, Exception):  # it was stopped here
                self._kill(id)
            raise
        if end[1] != "exit":
            raise RuntimeError(f"{self.name}: {end[2]}")
        data = b"".join(parts)
        code = int(end[2])
        return (_Seen if live else Output)(
            data.decode("utf-8", "replace").removesuffix("\n"),
            _data=data,
            _code=code,
            _how=f"exit {code}" if code else "",
            _script=command,
        )

    def _kill(self, id: str) -> None:
        """End a command and all that it has started, in a process that our own end does not take along."""
        _start(
            "exec",
            self._pod,
            *self._c(),
            "--",
            "sh",
            "-c",
            'p=$(cat "/tmp/lane/$0/pid") && kill -TERM -"$p" && sleep 3; kill -KILL -"$p"',
            id,
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )


class _Seen(Output):
    """Its text is what the job has printed already."""

    def shown(self) -> str:
        self._seen = True
        return self._how and f"[{self._how}]"


# Starts the command of stdin ($3 bytes) once, whatever becomes of the connection, and gives its output from byte $1 on; the same $0 again goes on.
RUN = r"""
d=/tmp/lane/$0 n=$1
mkdir -p /tmp/lane
if mkdir "$d" 2>/dev/null; then
  cat >"$d/new"
  [ "$3" -gt 0 ] || { rm -r "$d"; echo "lane: none there is no command $0" >&2; exit; }
  [ $(($(wc -c <"$d/new"))) -eq "$3" ] || { rm -r "$d"; exit 1; }  # half of it came
  mv "$d/new" "$d/sh"
  : >"$d/out"
  [ -z "$2" ] || cd "$2" 2>"$d/out" || echo 1 >"$d/code"
  [ -e "$d/code" ] || setsid sh -c 'echo $$ >"$0/pid"; "$1" "$0/sh" >"$0/out" 2>&1 </dev/null; echo $? >"$0/end"; mv "$0/end" "$0/code"' "$d" "$(command -v bash || command -v sh)" >/dev/null 2>&1 </dev/null &
fi
while :; do
  e=; [ ! -e "$d/code" ] || e=1
  s=$(($(wc -c <"$d/out")))
  if [ "$s" -gt "$n" ]; then tail -c +$((n + 1)) "$d/out" | head -c $((s - n)); n=$s
  elif [ "$e" ]; then echo "lane: exit $(cat "$d/code")" >&2; exit
  elif p=$(cat "$d/pid" 2>/dev/null) && [ "$p" ] && ! kill -0 "$p" 2>/dev/null && [ ! -e "$d/code" ]; then echo "lane: killed the command was killed" >&2; exit
  else sleep 0.3; fi
done
"""
USAGE = r"""
nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,power.draw --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu,/'
c=/sys/fs/cgroup
if [ -e $c/cpu.stat ] && [ -e $c/memory.current ]; then
  a=$(sed -n 's/^usage_usec //p' $c/cpu.stat); sleep 1; b=$(sed -n 's/^usage_usec //p' $c/cpu.stat)
  read -r q per <$c/cpu.max 2>/dev/null || q=max
  if [ "$q" = max ]; then n=$(nproc); else n=$(awk "BEGIN{print $q/$per}"); fi
  echo "cpu,$a,$b,$n"
  echo "ram,$(cat $c/memory.current),$(cat $c/memory.max)"
fi
true
"""


@functools.cache
def _place() -> tuple[str | None, str | None]:
    """Context and namespace of the first call: another terminal may switch them meanwhile. None inside a pod, where there is no context."""
    p = subprocess.run(
        ["kubectl", "config", "view", "--minify", "-o", "json"], capture_output=True, text=True
    )
    x = json.loads(p.stdout or "{}")
    return (
        (x["current-context"], (x["contexts"][0].get("context") or {}).get("namespace") or "default")
        if x.get("contexts")
        else (None, None)
    )


def _command(*args: str, all: bool = False) -> list[str]:
    context, namespace = _place()
    return [
        "kubectl",
        *(["--context", context] if context else []),
        *([] if all or not namespace else ["-n", namespace]),
        *args,
    ]


def _start(
    *args: str,
    stdin: int = subprocess.DEVNULL,
    stdout: int = subprocess.PIPE,
    stderr: int = subprocess.DEVNULL,
    **kw: Any,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(_command(*args), stdin=stdin, stdout=stdout, stderr=stderr, **kw)


def _kubectl(
    *args: str, input: str | bytes | None = None, ok: bool = False, raw: bool = False, all: bool = False
) -> Any:  # bytes with raw
    """What kubectl prints. ok: "" if there is no such thing."""
    p = subprocess.run(
        _command(*args, all=all),
        input=input.encode() if isinstance(input, str) else input,
        stdin=subprocess.DEVNULL if input is None else None,
        capture_output=True,
    )
    said = p.stderr.decode(errors="replace").strip()
    if p.returncode and not (ok and re.search(r"NotFound|not found|doesn't have a resource type", said)):
        raise OSError(said[-1000:] or f"kubectl {args[0]} ended with {p.returncode}")
    return p.stdout if raw else "" if p.returncode else p.stdout.decode()


def _get(kind: str, *args: str, ok: bool = False) -> list[dict[str, Any]]:
    text = _kubectl("get", kind, *args, "-o", "json", ok=ok)
    return json.loads(text)["items"] if text else []


def _true(x: Mapping[str, Any]) -> set[str]:
    return {c["type"] for c in x.get("status", {}).get("conditions") or [] if c["status"] == "True"}


def _owner(x: Mapping[str, Any]) -> str | None:
    """The name of what has made it; for a pod of a Deployment that, not its ReplicaSet."""
    name = next((o["name"] for o in x["metadata"].get("ownerReferences") or []), None)
    made = (x["metadata"].get("labels") or {}).get("pod-template-hash")
    return name.removesuffix(f"-{made}") if name and made else name


def _waits(w: Mapping[str, Any]) -> str:
    """Why a workload is still in the queue, in the words of Kueue."""
    c = next(
        (
            c
            for c in w.get("status", {}).get("conditions") or []
            if c["type"] == "QuotaReserved" and c["status"] == "False"
        ),
        {},
    )
    return c.get("message") or c.get("reason") or "waits for its turn"


def _age(x: Mapping[str, Any]) -> str:
    s = (
        datetime.now(timezone.utc)
        - datetime.fromisoformat(x["metadata"]["creationTimestamp"].replace("Z", "+00:00"))
    ).total_seconds()
    return f"{s / 86400:.1f}d" if s > 86400 else f"{s / 3600:.1f}h" if s > 3600 else f"{s / 60:.0f}m"


def _number(x: str | float) -> int:
    """A quantity such as 8 or "8" or "2k"."""
    x = str(x)
    return int(float(x[:-1]) * 1000) if x.endswith("k") else int(float(x))


def _float(x: str) -> float:
    try:
        return float(x)
    except ValueError:  # [N/A]
        return 0.0


def _gpus(spec: Mapping[str, Any]) -> int:
    return sum(
        int(
            (c.get("resources", {}).get("limits") or c.get("resources", {}).get("requests") or {}).get(GPU, 0)
        )
        for c in spec["containers"]
    )


def _row(p: Mapping[str, Any]) -> dict[str, Any]:
    """How a pod is, in the words that decide what to do next."""
    s, m = p.get("status", {}), p["metadata"]
    phase, why = s.get("phase", "Pending"), ""
    each = [*(s.get("initContainerStatuses") or []), *(s.get("containerStatuses") or [])]
    for c in each:
        now, before = c.get("state") or {}, (c.get("lastState") or {}).get("terminated") or {}
        if (t := now.get("terminated")) and t.get("exitCode"):
            why = f"{t.get('reason') or 'Error'}, exit {t['exitCode']}"
        elif (w := now.get("waiting")) and w.get("reason") not in (
            None,
            "ContainerCreating",
            "PodInitializing",
        ):
            why = f"{w['reason']}: {w.get('message') or before.get('reason') or ''}".strip(": ")
        elif before.get("exitCode") and not why:
            why = f"started again after {before.get('reason')}, exit {before['exitCode']}"
    if s.get("reason"):  # Evicted, DeadlineExceeded
        why = f"{s['reason']}: {s.get('message', '')}".strip(": ")
    if phase == "Pending" and not why:
        why = next(
            (
                c.get("message", "")
                for c in s.get("conditions") or []
                if c["type"] == "PodScheduled" and c["status"] == "False"
            ),
            "",
        )
    state = {"Succeeded": "done", "Failed": "failed", "Running": "running"}.get(phase, "pending")
    if why.split(":")[0] in NEVER:
        state = "failed"
    labels = m.get("labels") or {}
    return {
        "name": m["name"],
        "job": _owner(p) or m["name"],
        "state": state,
        "why": " ".join(why.split()),
        "gpus": _gpus(p["spec"]),
        "queue": labels.get(QUEUE),
        "priority": labels.get(PRIORITY) or p["spec"].get("priorityClassName"),
        "age": _age(p),
        "node": p["spec"].get("nodeName"),
    }


def _inside(path: str) -> str:
    path = os.path.normpath(path)
    if os.path.isabs(path) or path.split("/")[0] == "..":
        raise ValueError(f"{path}: give a path inside this folder; the other side is Pod(cwd=...)")
    return path


def _files(path: str) -> list[str]:
    """The files of a folder, without what git ignores; a file itself always counts."""
    path = _inside(path)
    if not os.path.isdir(path):
        os.stat(path)
        return [path]
    p = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z", "--", path], capture_output=True, text=True
    )
    found = p.stdout.split("\0") if not p.returncode else (str(f) for f in Path(path).rglob("*"))
    return sorted({os.path.normpath(f) for f in found if f and os.path.isfile(f)})


def _sum(file: str | Path) -> str:
    h = hashlib.md5()
    with open(file, "rb") as f:
        while part := f.read(1 << 20):
            h.update(part)
    return h.hexdigest()
