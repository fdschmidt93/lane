---
name: kubernetes
description: Work on a Kubernetes cluster: free GPUs, jobs, a pod as a second machine with commands, files, logs and tunnels
---

`k8s` works with the context and namespace that kubectl has now. A pod is found by its name or by that of its job, whoever has started it.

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
train = bg(pod.sh, "python src/train.py --out out/a", name="train").on_line("Traceback|CUDA|nan", wake)
loop.timer(10, lambda: show(pod.usage(), "usage"), repeat=True)

# A job: its logs until it ends, with the reason if it fails. Each line that has a loss goes into a file, whose curve the user sees grow.
job = launch(manifest, hours=12)

def loss(line: str) -> None:
    """Add the numbers of a line such as {'loss': 0.4, 'step': 10} to the curve."""
    with open("out/loss.jsonl", "a") as f:
        f.write(json.dumps(ast.literal_eval(line)) + "\n")

bg(job.logs, name="logs").on_line(r"^\{'loss'", loss).on_line("Traceback|CUDA|nan", wake)
show("out/loss.jsonl", "loss", y="loss", x="step")
```

- One command on a pod is one step of the work, not a script of a hundred lines in quotes: write files here and `push` them.
- Checkpoints and data go through a bucket, not through `push` and `pull`.
- `delete()` only what this conversation has started, or what the user has named. A pod that nobody uses keeps its GPUs: say so.
