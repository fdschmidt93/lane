# For machine learning: a cluster, vLLM, evals

    lane add ./examples/ml

Then agents in all your projects have these; in lane `/skill` lists them. `lane remove ml` takes them away again.

- `/skill kubernetes`: free GPUs in your queue (Kueue or a quota) and on the cluster, jobs, and a pod as a second machine: run commands that survive
  a broken connection, push code, follow logs, tunnels. Its library is `k8s`.
- `/skill vllm`: is the server up, how busy is it, how much can it do (`serving`), and `infer()` for many requests: the answers are in one file; run
  again, it does only what is missing. `infer.py` is also a program that you can copy to a pod, with the answers in GCS.
- `/skill cluster`: a form for the facts of your own cluster.
- `lib/evals.py`: `samples()` reads what lm-eval, lighteval and Inspect have written, `summary()` and `compare()` say how runs differ.

To see only your own pods, say which these are: `MINE = "user=YOUR_NAME"` at the top of `k8s.py`, a selector as for `kubectl -l`.

Metrics need no library: `show("log.jsonl", "loss", y="loss")` draws curves that follow the file. For trackio, `trackio get metric --project P --run R
--metric loss --json`, or its SQLite file. `/skill distill` comes with lane: it reads your past sessions and proposes what to add.
