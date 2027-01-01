"""Chromium without a window, driven over a pipe (the DevTools protocol), so that no package is needed."""

import base64
import itertools
import json
import os
import subprocess
import threading
import time


class Browser:
    def __init__(self, profile):
        there, out = os.pipe()
        back, here = os.pipe()

        def pipes():  # it reads from 3 and writes to 4
            os.dup2(there, 13), os.dup2(here, 14), os.dup2(13, 3), os.dup2(14, 4)

        flags = [
            "--headless=new",
            "--remote-debugging-pipe",
            "--no-first-run",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile}",
        ]
        self.process = subprocess.Popen(
            ["chromium", *flags, "about:blank"],
            preexec_fn=pipes,
            close_fds=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(there), os.close(here)
        self.writer, self.reader = os.fdopen(out, "wb", 0), os.fdopen(back, "rb")
        self.ids, self.answers, self.events, self.news = itertools.count(1), {}, [], threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        rest = b""
        while data := self.reader.read1(65536):
            *messages, rest = (rest + data).split(b"\0")
            with self.news:
                for m in map(json.loads, messages):
                    if "id" in m:
                        self.answers[m["id"]] = m
                    else:
                        self.events.append(m)
                self.news.notify_all()

    def do(self, method, session=None, **params):
        """It has long for that, as its first start on a busy computer takes more than half a minute."""
        id = next(self.ids)
        self.writer.write(
            json.dumps(
                {"id": id, "method": method, "params": params, **({"sessionId": session} if session else {})}
            ).encode()
            + b"\0"
        )
        with self.news:
            assert self.news.wait_for(lambda: id in self.answers, 120), f"no answer to {method}"
            m = self.answers.pop(id)
        assert "error" not in m, (method, m)
        return m["result"]

    def close(self):
        self.do("Browser.close")
        self.process.wait(20)


class Page:
    """A tab with a <lane-chat>. In the code for js(), `chat` is that element and $(selector), $$(selector) look inside it."""

    def __init__(self, browser, url, width=1000, height=760, there="chat && $('textarea')"):
        self.browser = browser
        context = browser.do("Target.createBrowserContext")[
            "browserContextId"
        ]  # with its own cookies and storage
        target = browser.do("Target.createTarget", url="about:blank", browserContextId=context)["targetId"]
        self.session = browser.do("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        for domain in ("Page", "Runtime", "Log"):
            self.do(f"{domain}.enable")
        self.size(width, height)
        self.go(url, there)

    def do(self, method, **params):
        return self.browser.do(method, self.session, **params)

    def go(self, url, there="chat && $('textarea')"):
        self.do("Page.navigate", url=url)
        self.until(there)

    def size(self, width, height, phone=False):
        self.do(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1.5,
            mobile=phone,
        )
        self.do("Emulation.setTouchEmulationEnabled", enabled=phone)

    def dark(self, yes=True):
        self.do(
            "Emulation.setEmulatedMedia",
            features=[{"name": "prefers-color-scheme", "value": "dark" if yes else "light"}],
        )

    def js(self, code):
        code = (
            "(async () => { const chat = document.querySelector('lane-chat'), $ = (s) => chat.shadowRoot.querySelector(s), $$ = (s) => [...chat.shadowRoot.querySelectorAll(s)]; return "
            + code
            + " })()"
        )
        r = self.do("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in r, json.dumps(r["exceptionDetails"])[:1000]
        return r["result"].get("value")

    def until(self, code, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.js(f"!!({code})"):
                    return
            except AssertionError:  # the page is not there yet
                pass
            time.sleep(0.05)
        raise AssertionError(
            f"not within {timeout} s: {code}\n{self.js('(chat ? $(`.frame`) : document.body).innerText')}"
        )

    def key(self, key, code=0, text=None):
        for kind in ("keyDown", "keyUp"):
            self.do(
                "Input.dispatchKeyEvent",
                type=kind,
                key=key,
                windowsVirtualKeyCode=code,
                **({"text": text} if text and kind == "keyDown" else {}),
            )

    def write(self, text, into="textarea"):
        self.js(f"$({into!r}).focus()")
        self.do("Input.insertText", text=text)
        self.key("Enter", 13, "\r")

    def picture(self, path):
        with open(path, "wb") as f:
            f.write(base64.b64decode(self.do("Page.captureScreenshot", format="png")["data"]))

    def problems(self):
        bad = lambda e: (
            e["method"] == "Runtime.exceptionThrown"
            or e["method"] == "Log.entryAdded"
            and e["params"]["entry"]["level"] == "error"
            or e["method"] == "Runtime.consoleAPICalled"
            and e["params"]["type"] in ("error", "warning")
        )
        return [
            json.dumps(e["params"])[:500]
            for e in self.browser.events
            if e.get("sessionId") == self.session and bad(e)
        ]
