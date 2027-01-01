"""A made-up model: a provider on this computer that says what you tell it. For tests, plugins and trying the interface; it costs nothing.

model = Fake({"*": [{"think": "I look.", "ipython": "1 + 1"}, "It is 2."]})
os.environ["LANE_HOME"] = model.home(folder)  # from now on lane asks only this model; plugins to try go into plugins/ and ui/ there
assert lane.run("What is 1 + 1?", project) == "It is 2."
"""

from __future__ import annotations

import ast
import contextlib
import http.server
import json
import os
import re
import runpy
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping, MutableSequence
from itertools import pairwise
from pathlib import Path
from typing import Any

from lane.core import past
from lane.core.conversations import Conversations
from lane.core.wire import ChatMessage

Step = str | dict[str, Any] | list[Any]  # of a script, see reply()
# what stands in a script: a step, or what makes one of the request
Entry = Step | Callable[[dict[str, Any]], Step]

MODEL = {
    "id": "m",
    "reasoning": True,
    "contextWindow": 200_000,
    "maxTokens": 8000,
    "cost": {"input": 1, "output": 10, "cacheRead": 0.1, "cacheWrite": 0},
}
HOW = ("think", "after", "pace", "usage")  # what is no step by itself
OWN = ("say", "finish", *HOW)  # what is not an argument of a call
SIGN = re.compile(r"(> ?|! ?|\? ?|\{|scene\b)", re.M)
NEWS = re.compile(
    r"\n\[(?:agent|message|shell|function|cell|the user|your|live:|show:|plugin|not loaded,|some earlier|values that) "
)
BEGIN = re.compile(
    r"^(?:[>!?] |\{ *['\"](?:say|think|after|ipython|bash|status)\b|scene \S+$)", re.M
)  # among the output of a command
NOTES, SHORTENED, CUT = (
    "[This conversation is about to be shortened",
    "[The conversation so far was shortened",
    "[your reply was cut off",
)
BACK = "[the user goes on from this place"  # what lane says, see live/


def together(step: Step) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The parts of a step, and all that its dicts say."""
    parts = [{"say": s} if isinstance(s, str) else s for s in (step if isinstance(step, list) else [step])]
    return parts, {k: v for s in parts for k, v in s.items()}


def reply(step: Step) -> dict[str, Any]:
    """What a step is as a message of the model. A step is a text; {"ipython": code} or {"bash": script}, with the arguments of the call beside it;
    or a list of these, which come together. Any of the dicts may also have "think" and "say": what it thinks and says before the call;
    and "finish": "length" if it reaches the output limit, "drop" if the connection breaks in the middle."""
    parts, more = together(step)
    if "message" in more:
        return {"finish": "tool_calls" if more["message"].get("tool_calls") else "stop", "usage": {}} | more
    calls: list[dict[str, str]] = []
    for s in parts:
        if call := {k: v for k, v in s.items() if k not in OWN}:
            name, given = next(iter(call.items()))
            args = given if isinstance(given, dict) else {"script" if name == "bash" else "code": given}
            calls.append(
                {
                    "id": f"c{time.time_ns()}{len(calls)}",
                    "name": name,
                    "arguments": json.dumps(args | {k: v for k, v in call.items() if k != name}),
                }
            )
    message = {"role": "assistant", "content": "".join(s.get("say", "") for s in parts)}
    if thought := "".join(s.get("think", "") for s in parts):
        message["reasoning_content"] = thought
    return {
        "message": message | ({"tool_calls": calls} if calls else {}),
        "finish": more.get("finish") or ("tool_calls" if calls else "stop"),
        "usage": {},
    }


def told(text: str) -> list[Entry]:
    """The steps in a message: `Let me look. ;; > print(1) ;; ! ls ;; ? what it thinks ;; {"status": 429, "text": "slow down"} ;; Done.`
    What is in {…} is a step as Python writes it; {"after": 2} alone belongs to the next one. ;;; is a ;; that does not end a step, as in
    code or in a message to another agent.
    A text belongs to the call after it. Before another text, or before an empty step, it ends the turn, and the agent goes on when something wakes it:
    `I wait. ;; ;; > print("woken")`."""
    steps: list[Entry] = []
    parts: list[Any] = []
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
            parts.append(
                {"ipython": rest}
                if kind == ">"
                else {"ipython": f"%%bash\n{rest}"}
                if kind == "!"
                else {"think": rest}
            )
        else:
            if n := next((i for i, x in enumerate(parts, 1) if isinstance(x, str)), 0):
                steps, parts = [*steps, parts[:n]], parts[n:]
            parts += [part] if part else []
        if (
            kind and kind in ">!" or kind == "{" and step.keys() - {*HOW}
        ):  # here the model waits for what comes of it
            steps, parts = [*steps, parts], []
    return [*steps, parts] if parts else steps


def fails(step: Entry) -> bool:
    """Does nothing of it stay in the conversation? So it is with an error, a broken connection, and a step that is empty or only thinks."""
    if callable(step):
        return False
    if "status" in together(step)[1]:
        return True
    r = reply(step)
    return (
        r["finish"] == "drop"
        or not r["message"].get("content")
        and (r["finish"] == "length" or not r["message"].get("tool_calls"))
    )


def tried_again(step: Entry) -> bool:
    """Does lane send the same request again after it?"""
    more = {} if callable(step) else together(step)[1]
    return (
        more.get("finish") == "drop" or more.get("status") in (408, 409, 429) or more.get("status", 0) >= 500
    )


def after(left: list[Entry], m: ChatMessage) -> list[Entry]:
    """What is left after the reply m. The errors before it have come, too; if m is all that lane got of a broken one, the good step is still to come."""
    n = next((i for i, x in enumerate(left) if not fails(x)), len(left))
    broken = [] if m.get("tool_calls") else [plain(reply(x)["message"]) for x in left[:n]]  # ty: ignore[invalid-argument-type]
    return left[n + (not any(x != plain(m) and x.startswith(plain(m)) for x in broken)) :]


def whole(messages: list[ChatMessage], log: Path | None = None) -> list[ChatMessage]:
    """The messages, with those that lane has shortened away, which are in the log of that conversation."""
    at = next(
        (i for i, m in enumerate(messages) if m["role"] == "user" and plain(m).startswith(SHORTENED)), None
    )
    if at is None:
        return messages
    digest, before = plain(messages[at]), []
    with contextlib.suppress(OSError, TypeError):
        root = re.search(r"^You are .* working in (.*) with Python", plain(messages[0]), re.M)[1]
        log = log or Conversations(Path(root, ".lane/s")).path(str(past.name_in(messages))) / "messages.jsonl"
        for m in past.read(log):
            stay = next(
                (
                    len(m["reset"]) - i
                    for i, x in enumerate(m.get("reset", ()), 1)
                    if x.get("content") == digest
                ),
                None,
            )
            if stay is not None:  # so many of the last ones stand after the digest, too
                return whole(before[: len(before) - stay], log) + messages[at + 1 :]
            if "reset" in m:
                before = [*m["reset"]]
            elif "role" in m:
                before.append(m)
    return messages[at + 1 :]


def mistake(e: BaseException) -> dict[str, Any]:
    """What the model says to a mistake in a script. It is a step, so it comes once, and the conversation can go on."""
    return {"status": 400, "text": f"the script of the made-up model failed: {type(e).__name__}: {e}"}


def own(text: str) -> str:
    """What a message says beside the news of lane, which stand in […] before or after it."""
    if text[:1] != "[":  # of several messages that came together the last one with steps counts
        return re.split(rf"(?<!;)\n(?={BEGIN.pattern})", NEWS.split(text)[0], flags=re.M)[-1].strip()
    # nothing parts them from what a command has printed: they begin with the first line that has a ;;, or are the last that begins as a step does
    begins = [m.start() for m in re.finditer(r"^[^\n]*;;", text, re.M)][:1] or [
        m.start() for m in BEGIN.finditer(text)
    ]
    return own(text[begins[-1] :]) if begins else ""


class Fake(http.server.ThreadingHTTPServer):
    """script: {agent: [step, …]}, "*" for all others, who take from one list; an agent without a script does what its message says, see told().
    The agent of a window is "main", those of lane.run() are "run", "run-2", …

    A step is one as in reply(), or a function of the request that gives one. It may also have "after": seconds until it begins, "pace": letters a
    second, and "usage": the tokens it says it took. {"status": 429, "text": "slow down", "headers": {}} is an error instead of a reply; with 200 a
    reply that is not one; with 400 and "prompt is too long" lane shortens the conversation. An error or a broken connection comes once;
    when lane asks again, the next step does.
    `scene NAME` as a message plays NAME.py from one of the folders `scenes`: its `steps` are a script as above, for "main" and the agents it starts.
    Steps in a message and scenes go on, also with what else you write, until a message has steps itself.
    lane's request for notes, before it shortens a conversation, takes no step."""

    daemon_threads, request_queue_size = True, 512
    end = "(The script is over.)"  # what it says from then on

    def __init__(
        self,
        script: dict[str, list[Any]] | None = None,
        pace: float | None = 240,
        usage: dict[str, Any] | None = None,
        scenes: Iterable[Path | str] = (),
    ) -> None:  # 240 letters a second are about 60 tokens: as fast as real models write
        super().__init__(("127.0.0.1", 0), Answer)
        self.script, self.pace, self.usage, self.scenes = script or {}, pace, usage, [*map(Path, scenes)]
        self.requests: MutableSequence[dict[str, Any]] = []
        self.paths: MutableSequence[str] = []
        # {place: (how many have come there, what was sent last)}
        self.come: dict[tuple[Any, ...], tuple[int, int | None]] = {}
        self.before: dict[str, dict[str, str]] = {}  # {path: {agent: what it sent last}}
        self.begun: dict[tuple[str, str, int, str], dict[str, list[Any]]] = {}  # the scenes as they began
        self.playing: dict[tuple[str, str], dict[str, list[Any]]] = {}  # {(path, agent): its scene}
        self.lock = threading.Lock()
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.shutdown(), self.server_close()

    def home(
        self, folder: Path | str, path: str = "", settings: Mapping[str, Any] | None = None, **model: Any
    ) -> str:
        """Settings in this folder, for LANE_HOME, with which lane uses this model and no other. Who asks below another path has an own scene."""
        at = {
            "baseUrl": self.url + path,
            "api": "openai-completions",
            "apiKey": "none",
            "models": [MODEL | model],
        }
        Path(folder, "models.json").write_text(json.dumps({"providers": {"fake": at}}))
        Path(folder, "settings.json").write_text(
            json.dumps({"defaultProvider": "fake", "defaultModel": (MODEL | model)["id"], **(settings or {})})
        )
        return str(folder)

    def text(self, n: int = -1) -> str:
        """All that the model was sent in one request."""
        return json.dumps(self.requests[n]["messages"], ensure_ascii=False)

    # -- what it says next
    def step(self, path: str, body: dict[str, Any]) -> Entry:
        """The next step of whoever asks. Replace it to decide otherwise."""
        messages, name = body["messages"], who(body)
        notes = "I go on where I was." if plain(messages[-1]).startswith(NOTES) else None
        if (mine := next((self.script[n] for n in (name, "*") if n in self.script), None)) is not None:
            return notes or (mine.pop(0) if mine else self.end)
        if notes:
            return notes
        began, left = self.left(path, name, whole(messages), plain(messages[0]))
        folder = re.findall(r"^You are .* working in (.*) with Python", plain(messages[0]), re.M)
        place = path, name, *folder, began, len(left)
        sent = hash(tuple(plain(m) for m in messages[1:]))
        n, last = self.come.get(
            place, (0, None)
        )  # so many have come here of which nothing stays: each comes once, then the next
        if (
            last == sent
        ):  # the same again, though lane had no reason: another conversation that begins like this one
            n = 0
        self.come[place] = n + fails(left[n]), None if tried_again(left[n]) else sent
        return left[n]

    def left(self, path: str, name: str, messages: list[ChatMessage], system: str) -> tuple[int, list[Entry]]:
        """(what was said until the script began or the user went back, the steps still to come and what follows them), from the
        conversation: so it can be stopped, forked, shortened and taken back."""
        left: list[Entry] = []
        began, words, scene = 0, "", None
        if parent := re.search(r"^You are .* The agent '([\w-]+)' has started you", system, re.M):
            if (path, name) not in self.playing or len(
                messages
            ) == 2:  # it begins, in the scene of the one that has started it
                self.playing[path, name] = self.playing.get((path, parent[1]), {})
            scene = self.playing[path, name]
            left = next(
                (scene[n] for n in (name, re.sub(r"-\d+$", "", name), "*") if n in scene), []
            )  # docs-2: the scene plays again
        for i, m in enumerate(messages, 1):
            if m["role"] == "assistant" and (
                plain(m) or m.get("tool_calls")
            ):  # what it only thinks is in the file, but in no request
                left, words = after(left, m), ""
            elif m["role"] == "user" and plain(m).startswith(BACK):
                began = i
            elif m["role"] == "user" and (new := own(plain(m))):
                play = re.fullmatch(r"scene\b\s*(\S*)", new)
                if not play and ";;" not in new and not SIGN.match(new):
                    words = new
                    continue
                began, words = i, ""
                try:
                    if play:
                        since, key = messages[i:], (path, name, i, play[1])
                        if key not in self.begun or all(
                            m["role"] != "assistant" for m in since
                        ):  # a scene that changes is for those who begin it then
                            self.begun[key] = self.scene(play[1])
                        scene = self.begun[key]
                    left = scene["main"] if play else told(new)
                    list(map(fails, left))  # what is no step is told at once
                except (Exception, SystemExit) as e:
                    left = [mistake(e)]
        if scene:  # only now: another agent may begin just as earlier scenes are gone through here
            self.playing[path, name] = scene
        return hash(tuple(plain(m) for m in messages[:began] if m["role"] == "user")), [
            *left,
            words or self.end,
        ]

    def scene(self, name: str) -> dict[str, list[Any]]:
        files = {f.stem: f for folder in self.scenes for f in sorted(folder.glob("*.py"))}
        if name not in files:
            return {"main": [f"Scenes: {', '.join(files) or 'none'}. Write `scene NAME`."]}
        steps = runpy.run_path(str(files[name])).get("steps")
        steps = {"main": steps} if isinstance(steps, list) else steps
        if (
            not isinstance(steps, dict)
            or "main" not in steps
            or not all(isinstance(x, list) for x in steps.values())
        ):
            raise ValueError(
                f"{files[name].name} needs steps = [step, …] or steps = {{'main': [step, …], AGENT: [step, …]}}"
            )
        return steps

    def counted(self, path: str, body: dict[str, Any], message: ChatMessage) -> dict[str, Any]:
        """The tokens of a request as a provider would count them: what it has seen before comes from the cache."""
        sent = json.dumps([body.get("tools"), body["messages"]])
        with self.lock:
            olds = self.before.setdefault(path, {})
            same = max((len(os.path.commonprefix([sent, old])) for old in olds.values()), default=0)
            olds[who(body)] = sent
        out = json.dumps(message)
        return {
            "prompt_tokens": len(sent) // 4,
            "completion_tokens": len(out) // 4,
            "prompt_tokens_details": {"cached_tokens": same // 4 // 128 * 128},
        }


def plain(message: ChatMessage) -> str:
    c = message["content"] or ""
    return c if isinstance(c, str) else "".join(x.get("text", "") for x in c)


def who(body: dict[str, Any]) -> str:
    """The name of an agent; a copy is told its own after what it has copied. Another harness: "**"."""
    copy = [
        m[1] for x in body["messages"] if (m := re.match(r"\[You are now ([\w-]+), a copy of ", plain(x)))
    ]
    return (
        copy[-1]
        if copy
        else (re.search(r"^You are ([\w-]+), an agent", plain(body["messages"][0]), re.M) or "**")[1]
    )


def refused(messages: list[ChatMessage]) -> str | None:
    """Why every real provider would refuse this conversation, or None."""
    calls: list[Any] = []
    end: ChatMessage = {"role": "end"}
    for m in [*messages, end]:
        if m["role"] == "tool" and m["tool_call_id"] in calls:
            calls.remove(m["tool_call_id"])
        elif m["role"] == "tool" or calls:
            return f"a call without its result, or a result without its call, before: {str(m)[:200]}"
        elif (
            m["role"] == "assistant"
            and not (calls := [c["id"] for c in m.get("tool_calls") or []])
            and not plain(m)
        ):
            return "a message of the assistant with neither text nor calls"


class Answer(http.server.BaseHTTPRequestHandler):
    server: Fake  # ty: ignore[incompatible-mutable-override]

    def log_message(self, *a: object) -> None:  # ty: ignore[incompatible-method-override]
        pass

    def do_POST(self) -> None:
        fake = self.server
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.requests.append(body), fake.paths.append(self.path)
            step: Any = (
                {"status": 400, "text": why}
                if (why := refused(body["messages"]))
                else fake.step(self.path, body)
            )
            step = step(body) if callable(step) else step
            more = together(step)[1]
            if "status" in more:
                code, headers, pieces, pause, end = (
                    int(more["status"]),
                    dict(more.get("headers", {})),
                    [],
                    0,
                    more.get("text", "").encode(),
                )
            else:
                out = reply(step)
                usage: dict[str, dict | int] = dict(
                    more.get("usage") or fake.usage or fake.counted(self.path, body, out["message"])
                )
                code, headers, (pieces, pause, end) = (
                    200,
                    {"Content-Type": "text/event-stream"},
                    stream(out, more.get("pace", fake.pace), usage),
                )
            time.sleep(more.get("after", 0))
        except (Exception, SystemExit) as e:
            code, headers, pieces, end = 400, {}, [], mistake(e)["text"].encode()
        with contextlib.suppress(OSError):  # whoever asked has gone
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            for p in pieces:
                self.wfile.write(p)
                time.sleep(pause)
            self.wfile.write(end) if end is not None else self.connection.shutdown(socket.SHUT_RDWR)


def stream(
    out: dict[str, Any], pace: float | None, usage: dict[str, Any]
) -> tuple[list[bytes], float, bytes | None]:
    """A reply as it is sent: its pieces, the seconds after each, and the end, or None if the connection breaks."""
    message, finish = out["message"], out["finish"]
    size = (
        1 if finish == "drop" else max(5, int(pace / 30)) if pace else 1 << 30
    )  # not much more often than a screen is drawn
    pieces = [
        {field: message[field][i : i + size]}
        for field in ("reasoning_content", "content")
        for i in range(0, len(message.get(field) or ""), size)
    ]
    for i, c in enumerate(message.get("tool_calls", [])):
        pieces.append(
            {
                "tool_calls": [
                    {
                        "index": i,
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": ""},
                    }
                ]
            }
        )
        pieces += [
            {"tool_calls": [{"index": i, "function": {"arguments": c["arguments"][k : k + size]}}]}
            for k in range(0, len(c["arguments"]), size)
        ]
    pieces = [event({"choices": [{"index": 0, "delta": p}]}) for p in pieces]
    pause = size / pace if pace else 0
    if finish == "drop":
        return pieces[: max(1, len(pieces) // 2)], pause, None
    return (
        pieces,
        pause,
        event({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        + event({"choices": [], "usage": usage})
        + b"data: [DONE]\n\n",
    )


def event(data: Mapping[str, Any]) -> bytes:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode(errors="replace")


def replay(folder: Path | str) -> dict[str, list[Any]]:
    """The conversations in a .lane/s folder as a script: {agent: its replies}. The calls run again, so what they give may differ."""
    out: dict[str, list[Any]] = {}
    for d, name in Conversations(Path(folder)).names().items():
        f = Path(folder, d, "messages.jsonl")
        its = next(past.read(f.with_name("state.json")), {}).get("ids")  # what its blocks begin with
        rows, said = [*past.read(f), {}], out.setdefault(name, [])
        for m, then in pairwise(rows):
            if m.get("role") == "assistant" and all(
                b.rsplit("-", 2)[0] == (its or d) for b in m.get("blocks") or []
            ):  # a copy has those of its original, too
                step = {
                    "message": {
                        k: v
                        for k, v in m.items()
                        if k in ("role", "content", "reasoning_content", "tool_calls")
                    }
                }
                said.append(step | ({"finish": "length"} if str(then.get("content")).startswith(CUT) else {}))
    return out
