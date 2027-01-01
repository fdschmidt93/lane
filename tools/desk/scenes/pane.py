"""Everything that stands beside the conversation: a curve that grows, a table that changes, a long log, a picture."""

START = """
import json, time, pathlib, struct, zlib
pathlib.Path("runs.jsonl").write_text(""), pathlib.Path("app.log").write_text("".join(f"line {i}\\n" for i in range(500)))
W, H = 160, 90
rows = b"".join(b"\\0" + bytes(v for x in range(W) for v in (x, 2 * y, 120)) for y in range(H))
chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
pathlib.Path("picture.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))

def run():
    for i in range(200):
        with open("runs.jsonl", "a") as f:
            f.write(json.dumps({"step": i, "loss": 3 / (1 + i / 20), "lr": 0.001}) + "\\n")
        time.sleep(0.5)

show("runs.jsonl", "loss", y="loss", x="step"), show("app.log", "log")
show([{"model": m, "accuracy": a, "cost": c} for m, a, c in (("small", 0.71, 0.4), ("large", 0.84, 3.1), ("large, 4 bit", 0.83, 1.2))], "models")
bg(run, name="run")
"""
steps = [
    {"ipython": START},
    "Beside this conversation are the loss, a log and a table.",
    {"ipython": "show('picture.png')"},
    "And a picture.",
]
