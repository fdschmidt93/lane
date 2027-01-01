"""Agents inside a Python program.

    reply = lane.run("Which tests are slow, and why?", cwd="path/to/project")

    with lane.open("path/to/project", tools=[lookup], sandbox="readonly") as a:
        for piece in a.stream("Why did order 1234 fail?"):
            print(piece, end="")
        print(a.ask("How many such orders are there?", returns=int).data)

arun and aopen are the same for async code. connect() is what the web layer and the command line build on.

A lane that already runs in the project is used, so its cap and settings hold and you can watch in its interface. As soon as
you ask for settings of your own (sandbox, or any other from settings.json) you get a private lane beside it.
Either way the agents belong to this process and end with it.

For many at once, such as a batch or a benchmark, call arun() or aopen() from one program: agents with the same settings and the
same folder, or the same `home`, share one lane and much of their memory. Each has a process, an interpreter and a conversation of
its own, and knows nothing of the others. maxAgents, here or in the settings, says how many calls of arun() work at once, and the others wait;
the timeout begins when it is their turn. spendingCap holds for all of them together.

    await asyncio.gather(*(lane.arun(task, cwd=folder, home="runs", maxAgents=64) for task, folder in jobs), return_exceptions=True)
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import enum
import functools
import inspect
import itertools
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import typing
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from .client import ENDED, Client, find
from .core import config
from .core.wire import BlockInfo, Request, SessionInfo

if TYPE_CHECKING:
    from typing import Self

    import jsonschema

log = logging.getLogger("lane")
LARGEST = 2**25  # bytes of one answer of a host function


class Failed(Exception):
    """The agent did not do it. `.reply` is what there is so far (None if it never started); `.kind` is one of
    start, model, cap, timeout, stopped, answer (does not fit `returns`), failed, or the kind of a provider's error."""

    def __init__(self, reason: str, reply: Reply | None = None, kind: str = "failed") -> None:
        super().__init__(reason)
        self.reply, self.kind = reply, kind


class TimedOut(Failed, TimeoutError):
    """It took too long. The agent was stopped."""


class Reply(str):
    """The answer. If the agent answers again, as when a job of its own has ended meanwhile, that comes below it, after an empty line.
    `.data` is the checked value with returns=; `.cost` in dollars, `.tokens` {"input", "cached", "written", "output"} and
    `.blocks` are those of this question, subagents included; `.session` continues the conversation: open(…, session=…)."""

    data: Any = None
    blocks: Sequence[BlockInfo]
    cost: float
    tokens: dict[str, float] | None
    session: str | None

    def __new__(
        cls,
        text: str = "",
        blocks: Sequence[BlockInfo] = (),
        cost: float = 0.0,
        tokens: dict[str, float] | None = None,
        session: str | None = None,
    ) -> Self:  # defaults: copy and pickle call it with the text only
        self = super().__new__(cls, text)
        self.blocks, self.cost, self.tokens, self.session = blocks, cost, tokens, session
        return self


# -- a lane for this process ---------------------------------------------------------------------------------------


def checked(cwd: Path | str, settings: Mapping[str, Any]) -> tuple[Path, dict[str, Any]]:
    """(folder, settings) after a look at what can be wrong with them."""
    root, settings = Path(cwd).resolve(), {k: v for k, v in settings.items() if v is not None}
    if not root.is_dir():
        raise NotADirectoryError(f"no folder {root}")
    if unknown := settings.keys() - config.DEFAULTS.keys():
        raise TypeError(f"lane has no setting {', '.join(sorted(unknown))}")
    settings = {k: list(v) if isinstance(v, tuple) else v for k, v in settings.items()}
    settings, wrong = config.checked("lane", settings)
    if wrong:
        raise ValueError(wrong[0].removesuffix("; it is not used"))
    return root, settings


def numbers(**given: float | None) -> None:
    for k, v in given.items():
        if v is not None and (isinstance(v, bool) or not isinstance(v, int | float)):
            raise TypeError(f"{k} is a number, not {v!r}")


class _Lane:
    """A lane that this program has started, for all who want the same folder and settings."""

    all: dict[tuple[int, Path, str], _Lane] = {}
    guard = threading.Lock()
    key: tuple[int, Path, str]
    users: int
    started: concurrent.futures.Future[tuple[subprocess.Popen[bytes], str]]

    @classmethod
    def join(cls, root: Path, settings: dict[str, Any]) -> _Lane:
        key = os.getpid(), root, json.dumps(settings, sort_keys=True, default=str)
        with cls.guard:
            self = cls.all.get(key)
            if (
                not self
                or self.started.done()
                and (self.started.exception() or self.started.result()[0].poll() is not None)
            ):
                self = cls.all[key] = cls()
                self.key, self.users, self.started = key, 0, concurrent.futures.Future()
                threading.Thread(target=self._start, args=(root, settings), daemon=True).start()
            self.users += 1
            return self

    def _start(self, *args: Any) -> None:
        try:
            self.started.set_result(_start(*args))
        except BaseException as e:
            self.started.set_exception(e)

    def leave(self) -> bool:
        """Was that the last one? Then it has to end."""
        with self.guard:
            self.users -= 1
            if not self.users and self.all.get(self.key) is self:
                del self.all[self.key]
            return not self.users


class _Turns:
    """So many at once, and the others wait in order: calls of one program with the same settings, whatever loop or thread they are in."""

    all: dict[tuple[int, Path, str], list] = {}
    guard = threading.Lock()

    def __init__(self, cwd: Path | str, settings: dict[str, Any]) -> None:
        root, settings = checked(cwd, settings)
        self.key = (os.getpid(), root, json.dumps(settings, sort_keys=True, default=str))
        self.most = config.load(root, settings)[0]["maxAgents"]

    async def __aenter__(self) -> None:
        if self.most is None:
            return
        with self.guard:
            # [so many are at work, who waits]
            self.at = self.all.setdefault(self.key, [0, collections.deque()])
            if self.at[0] < self.most:
                self.at[0] += 1
                return
            self.at[1].append(turn := concurrent.futures.Future())
        try:
            await asyncio.wrap_future(turn)
        except BaseException:
            if not turn.cancelled() and turn.done():  # it was our turn just now
                await self.__aexit__()
            raise

    async def __aexit__(self, *exc: object) -> None:
        if self.most is None:
            return
        with self.guard:
            while self.at[1]:
                if (turn := self.at[1].popleft()).set_running_or_notify_cancel():
                    return turn.set_result(None)
            self.at[0] -= 1
            if not self.at[0]:
                self.all.pop(self.key, None)


@functools.cache
def _once(root: Path, note: str) -> None:
    """What is not used in a project: a program has no screen for it, and may start very many agents there."""
    log.warning("lane: %s", note)


async def connect(cwd: Path | str = ".", **settings: object) -> tuple[Client, Callable[[], Awaitable[None]]]:
    """(client, close) for the project in `cwd`. `settings` as in settings.json; model and thinking of one conversation are
    better given with `new`. Make sessions with `client.ask("new", name=…, own=True, …)`, see docs/internals.md."""
    root, settings = checked(cwd, settings)
    socket = None if settings else find(root)
    with contextlib.suppress(ValueError):  # then lane does not start, and says why
        for note in config.load(root, settings, asks=bool(socket))[1]:
            _once(root, note)
    if socket:
        with contextlib.suppress(OSError):  # it ends just now
            client = await Client.open(socket, "embed")
            return client, client.close
    mine = _Lane.join(root, settings)
    try:
        process, socket = await asyncio.shield(asyncio.wrap_future(mine.started))
        client = await Client.open(socket, "embed")
    except BaseException:
        if mine.leave():
            mine.started.add_done_callback(lambda f: f.exception() or f.result()[0].terminate())
        raise

    async def close() -> None:
        if not mine.leave():
            return await client.close()
        with contextlib.suppress(OSError):
            client.send("quit")
        try:
            late = time.monotonic() + 15
            while process.poll() is None:  # not in a thread: when a program ends, there are no new ones
                if time.monotonic() > late:
                    process.kill()
                await asyncio.sleep(0.02)
        finally:
            await client.close()

    return client, close


def _start(root: Path, settings: dict[str, Any]) -> tuple[subprocess.Popen[bytes], str]:
    # not `-m`: that would import from the project's folder, and what is there is not trusted
    code = f"import sys; sys.path.append({str(Path(__file__).parent.parent)!r})\nimport asyncio\nfrom lane.core.supervisor import embedded\nasyncio.run(embedded())"
    with tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            [sys.executable, "-P", "-c", code],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            start_new_session=True,
        )
        with contextlib.suppress(BrokenPipeError), process.stdin as f:  # ty: ignore[invalid-context-manager]
            f.write(json.dumps({"root": str(root), "given": settings, "host": os.getpid()}).encode() + b"\n")
        with process.stdout as f:  # ty: ignore[invalid-context-manager]
            socket = f.readline().decode().strip()
        if not socket:
            process.wait()
            err.seek(0)
            last = err.read().decode(errors="replace").strip().splitlines()[-1:] or [
                f"exit {process.returncode}"
            ]
            raise Failed(
                "lane does not start: " + re.sub(r"^[\w.]*(Error|Exception): ", "", last[0]), kind="start"
            )
    return process, socket


# -- values and functions --------------------------------------------------------------------------------------------


def checker(returns: object) -> tuple[dict[str, Any], Callable[[str], Any]]:
    """(JSON schema, check) for a type or a schema: check(text) gives the value in an answer or raises ValueError."""
    if isinstance(returns, dict):
        from jsonschema.exceptions import SchemaError, best_match
        from jsonschema.validators import validator_for
        from referencing import Registry
        from referencing.exceptions import Unresolvable

        kind = validator_for(returns)
        try:
            kind.check_schema(returns)
        except SchemaError as e:
            raise ValueError(f"not a valid JSON schema: {e.message}") from None
        # which fetches nothing from the network
        validator = kind(returns, registry=Registry())
        schema = returns
        try:
            _follow(returns, validator)
        except Unresolvable as e:
            raise ValueError(f"not a valid JSON schema: there is no {e.ref}") from None
        except RecursionError:
            raise ValueError("not a valid JSON schema: a $ref leads back to itself") from None

        def value(text: str) -> Any:
            data = json.loads(text)
            json.dumps(data, allow_nan=False)  # Python would take NaN and Infinity, which are no JSON
            if e := best_match(validator.iter_errors(data)):
                said = e.message  # with the whole value in it
                raise ValueError(
                    f"at {e.json_path}: {said if len(said) < 500 else f'{said[:200]} … {said[-200:]}'}"
                )
            return data
    else:
        from pydantic import TypeAdapter

        adapter = TypeAdapter(returns)
        schema, value = adapter.json_schema(), adapter.validate_json

    def check(text: str) -> Any:
        problem: ValueError | OverflowError | RecursionError | None = None
        for part in _json(text):
            try:
                return value(part)
            except (
                ValueError,
                OverflowError,
                RecursionError,
            ) as e:  # pydantic's and json's errors are ValueErrors too
                problem = e if problem is None or _is_json(part) else problem
        if schema == {"type": "string"}:
            return text
        raise ValueError(_say(problem))

    return schema, check


UNFIT = "Your answer does not fit the schema: {}\nSend the corrected JSON and nothing else."


def last_that_fits(check: Callable[[str], Any], answers: Sequence[str], whole: str | None = None) -> Any:
    """The value in several answers: all of them can be one, else the last that fits counts. Raises what is wrong with the last one."""
    wrong: list[ValueError] = []
    for text in ("\n\n".join(answers) if whole is None else whole, *reversed(answers or [""])):
        try:
            return check(text)
        except ValueError as e:
            wrong.append(e)
    raise wrong[1]


def wanted(schema: dict[str, Any]) -> str:
    """What a task ends with when its answer must fit."""
    return f"\n\nYour last message must be nothing but JSON that fits this JSON schema:\n{json.dumps(schema, ensure_ascii=False)}"


def _follow(schema: object, validator: jsonschema.protocols.Validator) -> None:
    """Look up every $ref now; jsonschema does it only when it gets there."""
    if isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
        list(validator.evolve(schema={"$ref": schema["$ref"]}).iter_errors(None))
    for x in schema.values() if isinstance(schema, dict) else schema if isinstance(schema, list) else ():
        if not (isinstance(x, dict) and "$id" in x):  # there the names mean something else
            _follow(x, validator)


def _is_json(text: str) -> bool | None:
    with contextlib.suppress(ValueError):
        json.loads(text)
        return True


def _say(e: BaseException | None) -> str:
    """What is wrong, without pydantic's links."""
    from pydantic import ValidationError

    if isinstance(e, json.JSONDecodeError):
        return f"it is not JSON: {e}"
    if isinstance(e, ExceptionGroup):  # as of a TaskGroup, whose own text says nothing
        return "; ".join([e.message, *(f"{type(x).__name__}: {_say(x)}" for x in e.exceptions)])
    if not isinstance(e, ValidationError):
        try:
            return str(e.args[0] if isinstance(e, KeyError) and e.args else e)  # str(KeyError("x")) is "'x'"
        except Exception:  # its own mistake; the agent must hear something, else it waits forever
            return "it does not say what"
    return "; ".join(
        f"{'.'.join(map(str, x['loc'])) or 'value'}: {x['msg']}" for x in e.errors(include_url=False)
    )


def _json(text: str) -> Iterator[str]:
    """Where the JSON of an answer may be: all of it, a code block, or from the first bracket to the last."""
    yield text.strip()
    yield from reversed(re.findall(r"^```\w*\n(.*?)^```", text, re.S | re.M))
    if m := re.search(r"[{\[].*[}\]]", text, re.S):
        yield m[0]


def describe(f: Callable) -> dict[str, Any]:
    """A function as the agents' side needs it, see live/host.py."""
    name = getattr(f, "__name__", "")
    if not callable(f) or not name.isidentifier():
        raise TypeError(f"a tool is a function with a name, not {f!r}")
    signature = inspect.signature(f)
    text = lambda t: (
        t if isinstance(t, str) else t.__name__ if inspect.isclass(t) else inspect.formatannotation(t)
    )
    params: list[dict[str, str]] = []
    for p in signature.parameters.values():
        d = {"name": p.name, "kind": p.kind.name}
        if p.annotation is not p.empty:
            d["type"] = text(p.annotation)
        if p.default is not p.empty:
            d["default"] = repr(p.default)[:200]
        params.append(d)
    doc = inspect.getdoc(f) or ""
    with contextlib.suppress(Exception):  # hints that cannot be resolved
        types: list = list(typing.get_type_hints(f).values())
        for t in types:
            types += [x for x in typing.get_args(t) if x not in types]  # what is in list[…] or …|None
            if isinstance(t, type) and (
                hasattr(t, "model_fields")
                or dataclasses.is_dataclass(t)
                or typing.is_typeddict(t)
                or issubclass(t, enum.Enum)
            ):
                doc += f"\n{t.__name__}: {json.dumps(checker(t)[0])}"
    returns = (
        {}
        if signature.return_annotation is signature.empty
        else {"returns": text(signature.return_annotation)}
    )
    return {"name": name, "doc": doc.strip(), "params": params, **returns}


def offered(tools: Sequence[Callable]) -> tuple[dict[str, Callable], list[dict[str, Any]]]:
    """({name: function}, their descriptions) of what a program lets its agents call."""
    specs = [describe(f) for f in tools]
    names = [d["name"] for d in specs]
    if twice := {n for n in names if names.count(n) > 1}:
        raise ValueError(f"two tools have the name {', '.join(sorted(twice))}")
    return {f.__name__: _checked(f) for f in tools}, specs  # ty: ignore[missing-attribute]


def _checked(f: Callable) -> Callable:
    """The function with its arguments made to fit its annotations, so that a dict becomes the model it stands for."""
    from pydantic import ConfigDict, validate_call

    try:
        return validate_call(f, config=ConfigDict(arbitrary_types_allowed=True))  # ty: ignore[no-matching-overload]
    except Exception:  # annotations that pydantic cannot read
        return f


async def _call(f: Callable, *args: Any, **kwargs: Any) -> Any:
    """Call a function of the host: async ones here, others in a thread."""
    if inspect.iscoroutinefunction(f):
        return await f(*args, **kwargs)
    done, here = concurrent.futures.Future(), contextvars.copy_context()
    done.set_running_or_notify_cancel()  # from now on it cannot be cancelled, only left alone

    def work() -> None:
        try:
            done.set_result(here.run(f, *args, **kwargs))
        except BaseException as e:
            done.set_exception(e if isinstance(e, Exception) else RuntimeError(repr(e)))

    # a daemon, unlike those of asyncio.to_thread: a function that hangs must not keep the program from ending
    threading.Thread(target=work, daemon=True, name=f"lane {getattr(f, '__name__', '')}").start()
    out = await asyncio.wrap_future(done)
    return await out if inspect.isawaitable(out) else out


async def serve_call(client: Client, tools: Mapping[str, Callable], m: Request) -> None:
    """Answer a `call` of an agent with what tools[name] returns or raises."""
    from pydantic_core import to_jsonable_python

    try:
        value = to_jsonable_python(await _call(tools[m["tool"]], *m["args"], **m["kwargs"]))
        size = len(json.dumps(value))
        if size > LARGEST:
            raise ValueError(f"the result of {m['tool']} is too large: {size} bytes")
    except (Exception, SystemExit, asyncio.CancelledError) as e:
        if asyncio.current_task().cancelling():  # the agent no longer waits
            raise
        return client.send("result", id=m["id"], raised=[type(e).__name__, _say(e)])
    client.send("result", id=m["id"], value=value)


# -- a conversation ------------------------------------------------------------------------------------------------------


class AsyncAgent:
    """One conversation with an agent; made by aopen()."""

    def __init__(
        self,
        cwd: Path | str = ".",
        *,
        home: Path | str | None = None,
        tools: Sequence[Callable] = (),
        model: str | None = None,
        thinking: str | None = None,
        instructions: str | None = None,
        cap: float | None = None,
        sandbox: bool | str | None = None,
        mcp: str | None = None,
        timeout: float | None = None,
        on_block: Callable | None = None,
        answer: Callable | None = None,
        session: str | None = None,
        name: str = "run",
        **settings: object,
    ) -> None:
        numbers(cap=cap, timeout=timeout)
        self._cwd, self._settings = cwd if home is None else home, {"sandbox": sandbox, **settings}
        self._tools, specs = offered(list(tools))
        self._new = {
            "root": home and str(checked(cwd, {})[0]),
            "name": session or name,
            "resume": bool(session),
            "own": True,
            "answers": answer is not None,
            "tools": specs,
            "model": model,
            "thinking": thinking,
            "instructions": instructions,
            "cap": cap,
            "mcp": [mcp] if isinstance(mcp, str) else mcp if mcp is None else list(mcp),
        }
        if home is not None:
            Path(home).mkdir(parents=True, exist_ok=True)
        self._timeout, self._on_block, self._answer = timeout, on_block, answer
        self.blocks: dict[str, BlockInfo] = {}
        self.agents: dict[str, SessionInfo] = {}
        self.session: str | None = None
        self.reply: Reply | None = None
        self._me: SessionInfo = {}
        self._client: Client | None = None
        self._end: Callable[[], Awaitable[None]] | None = None
        self._heard: asyncio.Queue[Request | None] | None = None
        self._work: dict[str, asyncio.Task[None]] = {}
        self._notes = itertools.count(1)
        self._stopping, self._calls = False, asyncio.Queue()
        self._before, self._first, self._old, self._note = self._used(), set(), set(), None

    async def __aenter__(self) -> AsyncAgent:
        if self._client:
            return self
        self._client, self._end = await connect(self._cwd, **self._settings)
        try:
            self.session = (await self._client.ask("new", **self._new))["name"]
        except BaseException as e:
            late = self._client.ending  # somebody has ended lane just when we came
            await self._end()
            if late and isinstance(e, RuntimeError):
                self._client = None
                return await self.__aenter__()
            if isinstance(e, RuntimeError):
                raise Failed(str(e), kind="model" if getattr(e, "kind", None) else "start") from None
            raise
        self._reader, self._caller = asyncio.create_task(self._read()), asyncio.create_task(self._call_back())
        return self

    def __await__(self) -> Generator[Any, None, AsyncAgent]:
        return self.__aenter__().__await__()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """End the agent and everything it started. The conversation stays in the project's .lane folder."""
        end, self._end = self._end, None
        if end:
            try:
                with contextlib.suppress(
                    OSError, RuntimeError, TimeoutError
                ):  # in a lane that goes on, others may want the conversation now
                    await asyncio.wait_for(self._client.ask("end", session=self.session), 15)
            finally:  # also if this is cancelled, as when the visitor of a web page leaves
                try:
                    await end()
                finally:
                    for t in (self._reader, self._caller, *self._work.values()):
                        t.cancel()

    async def ask(self, text: str | None, returns: object = None, *, timeout: float | None = None) -> Reply:
        """Give it a task or question and wait for the Reply. Raises Failed, or TimedOut after `timeout` seconds."""
        async with contextlib.aclosing(self.stream(text, returns, timeout=timeout)) as pieces:
            async for _ in pieces:
                pass
        return self.reply  # ty: ignore[invalid-explicit-return]

    async def stream(
        self, text: str | None, returns: object = None, *, timeout: float | None = None
    ) -> AsyncGenerator[str]:
        """The same, but gives what the agent writes piece by piece; `.reply` is the Reply afterwards. That is all its text,
        also what it says between its steps, with an empty line between two texts."""
        for _ in range(9):  # an `async for` over stream() that was left with `break` ends in a moment
            if self._heard:
                await asyncio.sleep(0)
        if self._heard:
            raise RuntimeError("the agent is still at work; use steer(text) to tell it something now")
        if not self._end:
            raise RuntimeError("this agent was closed")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"a question is a text, not {text!r}")
        schema, check = checker(returns) if returns is not None else (None, None)
        if schema is not None:
            text += wanted(schema)
        self._heard = asyncio.Queue()
        self._before = self._used()
        self._first = set(self.blocks)
        self.reply = None
        limit = self._timeout if timeout is None else timeout
        end = None if limit is None else time.monotonic() + limit
        try:
            if self._stopping:
                await self._halt()  # what you did not wait for; its end is not that of this
            self._stopping = False
            for left in (2, 1, 0):
                async for piece in self._turn(text, end, limit):
                    yield piece
                self.reply = self._reply()
                if check is None:
                    return
                try:
                    self.reply.data = self._value(check)
                    return
                except ValueError as e:
                    if not left:
                        raise Failed(f"the answer does not fit: {e}", self.reply, "answer") from None
                    text = UNFIT.format(e)
        except Failed as e:
            if check and self.answers:
                with contextlib.suppress(ValueError):
                    e.reply.data = self._value(check)  # ty: ignore[invalid-assignment]
            await self._told(5)
            raise
        except (asyncio.CancelledError, GeneratorExit):  # nobody waits for it any more
            self._send("unqueue"), self._send("stop", all=True)
            self._stopping, self.reply = True, self._reply()
            if check and self.answers:
                with contextlib.suppress(ValueError):
                    self.reply.data = self._value(check)
            raise
        finally:
            self._heard = None

    async def steer(self, text: str) -> None:
        """Tell it something while it works; it sees it with its next step."""
        await self._ask("user", session=self.session, text=text)

    async def stop(self) -> None:
        """Stop what it does now, and its subagents. A waiting ask() raises Failed. What it has started with bg() goes on, but
        starts no work of the agent before you say something again."""
        self._hear({"op": "halt"})  # also if its turn has not begun
        self._send("unqueue")  # what it has not read yet would start its next turn
        await self._ask("stop", session=self.session, all=True)

    @property
    def answers(self) -> list[str]:
        """What it has answered to the last question so far: a text for each time that it was done."""
        out, cut = [], False
        for i, b in self.blocks.items():
            if (
                i not in self._old
                and b["kind"] == "text"
                and (b.get("final") or b.get("cut"))
                and b.get("md")
                and b.get("state") == "done"
            ):
                if cut:  # what came before was cut off at the output limit, so it goes on here
                    out[-1] += b["md"]
                else:
                    out.append(b["md"])
                cut = b.get("cut")
        return out

    @property
    def waits_for(self) -> str:
        """What it has started and will still wake it, though it does nothing itself now: names of jobs and agents, or "a timer". Until then ask() waits."""
        if self._me and self._me["status"] == "paused":
            return "a message, as somebody has paused it"
        if not self._me or self._me["status"] != "background":
            return ""
        return ", ".join(
            [
                *(j["name"] for j in self._me["jobs"]),
                *(n for n, s in self.agents.items() if s["status"] in ("waiting", "starting", "working")),
            ]
        ) or "a timer" * bool(self._me["timers"])

    # -- inside -----------------------------------------------------------------------------------------------------------
    def _send(self, op: str, **fields: object) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self._client.send(op, session=self.session, **fields)

    async def _ask(self, op: str, **fields: object) -> Request:
        try:
            return await self._client.ask(op, **fields)
        except RuntimeError as e:
            raise Failed(str(e), self._reply()) from None

    def _used(self) -> dict[str, float]:
        rows = [s["usage"] for s in (self._me, *self.agents.values()) if s]
        return {k: sum(u.get(k) or 0 for u in rows) for k in ("cost", "input", "cached", "written", "output")}

    def _reply(self) -> Reply:
        used = {k: v - self._before[k] for k, v in self._used().items()}
        blocks = [b for i, b in self.blocks.items() if i not in self._first]
        text = "\n\n".join(self.answers) or next(
            (b["md"] for b in reversed(blocks) if b["kind"] == "text" and b.get("md")), ""
        )
        return Reply(text, blocks, used.pop("cost"), used, self.session)

    def _value(self, check: Callable[[str], Any]) -> Any:
        """The value in what it has answered; after several answers it can be all of them or one, and then the last that fits counts."""
        return last_that_fits(check, self.answers, self._reply())

    async def _turn(self, text: str, end: float | None, limit: float | None) -> AsyncGenerator[str]:
        """Send a message and give the text that comes until the agent has nothing more to do."""
        heard, last, worked, self._old, self._note = self._heard, None, False, set(self.blocks), None
        n = (await self._ask("user", session=self.session, text=text))["n"]
        while True:
            left = None if end is None else max(0, end - time.monotonic())
            try:
                m = await asyncio.wait_for(heard.get(), left)
            except TimeoutError:
                why = f"no answer within {limit:g} s"
                if self.answers:
                    why = (
                        f"it still waited for {self.waits_for} after {limit:g} s"
                        if self.waits_for
                        else f"it was still at work after {limit:g} s"
                    )
                last = f". Before that: {self._note}" if self._note else ""  # ty: ignore[redundant-condition]
                await self._halt(why=f"as its time of {limit:g} s was over")
                raise TimedOut(f"{why}; the agent was stopped{last}", self._reply(), "timeout") from None
            if m is None:
                raise Failed("lane has ended", self._reply())
            if m["op"] == "ending":
                raise Failed(ENDED, self._reply(), "stopped")
            if m["op"] == "raised":  # by a function that you gave
                await self._halt()
                raise m["error"]
            if m["op"] == "halt":
                await self._halt()
                raise Failed("the agent was stopped", self._reply(), "stopped")
            if m["op"] == "delta" and m.get("reset") and last == m["block"]:
                last = ""  # the model begins again, so what it says now is another text
            if m["op"] == "delta" and m.get("text"):
                if last not in (None, m["block"]) and not self.blocks.get(last, {}).get("cut"):
                    yield "\n\n"
                last = m["block"]
                yield m["text"]
            elif m["op"] == "dropped" and not worked:
                raise Failed("a hook has kept the message from the agent", self._reply())
            elif m["op"] == "session":
                now = m["session"]
                worked = worked or now["status"] == "working"
                if now["heard"] < n:  # that is about what came before
                    continue
                if now["status"] == "stopped":
                    raise Failed("the agent was stopped", self._reply(), "stopped")
                if now["status"] == "failed":
                    why = now.get("error") or "it does not say why"
                    raise Failed(why, self._reply(), now.get("trouble") or "failed")
                if now["rests"] and now["status"] != "paused":  # a message of somebody else makes it go on
                    break
        await self._told(left)
        while not heard.empty():
            if (m := heard.get_nowait()) and m["op"] == "raised":
                raise m["error"]
        if not self.answers:
            raise Failed("the agent ended without an answer", self._reply())

    async def _told(self, limit: float | None) -> None:
        """Wait until on_block has seen everything."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._calls.join(), limit)

    async def _halt(self, **why: str) -> None:
        """Stop the agent and wait until it has; not for ever, as what it runs may not let itself be stopped."""
        with contextlib.suppress(TimeoutError, RuntimeError, OSError):
            async with asyncio.timeout(5):
                self._send("unqueue")
                n = (await self._client.ask("stop", session=self.session, all=True, **why))["n"]
                while (
                    not (self._me["rests"] and self._me["heard"] >= n) and await self._heard.get() is not None
                ):
                    pass

    async def _read(self) -> None:
        """Everything the supervisor says about this agent and those below it."""
        try:
            async for m in self._client:  # ty: ignore[not-iterable]
                op, name = m["op"], m.get("session")
                if op == "session":
                    s = m["session"]
                    if s["name"] == self.session:
                        self._me = s
                        self._hear(m)
                    elif s["parent"] == self.session or s["parent"] in self.agents:
                        self.agents[s["name"]] = s
                elif op == "block" and (name == self.session or name in self.agents):
                    self._block(name, m["block"])
                elif op == "blocks" and name == self.session:  # another client went back to an earlier place
                    self.blocks = {b["id"]: b for b in m["blocks"]}
                elif op == "delta" and (name == self.session or name in self.agents):
                    if m.get("note"):  # why the model says nothing now
                        self._block(
                            name,
                            {
                                "id": f"{m['block']}-note{next(self._notes)}",
                                "kind": "notice",
                                "text": m["note"],
                            },
                        )
                    if name == self.session:
                        self._note = m.get("note")
                        self._hear(m)
                elif op == "ending" or op == "dropped" and name == self.session:
                    self._hear(m)
                elif op == "ask" and (name == self.session or name in self.agents):
                    self._do(m["id"], self._question(m))
                elif op == "call":
                    self._do(m["id"], self._host(m))
                elif op in ("call.end", "asked") and m["id"] in self._work:
                    self._work[m["id"]].cancel()
                elif op == "gone" and m["name"] == self.session:
                    break
        finally:
            self._hear(None)
            self._hear = lambda m: None

    def _hear(self, m: Request | None) -> None:
        if self._heard:
            self._heard.put_nowait(m)

    def _do(self, key: str, coro: Coroutine[Any, Any, None]) -> None:
        self._work[key] = t = asyncio.create_task(coro)
        t.add_done_callback(lambda _: self._work.pop(key, None))

    def _block(self, name: str | None, b: BlockInfo) -> None:
        b = {"kind": "", **b}  # agents make blocks as they like
        if name == self.session:
            self.blocks[b["id"]] = b
            if b.get("state") == "gone":
                del self.blocks[b["id"]]
        if self._on_block:
            try:
                out = self._on_block({**b, "session": name})
            except Exception as e:
                return self._raised(e)
            if inspect.isawaitable(out):
                self._calls.put_nowait(out)

    async def _call_back(self) -> NoReturn:
        """Await what on_block gives, one after the other."""
        try:
            while True:
                out = await self._calls.get()
                try:
                    await out
                except Exception as e:
                    self._raised(e)
                finally:
                    self._calls.task_done()
        finally:
            while not self._calls.empty():  # nobody awaits these any more
                getattr(self._calls.get_nowait(), "close", lambda: None)()

    def _raised(self, e: Exception) -> None:
        """An error in a function that you gave comes out of ask()."""
        if self._heard:
            self._hear({"op": "raised", "error": e})
        else:
            asyncio.get_running_loop().call_exception_handler(
                {"message": "lane: a function that you gave failed", "exception": e}
            )

    async def _question(self, m: Request) -> None:
        answer: str | None = None
        try:
            given = await _call(self._answer, m["question"], m["options"])  # ty: ignore[invalid-argument-type]
            if given is not None and not isinstance(given, str):
                raise TypeError(f"answer gives a text or None, not {given!r}")
            answer = given
        except Exception as e:
            self._raised(e)
        finally:
            self._client.send("answer", id=m["id"], answer=answer)

    async def _host(self, m: Request) -> None:
        await serve_call(self._client, self._tools, m)  # ty: ignore[invalid-argument-type]


def aopen(cwd: Path | str = ".", **options: Any) -> AsyncAgent:
    """`async with lane.aopen(cwd) as a:`, or `a = await lane.aopen(cwd)` and later `await a.close()`. Options: see open()."""
    return AsyncAgent(cwd, **options)


async def arun(
    task: str | None,
    cwd: Path | str = ".",
    *,
    input: object = None,
    returns: object = None,
    timeout: float | None = None,
    **options: Any,
) -> Reply:
    """run() for async code."""
    text, a = task_text(task, input), AsyncAgent(cwd, **options)
    async with _Turns(a._cwd, a._settings), a:
        return await a.ask(text, returns, timeout=timeout)


def task_text(task: str | None, input: object) -> str | None:
    if input is None:
        return task
    material = input if isinstance(input, str) else json.dumps(input, ensure_ascii=False, default=str)
    return f"{task}\n\n<input>\n{material}\n</input>" if task else material


# -- the same without async ----------------------------------------------------------------------------------------------


class _Loop:
    """An event loop in a thread, so that this works anywhere, also where a loop already runs (Jupyter)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="lane")
        self.thread.start()

    def do(self, coro: Coroutine[Any, Any, Any]) -> Any:
        if not self.thread.is_alive() or threading.current_thread() is self.thread:
            coro.close()
            raise RuntimeError(
                "use lane.aopen where your functions are async"
                if self.thread.is_alive()
                else "this agent was closed"
            )
        task: asyncio.Task | None = None

        async def run() -> Any:
            nonlocal task
            task = asyncio.current_task()
            return await coro

        done = asyncio.run_coroutine_threadsafe(run(), self.loop)
        try:
            return done.result()
        except concurrent.futures.CancelledError:
            raise Failed("the agent was closed", kind="stopped") from None
        except KeyboardInterrupt:
            if not done.done():
                self.loop.call_soon_threadsafe(lambda: task and task.cancel())
                concurrent.futures.wait([done], 20)  # it stops the agent
            raise

    def close(self) -> None:
        async def rest() -> None:  # else a thread that still waits in do() would wait forever
            others = asyncio.all_tasks() - {asyncio.current_task()}
            for t in others:
                t.cancel()
            await asyncio.wait(others, timeout=5) if others else None

        asyncio.run_coroutine_threadsafe(rest(), self.loop).result()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        if not self.loop.is_running():
            self.loop.close()


def _aside(options: dict[str, Any]) -> dict[str, Any]:
    """on_block in a thread of its own, so that it can use the agent; one block after the other."""
    f = options.get("on_block")
    return {**options, "on_block": lambda b: _call(f, b)} if f else options


class Agent:
    """One conversation with an agent; made by open(). Your functions and callbacks run in other threads."""

    def __init__(self, cwd: Path | str = ".", **options: Any) -> None:
        self._a, self._loop, self._closing = AsyncAgent(cwd, **_aside(options)), _Loop(), threading.RLock()
        try:
            self._loop.do(self._a.__aenter__())
        except BaseException:
            self._loop.close()
            raise
        atexit.register(self.close)  # for programs that do not

    blocks = property(lambda self: dict(self._a.blocks), doc="{id: block} of the conversation as it is now")
    agents = property(lambda self: dict(self._a.agents), doc="{name: state} of its subagents as it is now")
    session = property(
        lambda self: self._a.session, doc="name of the conversation; open(…, session=…) continues it"
    )
    reply = property(lambda self: self._a.reply, doc="the last Reply")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def ask(self, text: str, returns: object = None, *, timeout: float | None = None) -> Reply:
        return self._loop.do(self._a.ask(text, returns, timeout=timeout))

    def stream(self, text: str, returns: object = None, *, timeout: float | None = None) -> Iterator[str]:
        pieces = self._a.stream(text, returns, timeout=timeout)
        try:
            while True:
                try:
                    piece = self._loop.do(pieces.__anext__())
                except StopAsyncIteration:
                    return
                yield piece
        finally:
            if self._loop.thread.is_alive():  # else the agent was closed before this was read to its end
                self._loop.do(pieces.aclose())

    def steer(self, text: str) -> None:
        self._loop.do(self._a.steer(text))

    def stop(self) -> None:
        self._loop.do(self._a.stop())

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._closing:  # a second thread waits until the first has done it
            if self._loop.thread.is_alive():
                self._loop.do(self._a.close())
                self._loop.close()

    ask.__doc__ = AsyncAgent.ask.__doc__
    stream.__doc__ = AsyncAgent.stream.__doc__
    steer.__doc__ = AsyncAgent.steer.__doc__
    stop.__doc__, close.__doc__ = AsyncAgent.stop.__doc__, AsyncAgent.close.__doc__


def open(cwd: Path | str = ".", **options: Any) -> Agent:
    """An agent for the project in `cwd` that you can talk to: `with lane.open(cwd) as a: a.ask(…)`.

    home          another folder, made if it is not there, whose .lane has the settings and gets the conversation; agents with the same one share a lane.
                  Libraries, notes, skills and plugins are still those of `cwd`. With a sandbox `cwd` must be in it, and they
                  can write in all of it. The default is `cwd` itself
    tools         functions of yours that the agent can call; type hints and docstrings tell it how
    model, thinking, instructions (added to the system prompt), cap (dollars for this conversation, subagents included)
    sandbox       "on": writes only in the project; "closed": sees only the project, no network; "readonly": closed, and
                  writes nothing. "off", the default: all that you can do
    mcp           names of the servers in your mcp.json that it may use, such as []; all of them unless you say
    timeout       seconds for one question, unless the question says otherwise
    on_block      called with each new or changed block, also of subagents (block["session"])
    answer        called with (question, options) when the agent asks something; without it the agent gets None
                  An error in these two stops the agent and comes out of ask()
    session       continue this conversation (Reply.session)
    and any setting of settings.json, such as maxAgents=2
    """
    return Agent(cwd, **options)


def run(
    task: str | None,
    cwd: Path | str = ".",
    *,
    input: object = None,
    returns: object = None,
    timeout: float | None = None,
    **options: Any,
) -> Reply:
    """Have an agent do one task in the project `cwd` and get its Reply. Raises Failed if it could not.

    input     material for the task: text, or anything that becomes JSON
    returns   a type or JSON schema that the answer must fit; the value is in Reply.data
    Other options: see open().
    """
    loop = _Loop()
    try:
        return loop.do(arun(task, cwd, input=input, returns=returns, timeout=timeout, **_aside(options)))
    finally:
        loop.close()
