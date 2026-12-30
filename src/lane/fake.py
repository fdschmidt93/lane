"""A made-up model: a provider on this computer that says what you tell it. For tests, plugins and trying the interface; it costs nothing.

    model = Fake({"main": [{"think": "I look.", "ipython": "1 + 1"}, "It is 2."]})
    os.environ["LANE_HOME"] = model.home(folder)  # from now on lane asks only this model
"""
import ast
import contextlib
import http.server
import json
import re
import runpy
import socket
import threading
import time
from itertools import pairwise
from pathlib import Path

from lane.core import past

MODEL = {"id": "m", "reasoning": True, "contextWindow": 200_000, "maxTokens": 8000, "cost": {"input": 1, "output": 10, "cacheRead": 0.1, "cacheWrite": 0}}
OWN = ("say", "think", "finish", "after", "pace", "usage")  # what is not an argument of a call
SIGN = re.compile(r"(> ?|! ?|\? ?|\{|scene\b)", re.M)
NOTES, SHORTENED, CUT = "[This conversation is about to be shortened", "[The conversation so far was shortened", "[your reply was cut off"  # what lane says, see live/


def together(step):
    """The parts of a step, and all that its dicts say."""
    parts = [{"say": s} if isinstance(s, str) else s for s in (step if isinstance(step, list) else [step])]
    return parts, {k: v for s in parts for k, v in s.items()}


def reply(step):
    """What a step is as a message of the model. A step is a text; {"ipython": code} or {"bash": script}, with the arguments of the call beside it;
    or a list of these, which come together. Any of the dicts may also have "think" and "say": what it thinks and says before the call;
    and "finish": "length" if it reaches the output limit, "drop" if the connection breaks in the middle."""
    parts, more = together(step)
    if "message" in more:
        return {"finish": "tool_calls" if more["message"].get("tool_calls") else "stop", "usage": {}} | more
    calls = []
    for s in parts:
        if call := {k: v for k, v in s.items() if k not in OWN}:
            name, given = next(iter(call.items()))
            args = given if isinstance(given, dict) else {"script" if name == "bash" else "code": given}
            calls.append({"id": f"c{time.time_ns()}{len(calls)}", "name": name, "arguments": json.dumps(args | {k: v for k, v in call.items() if k != name})})
    message = {"role": "assistant", "content": "".join(s.get("say", "") for s in parts)}
    if thought := "".join(s.get("think", "") for s in parts):
        message["reasoning_content"] = thought
    return {"message": message | ({"tool_calls": calls} if calls else {}), "finish": more.get("finish") or ("tool_calls" if calls else "stop"), "usage": {}}


def told(text):
    """The steps in a message: `Let me look. ;; > print(1) ;; ! ls ;; ? what it thinks ;; {"status": 429, "text": "slow down"} ;; Done.`
    What is in {…} is a step as Python writes it. ;;; is a ;; that does not end a step, as in code or in a message to another agent.
    A text belongs to the call after it. Before another text, or before an empty step, it ends the turn, and the agent goes on when something wakes it:
    `I wait. ;; ;; > print("woken")`."""
    steps, parts = [], []
    for part in re.split(r"(?<!;);;(?!;)", text):
        part = part.strip().replace(";;;", ";;")
        kind, rest = part[:1], part[1:].strip()
        if kind == "{":
            step = ast.literal_eval(part)
            if "status" in step:  # comes on its own, before what is gathered here
                steps.append(step)
                continue
            parts.append(step)
        elif kind and kind in ">!?":
            parts.append({"ipython": rest} if kind == ">" else {"ipython": f"%%bash\n{rest}"} if kind == "!" else {"think": rest})
        else:
            if parts and isinstance(parts[-1], str):
                steps, parts = [*steps, parts], []
            parts += [part] if part else []
        if kind and kind in ">!{":  # here the model waits for what comes of it
            steps, parts = [*steps, parts], []
    return [*steps, parts] if parts else steps


def fails(step):
    more = {} if callable(step) else together(step)[1]
    return "status" in more or more.get("finish") == "drop"


def own(text):
    """What a message says beside the news of lane, which stand in […] before or after it."""
    text = re.split(r"\n\[(?:agent|message|shell|the user|your) ", text)[0].strip() if text[:1] != "[" else text
    return text if text[:1] != "[" else own((re.search(r"^(> |! |\? |\{|scene ).*", text, re.M | re.S) or [""])[0])


class Fake(http.server.ThreadingHTTPServer):
    """script: {agent: [step, …]}, "*" for all others; an agent without a script does what its message says, see told().

    A step is one as in reply(), or a function of the request that gives one. It may also have "after": seconds until it begins, "pace": letters a
    second, and "usage": the tokens it says it took. {"status": 429, "text": "slow down", "headers": {}} is an error instead of a reply; with 200 a
    reply that is not one. An error or a broken connection comes once; when lane asks again, the next step does.
    `scene NAME` as a message plays NAME.py from one of the folders `scenes`: its `steps` are a script as above, for "main" and the agents it starts.
    Steps in a message and scenes go on, also with what else you write, until a message has steps itself.
    lane's request for notes, before it shortens a conversation, takes a step of `script`, but none of theirs."""
    daemon_threads, request_queue_size = True, 512
    end = "(The script is over.)"  # what it says from then on

    def __init__(self, script=None, pace=240, usage=None, scenes=()):  # 240 letters a second are about 60 tokens: as fast as real models write
        super().__init__(("127.0.0.1", 0), Answer)
        self.script, self.pace, self.usage, self.scenes = script or {}, pace, usage, [*map(Path, scenes)]
        self.requests, self.paths = [], []
        self.failed, self.kept, self.before, self.playing, self.lock = {}, {}, {}, {}, threading.Lock()
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def close(self):
        self.shutdown(), self.server_close()

    def home(self, folder, path="", settings=None, **model):
        """Settings in this folder, for LANE_HOME, with which lane uses this model and no other. Who asks below another path has an own scene."""
        at = {"baseUrl": self.url + path, "api": "openai-completions", "apiKey": "none", "models": [MODEL | model]}
        Path(folder, "models.json").write_text(json.dumps({"providers": {"fake": at}}))
        Path(folder, "settings.json").write_text(json.dumps({"defaultProvider": "fake", "defaultModel": (MODEL | model)["id"], **(settings or {})}))
        return str(folder)

    def text(self, n=-1):
        """All that the model was sent in one request."""
        return json.dumps(self.requests[n]["messages"], ensure_ascii=False)

    # -- what it says next
    def step(self, path, body):
        """The next step of whoever asks. Replace it to decide otherwise."""
        name, messages = who(body), body["messages"]
        if (mine := next((self.script[n] for n in (name, "*") if n in self.script), None)) is not None:
            return mine.pop(0) if mine else self.end
        key, asks = (path, name), plain(messages[-1]).startswith(NOTES)
        left = self.left(key, messages)
        if asks:  # for notes, before it shortens the conversation
            self.kept[key] = left
            return "I go on where I was."
        n = self.failed.get((key, len(left)), 0)  # each error once; lane tries again, and then it goes on
        if left[n:] and fails(left[n]):
            self.failed = {k: v for k, v in self.failed.items() if k[0] != key} | {(key, len(left)): n + 1}
            return left[n]
        self.failed.pop((key, len(left)), None)
        return next((x for x in left if not fails(x)), self.end)

    def left(self, key, messages):
        """The steps that are still to come, from the conversation alone: so it can be stopped, forked and taken back."""
        path, name = key
        scene = self.playing.get(path, {}) if name != "main" else {}
        left = next((scene[n] for n in (name, re.sub(r"-\d+$", "", name), "*") if n in scene), [])  # docs-2: the scene plays again
        for before, m in pairwise(messages):
            text = plain(m)
            if m["role"] == "assistant" or text.startswith(CUT) and before["role"] != "assistant":  # of half a call nothing is kept
                left = left[next((i for i, x in enumerate(left) if not fails(x)), len(left)) + 1 :]
            elif text.startswith(SHORTENED):
                left = self.kept.get(key, [])
            elif m["role"] == "user" and (words := own(text)):
                if play := re.fullmatch(r"scene\b\s*(\S*)", words):
                    self.playing[path] = scene = self.scene(play[1])
                    left = scene["main"]
                elif ";;" in words or SIGN.match(words) or not left:
                    left = told(words)
        return left

    def scene(self, name):
        files = {f.stem: f for folder in self.scenes for f in sorted(folder.glob("*.py"))}
        if name not in files:
            return {"main": [f"Scenes: {', '.join(files) or 'none'}. Write `scene NAME`."]}
        steps = runpy.run_path(str(files[name])).get("steps")
        if not isinstance(steps, (list, dict)) or isinstance(steps, dict) and "main" not in steps:
            raise ValueError(f"{files[name].name} needs steps = [step, …] or steps = {{'main': [step, …], AGENT: …}}")
        return steps if isinstance(steps, dict) else {"main": steps}

    def counted(self, path, body, message):
        """The tokens of a request as a provider would count them: what it has seen before comes from the cache."""
        sent = json.dumps([body.get("tools"), body["messages"]])
        with self.lock:
            olds = self.before.setdefault(path, {})
            same = max((shared(sent, old) for old in olds.values()), default=0)
            olds[who(body)] = sent
        out = json.dumps(message)
        return {"prompt_tokens": len(sent) // 4, "completion_tokens": len(out) // 4, "prompt_tokens_details": {"cached_tokens": same // 4 // 128 * 128}}


def plain(message):
    c = message["content"] or ""
    return c if isinstance(c, str) else "".join(x.get("text", "") for x in c)


def who(body):
    return (re.search(r"^You are ([\w-]+), an agent", plain(body["messages"][0]), re.M) or "**")[1]  # another harness: "*"


def shared(a, b):
    """How many letters two texts have in common at the beginning."""
    low, high = 0, min(len(a), len(b))
    while low < high:
        mid = (low + high + 1) // 2
        low, high = (mid, high) if a[:mid] == b[:mid] else (low, mid - 1)
    return low


class Answer(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        fake, body = self.server, json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        fake.requests.append(body), fake.paths.append(self.path)
        try:
            step = fake.step(self.path, body)
            step = step(body) if callable(step) else step
            more = together(step)[1]
            code = int(more.get("status", 200))
            out = None if "status" in more else reply(step)
        except Exception as e:
            code, more, out = 400, {"status": 400, "text": f"the script of the made-up model failed: {type(e).__name__}: {e}"}, None
        time.sleep(more.get("after", 0))
        with contextlib.suppress(OSError):  # whoever asked has gone
            self.send_response(code)
            for k, v in more.get("headers", {} if "status" in more else {"Content-Type": "text/event-stream"}).items():
                self.send_header(k, v)
            self.end_headers()
            if out:
                self.stream(out, more.get("pace", fake.pace), more.get("usage") or fake.usage or fake.counted(self.path, body, out["message"]))
            else:
                self.wfile.write(more.get("text", "").encode())

    def stream(self, out, pace, usage):
        message, finish = out["message"], out["finish"]
        size = max(5, int(pace / 30)) if pace else 1 << 30  # not much more often than a screen is drawn
        pieces = [{field: message[field][i : i + size]} for field in ("reasoning_content", "content") for i in range(0, len(message.get(field, "")), size)]
        for i, c in enumerate(message.get("tool_calls", [])):
            pieces.append({"tool_calls": [{"index": i, "id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": ""}}]})
            pieces += [{"tool_calls": [{"index": i, "function": {"arguments": c["arguments"][k : k + size]}}]} for k in range(0, len(c["arguments"]), size)]
        for p in pieces if finish != "drop" else pieces[: max(1, len(pieces) // 2)]:
            self.event({"choices": [{"index": 0, "delta": p}]})
            time.sleep(size / pace if pace else 0)
        if finish == "drop":
            return self.connection.shutdown(socket.SHUT_RDWR)
        self.event({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}), self.event({"choices": [], "usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")

    def event(self, data):
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()


def replay(folder):
    """The conversations in a .lane/s folder as a script: {agent: its replies}. The calls run again, so what they give may differ."""
    out = {}
    for f in Path(folder).glob("*/messages.jsonl"):
        said = [m for m in past.rows(f.open(encoding="utf-8", errors="replace")) if m.get("role") == "assistant"]
        out[f.parent.name] = [{"message": {k: v for k, v in m.items() if k in ("role", "content", "reasoning_content", "tool_calls")}} for m in said]
    return out
