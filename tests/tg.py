#!/usr/bin/env python3
"""A made-up tg 0.2.0: speaks its protocol without a browser, at once, and takes nothing but what _tg.py says that lane sends. It knows the page that draws
lane's charts, and zooms, hides and tells as that does. What goes wrong is said by the file `trouble` beside it: "gone" ends at once, "hang" never draws, "nonsense" sends what
is no JSON, "die" ends when it is first pointed at, "bad" refuses each chart, "evil" sends orders to the terminal in everything, "restless" draws an empty picture and the
right one in turn, all the time. As the real one it sends an empty picture first after open and resize, then what was there before in the new size, and a frame only for a credit, always the last."""

import base64
import fcntl
import json
import re
import struct
import sys
import termios
import threading
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
TROUBLE = (HERE / "trouble").read_text().strip() if (HERE / "trouble").exists() else ""
OPS = {
    "frames",
    "theme",
    "open",
    "resize",
    "ack",
    "pointer",
    "wheel",
    "key",
    "update",
    "reload",
    "dialog",
    "menu",
    "close",
}
EMPTY = [0, 0, 0]  # no other picture has this colour
views, THEME = {}, {}


def png(width, height, colour, mark=0):
    """A picture of one colour, with a number in its first line, as the page of lane's charts makes it."""
    part = lambda kind, data: (
        struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    )
    line = (
        b"".join(bytes([10 + 3 * on] * 3) * 8 for on in (0, 1, *(mark >> i & 1 for i in range(14))))
        if mark
        else b""
    )
    rows = zlib.compress(
        b"\0" + (line + bytes(colour) * width)[: 3 * width] + (b"\0" + bytes(colour) * width) * (height - 1),
        1,
    )
    return base64.b64encode(
        b"\x89PNG\r\n\x1a\n"
        + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + part(b"IDAT", rows)
        + part(b"IEND", b"")
    ).decode()


def tell(event, view=None, **fields):
    print(json.dumps({"event": event, **({"view": view} if view else {}), **fields}), flush=True)


def cell():
    try:
        with open("/dev/tty") as f:
            rows, cols, x, y = struct.unpack("HHHH", fcntl.ioctl(f, termios.TIOCGWINSZ, b"\0" * 8))
        return x // cols, y // rows
    except (OSError, ZeroDivisionError):
        return 16, 34


class View:
    def __init__(self, name, spec, cols, rows):
        (
            self.name,
            self.spec,
            self.cols,
            self.rows,
            self.zoom,
            self.hidden,
            self.at,
            self.option,
            self.chart,
            self.n,
        ) = name, spec, cols, rows, [0, 100], [], None, {}, None, 0
        self.frames = self.shown = self.flies = 0
        self.mouse = None
        self.credit, self.last = True, None
        [self.kind] = spec
        self.lay()
        tell("page", name, url=spec.get("url") or "about:srcdoc")
        tell("loaded", name)
        self.draw(empty=True)
        if TROUBLE != "hang":
            if self.kind != "chart":
                self.draw()
            tell("settled", name)

    def lay(self):
        self.size = self.cols, self.rows
        x, y = cell()
        if self.kind == "svg":  # as large as it says
            w, h = map(
                float, re.search(r"viewBox=.[\d.-]+ [\d.-]+ ([\d.]+) ([\d.]+)", self.spec["svg"]).groups()
            )
            scale = min(round(y / 17), self.cols * x / w, self.rows * y / h)
            self.size = (
                min(self.cols, int(-(-round(w * scale) // x))),
                min(self.rows, int(-(-round(h * scale) // y))),
            )
        tell(
            "layout",
            self.name,
            kind="page" if self.kind == "url" else self.kind,
            cols=self.size[0],
            rows=self.size[1],
            width=self.size[0] * x,
            height=self.size[1] * y,
            asked={"cols": self.cols, "rows": self.rows},
        )

    def draw(self, empty=False):
        self.frames += 1
        x, y = cell()
        w, h = self.size[0] * x, self.size[1] * y
        colour = (
            EMPTY
            if empty
            else [
                1
                | zlib.crc32(json.dumps([THEME, self.option, self.zoom, self.hidden, self.at]).encode()) >> n
                & 255
                for n in (0, 8, 16)
            ]
        )
        self.last = {
            "png": png(w, h, colour, 0 if empty else self.n)
            if TROUBLE != "evil"
            else "\x1b]52;c;ZXZpbA==\x07",
            "width": w,
            "height": h,
            "cols": self.size[0],
            "rows": self.size[1],
        }
        self.publish()

    def publish(self):
        if self.credit and not self.flies and self.frames > self.shown:
            self.credit, self.flies = False, self.frames
            tell("frame", self.name, frame=self.frames, **self.last)

    @property
    def ends(self):
        """The first and the last x, as the zoom has them."""
        xs = [
            p[0]
            for s in self.option.get("series", [])
            for p in s.get("data") or []
            if isinstance(p, list) and isinstance(p[0], (int, float))
        ] or [0]
        low, high = min(xs), max(xs)
        return [low + (high - low) * z / 100 for z in self.zoom]

    def say(self, **what):
        tell("console", self.name, level="info", text="lane:" + json.dumps({"chart": self.chart, **what}))

    def stand(self):
        if self.mouse is not None:  # what is there now, also after a zoom
            low, high = self.ends
            self.at = round(low + (high - low) * self.mouse / self.cols)
        self.say(
            zoom=[[*self.zoom, *self.ends] for _ in self.option.get("dataZoom") or []],
            hidden=self.hidden,
            at=self.at,
            y=self.at and 1,
        )

    def lane(self, chart=None, draw=None, stands=None, n=0, pixels=None, zoom=None):
        if draw:
            if TROUBLE == "bad":
                return tell(
                    "console", self.name, level="error", text="update failed: TypeError: it is broken"
                )
            if TROUBLE == "hang":
                return
            if chart != self.chart:
                self.at, self.mouse = stands.get("at"), None
            self.chart, self.option, self.zoom, self.n = chart, draw, [0, 100], n
            for z in stands.get("zoom") or []:
                if z[0] > 0 or z[1] < 100:
                    low, high = self.ends
                    self.zoom = [
                        100 * (z[2] - low) / (high - low),
                        100 * (z[3] - low) / (high - low) if z[1] < 100 else 100,
                    ]
            self.hidden = list(stands.get("hidden") or []) if "legend" in draw else []
        self.zoom = zoom or self.zoom
        self.stand()

    def do(self, op, m):
        if op == "ack":
            self.credit |= m["credit"]
            self.shown, self.flies = max(self.shown, m["frame"]), 0
            return self.publish()
        if op == "resize":
            self.cols, self.rows = m["cols"], m["rows"]
            self.lay()
            self.draw(empty="text" not in self.option)
            time.sleep(0.01 * bool(self.n))  # so that this one goes out, too
        elif (
            op == "update" and "text" in m["update"]["lane"]
        ):  # a formula or a diagram; as large as it has letters
            its = m["update"]["lane"]
            self.n, self.option = its["n"], its
            wrong = {"wrong": "it makes no sense\nhere"} if "nonsense" in its["text"] else {}
            size = {"cols": max(20, len(its["text"])), "rows": 3}
            tell(
                "console",
                self.name,
                level="info",
                text="lane:" + json.dumps({"n": self.n, **(wrong or size)}),
            )
            if wrong or (self.cols, self.rows) != (size["cols"], 3):
                return
        elif op == "update":
            self.lane(**m["update"]["lane"])
        elif op == "pointer" and m["kind"] == "move":
            if TROUBLE == "die":
                sys.exit(3)
            if self.kind == "chart":
                was, self.mouse = self.at, m["x"]
                self.stand()
                if self.at == was:
                    return
        elif op == "wheel" and self.kind == "chart":
            (a, b), at = self.zoom, m["x"] / self.cols
            by = (b - a) * (1 - 1 / 1.1 if m["dy"] < 0 else 1 - 1.1)
            self.zoom = [max(0, a + by * at), min(100, b - by * (1 - at))]
            self.stand()
        elif op not in ("reload", "key"):
            return
        if TROUBLE not in ("hang", "bad"):
            self.draw()
            if op == "reload":
                tell("settled", self.name)


def restless():
    while True:
        time.sleep(0.1)
        for v in [v for v in views.values() if v.kind == "chart"]:
            v.draw(empty=v.frames % 2)


def main():
    if "--version" in sys.argv:
        return print("Version: 0.2.0")
    if TROUBLE == "gone":
        sys.exit("no Ladybird host")
    x, y = cell()
    tell(
        "hello",
        protocol="1.3",
        version="0.2.0",
        cell={"width": x, "height": y},
        ratio=round(y / 17),
        p3=False,
    )
    if TROUBLE == "nonsense":
        print('Segmentation fault \x1b[31m\n[]\n7\n{"event": null}', flush=True)
    if TROUBLE == "restless":
        threading.Thread(target=restless, daemon=True).start()
    for line in sys.stdin:
        m = json.loads(line)
        op, view = m["op"], views.get(m.get("view"))
        if op not in OPS:
            sys.exit(f"tg.py knows no {op}")
        if op == "theme":
            THEME.update(m)
        elif op == "open":
            views[m["view"]] = View(m["view"], m["spec"], m["cols"], m["rows"])
        elif op == "close" and view:
            del views[view.name]
            tell("closed", view.name)
        elif view:
            view.do(op, m)
            if TROUBLE == "evil":
                (
                    tell("page", view.name, title="\x1b]52;c;ZXZpbA==\x07evil", url="\x1b[2J"),
                    tell("clipboard", view.name, text="evil"),
                )


if __name__ == "__main__":
    main()
