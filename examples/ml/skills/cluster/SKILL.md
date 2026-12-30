---
name: cluster
description: The facts of our cluster: where jobs run, how we start them, and what has gone wrong before
---

(A form to fill in: copy it to `~/.config/lane/skills/cluster/`; `/skill distill fill in the skill cluster` does it from your past sessions. How to work
there is in the skill `kubernetes`. Delete what you do not need.)

# Where

- context and namespace:
- queue, and the priorities:
- which pods are mine, as for `kubectl -l`:
- GPU pools, with the labels and tolerations to ask for them:
- images, and how a new one is built:
- buckets, and the folder each kind of data goes to:

# Start a job

With our wrapper, not with a manifest of your own:

    (one real call)

# Serve a model with vLLM

    (one real command, with the flags that matter here: --max-model-len, --gpu-memory-utilization, --tensor-parallel-size)

# When something does not start

What it was here so far:

| what you see | what it is | what to do |
|---|---|---|

# Never without asking

- delete a job or a volume that you have not made
- take more GPUs than:
