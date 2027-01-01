"""An agent that is busy for two minutes, for messages while it works, stopping and leaving."""

steps = [
    {"ipython": "%%bash\nfor i in $(seq 1 60); do echo $i; sleep 1; done"},
    {"pace": 30, "say": "I write slowly. " * 100},
]
