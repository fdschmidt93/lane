---
name: vllm
description: Serve a model with vLLM, watch it, load-test it, and send it many requests
---

`serving` looks at a server, `infer` sends it requests. Both take its address: a server on a pod gets one with `Pod.forward()` of the skill `kubernetes`.

```python
from infer import infer
from k8s import Pod
from serving import bench, load, ready

# Start it on a pod, and be told when it answers or why it does not.
pod = Pod("dev")
server = bg(pod.sh, "vllm serve org/model --max-model-len 16384", name="vllm").on_line("Error|out of memory", wake)
url = pod.forward(8000)
bg(ready, url, name="ready")

# The user watches it while it works.
watch = loop.timer(15, lambda: show([load(url)], "server"), repeat=True)  # watch.stop() ends it

# How much it can do: a row for each rate. One change of the server at a time, each with a file of its own.
bg(bench, url, (1, 2, 4, 8, 16), words=2000, tokens=300, out="bench/a.jsonl", name="bench")
show("bench/a.jsonl", "bench")

# The work itself: run again, it does only what is missing.
bg(infer, rows, "runs/a.jsonl", "org/model", url=url, max_tokens=512, temperature=0)
show("runs/a.jsonl", "answers")
```

- Look at three answers before you send thousands.
- `waiting` grows and the cache is full: too many long requests at once. `waiting` grows and the cache is not full: `--max-num-seqs`.
  `preempted` grows: work is done twice, so more memory for the cache, or fewer requests at once.
- Many hours, or much data: run `infer.py` on the pod with the answers in a bucket, see the docstring of `infer()`.
