"""The part of lane bench that runs behind the wall. It makes the relay's socket a local port, then
inside.py COMMAND …  starts the command, and writes the CPU seconds of it and all it started to ~/cpu
inside.py lane       starts the lane that is tested, by its own lane.embed, and is a pipe to it: a line of JSON on stdin is a request of the
                     client protocol, and what lane says about sessions and blocks comes out, a line each"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import resource
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pi runs this file, too, and has no lane
    from lane.core.wire import Request


def pump(a: socket.socket, b: socket.socket) -> None:
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    for s, how in ((a, socket.SHUT_RD), (b, socket.SHUT_WR)):
        with contextlib.suppress(OSError):
            s.shutdown(how)


def forward(server: socket.socket) -> None:
    while True:
        here, _ = server.accept()
        there = socket.socket(socket.AF_UNIX)
        there.connect("/run/relay")
        for pair in ((here, there), (there, here)):
            threading.Thread(target=pump, args=pair, daemon=True).start()


async def lane() -> None:
    from lane.embed import connect

    say = lambda **m: print(json.dumps(m), flush=True)
    client, close = await connect(".")

    async def hear() -> None:
        async for m in client:
            if m["op"] in ("session", "block"):
                say(**m)
        say(op="over")

    async def ask(m: Request) -> None:
        try:
            r = await client.ask(m.pop("op"), **m)
            if "name" in r:
                say(op="new", name=r["name"])
            if "n" in r:
                say(op="asked", n=r["n"])
        except RuntimeError as e:
            say(op="refused", error=str(e))

    task = asyncio.create_task(hear())
    while line := await asyncio.to_thread(sys.stdin.readline):
        await ask(json.loads(line))
    task.cancel()
    await close()


if os.path.exists("/run/relay"):
    threading.Thread(
        target=forward, args=(socket.create_server(("127.0.0.1", 8377), backlog=512),), daemon=True
    ).start()
if sys.argv[1] == "lane":
    asyncio.run(lane())
else:
    ctypes.CDLL(None).prctl(36, 1)  # what outlives its parent becomes our child, so that its time counts
    code = subprocess.call(sys.argv[1:])
    with contextlib.suppress(ChildProcessError):
        while True:
            os.wait()
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    (Path.home() / "cpu").write_text(str(used.ru_utime + used.ru_stime))
    sys.exit(code)
