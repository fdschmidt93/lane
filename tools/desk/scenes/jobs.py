"""Four background jobs: a training that prints, a server that stays, one that fails after ten seconds, one that is done soon."""

START = """
bg(bash, 'for i in $(seq 1 300); do echo "step $i  loss 0.$((900 - i))"; sleep 1; done', name="train")
bg(bash, "python -u -m http.server 0 --bind 127.0.0.1", name="server")
bg(bash, "echo loading; sleep 10; echo 'CUDA out of memory' >&2; exit 1", name="eval")
bg(bash, "sleep 4; echo 12 files", name="download")
"""
steps = [{"say": "I start four jobs.", "ipython": START}, "They run.", "I have seen it."]
