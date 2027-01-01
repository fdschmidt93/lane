---
name: kubernetes
description: Work on a Kubernetes cluster: free GPUs, jobs, a pod as a second machine with commands, files, logs and tunnels
---

`k8s` works with the context and namespace that kubectl has now. A pod is found by its name or by that of its job or Deployment, whoever has started it.

```python
from k8s import GPU, Pod, gpus, launch, pods

show(gpus(), "gpus")  # free in our queue, and on the cluster
show(pods(), "pods")  # those of the user, failed first, each with why it does not run

# Edit here, run there: a function of yours for each thing that you do twice.
pod = Pod("dev", cwd="/workspace/app")

def attempt(command: str) -> str:
    """Run a command on the pod with the code as it is here."""
    print(pod.push("src"))
    return pod.sh(command)

attempt("python -m pytest -q tests/test_loader.py")

# What takes long runs beside you, and goes on there when the connection breaks. You are woken when it ends and when a line says that it fails.
nans: list[str] = []

def nan(line: str) -> None:
    """A run that has diverged says nan in every line: wake for the first."""
    if not nans:
        wake(line)
    nans.append(line)

train = bg(pod.sh, "python src/train.py --out out/a", name="train").on_line("Traceback|CUDA", wake).on_line(r"\bnan\b", nan)
usage = loop.timer(10, lambda: show(pod.usage(), "usage"), repeat=True)
loop.on("job.exit", lambda e: usage.stop(), job="train")  # with a timer that repeats you are never done

# A job: its logs until it ends, with the reason if it fails. Each line that has a loss goes into a file, whose curve the user sees grow.
job = launch(manifest, hours=12)

def loss(line: str) -> None:
    """Add the numbers of a line such as {'loss': 0.4, 'step': 10} to the curve."""
    with open("out/loss.jsonl", "a") as f:
        f.write(json.dumps(ast.literal_eval(line)) + "\n")

bg(job.logs, name="logs").on_line(r"^\{'loss'", loss).on_line("Traceback|CUDA", wake).on_line(r"\bnan\b", nan)
show("out/loss.jsonl", "loss", y="loss", x="step")
```

A watch that survives a restart of lane, written to `me.folder / "plugins/watch.py"`; it looks at the cluster, not at a job here:

```python
from pathlib import Path
from k8s import Pod, pods
from lane.api import loop, wake
idle: list[bool] = []
def look() -> None:
    row = next((r for r in pods("") if r["job"] == "run"), {"state": "gone", "why": ""})
    idle.append(row["state"] == "running" and max((g["busy %"] for g in Pod("run").usage() if g["what"][:3] == "gpu"), default=100) < 5)
    if row["state"] in ("failed", "done", "gone") or idle[-2:] == [True, True]:
        watch.stop(), Path(__file__).unlink(), wake(f"run: {row['state']} {row['why']}, GPUs idle: {idle[-1]}")
watch = loop.timer(600, look, repeat=True)
```

- One command on a pod is one step of the work, not a script of a hundred lines in quotes: write files here and `push` them.
- After a restart of lane, or a reboot, the job here has ended but the command of `pod.sh` still runs there: `pod.commands()`, then
  `bg(pod.attach, id)`.
- Several settings of one Job: `sweep()`, see its docstring.
- Checkpoints and data go through a bucket, not through `push` and `pull`.
- `delete()` only what this conversation has started, or what the user has named. A pod that nobody uses keeps its GPUs: say so.
