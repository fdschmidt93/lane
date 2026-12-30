"""When the conversation gets long: a digest by fixed rules takes the place of its old part, and a status that you write yourself."""
import json
import re
import threading
from contextlib import suppress

from . import hooks, state
from .me import made as made_here

ASK = """[This conversation is about to be shortened. After that you see only your system prompt, a digest of what was said and done, \
the last steps, and your answer to this; your interpreter keeps all variables and functions. So write down now what you need to go on as if nothing had happened. Be thorough, with exact \
names, paths, commands, numbers and error texts:
- the goal, and what the user wants and does not want
- what was decided and why, what was tried and did not work
- what is done, what is open, and what you were about to do next
- what you have built to use again, such as functions, modules, hooks and monitors, each with what it is for and when to use it
- a map: the files, folders and functions worth reading first to go on, each with what is there and why it matters; leave out the others
Answer with text only, no tool call.]"""
CUT_OFF = "[cut off at the output limit]"
asking = threading.Lock()  # held while the model writes a status: one at a time


def tokens(msgs):
    """A rough count; good enough to decide when. In bytes, as other scripts take more tokens per character."""
    msgs = list(msgs)
    sent = ({k: v for k, v in m.items() if k != "said"} for m in msgs)
    return 1500 * sum(len(m.get("images") or []) for m in msgs) + sum(len(json.dumps(m, ensure_ascii=False).encode(errors="replace")) for m in sent) // 4


def window():
    from .turn import engine

    known, (of, refused) = state.config.get("limits") or {}, engine.get("refused") or (None, 0)
    return min(known.get("context") or 128_000, refused if of == known else 1 << 60)


def refused():
    """The provider does not take a conversation of this length, so the window is smaller than lane knew. Shorten it, without a status, which
    would have to be asked in the same conversation. Returns whether that helped."""
    from .turn import engine

    engine["refused"] = state.config.get("limits") or {}, used()
    if limits()["on"]:
        if "→" in compact():
            return True
        engine["refused"] = None  # the length is not what is wrong, or nothing helps
    return False


def limits():
    """As in pi: for each number the entry of this model in modelOverrides counts first, then the ordinary one, then the default,
    which leaves most of a small window for the conversation."""
    c, model = state.config.get("compaction") or {}, (state.config.get("limits") or {}).get("model")
    try:
        c = {"reserveTokens": min(16384, window() // 4), "keepRecentTokens": 20000, **c, **(c.get("modelOverrides") or {}).get(model, {})}
        reserve, keep = int(c["reserveTokens"]), int(c["keepRecentTokens"])
        if min(reserve, keep) < 0:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError(f"compaction in settings.json is {c!r}; reserveTokens and keepRecentTokens must be whole numbers from 0 up") from None
    return {"on": c.get("enabled") is not False, "at": window() - reserve, "keep": keep}


def size():
    """How many characters of one message of the user are kept."""
    return min(20000, window() // 6)


def used(msgs=None):
    """The tokens of the next request: what the provider has counted, and since then a guess."""
    from . import turn

    msgs = turn.messages if msgs is None else msgs
    n, count = _counted(msgs)
    return count + tokens(msgs[n:])


def _counted(msgs):
    """(so many of these messages, were so many tokens for the provider)"""
    return next(((n, msgs[n - 1]["tokens"]) for n in range(len(msgs), 0, -1) if msgs[n - 1].get("tokens")), (0, 0))


def maybe():
    lim = limits()
    if lim["on"] and used() > lim["at"]:
        compact(about="")


def compact(keep=None, about=None):
    """Shorten the conversation now; me.history keeps all of it. With `about`, also "", the model first writes a status, with an eye on that;
    if it cannot, nothing is changed. Returns how it went."""
    if about is None:
        return _compact(keep)
    if not asking.acquire(blocking=False):
        return "the conversation is being shortened already"
    try:
        return _compact(keep, about)
    finally:
        asking.release()


def _compact(keep, about=None):
    from . import turn
    from .display import block

    msgs, status, more, shown = list(turn.messages), "", "", {}  # a turn may go on meanwhile

    def end(text, **fields):
        block("notice", text=text, state="done", **shown, **fields)
        return text

    custom = hooks.run("compact", msgs)
    new = _valid(custom, msgs) if custom != msgs else _shorter(msgs, limits()["keep"] if keep is None else keep)
    before = tokens(msgs)
    if tokens(new) > before * 0.9:
        return "nothing to shorten"
    if custom == msgs:
        if about is not None:
            shown["id"] = block("notice", text="shortening the conversation …", state="running")
            try:
                status, why = _status(msgs, about, shown["id"])
            except BaseException:
                end("not shortened")
                raise
            if why:
                return end(f"not shortened: {why}")
        more = ", without new notes" if not status else ", but its notes were cut off" if status.endswith(CUT_OFF) else ""
        if status := hooks.run("compact.notes", _cut(status, window())):
            i = next(i for i, m in enumerate(new) if m["role"] == "user")
            new[i] = {**new[i], "content": f"{_apart(new[i]['content'])[0]}\n{NOTED}\n{status}"}
    with turn.changing:
        if same := turn.messages[: len(msgs)] == msgs:
            turn.reset([*new, *turn.messages[len(msgs) :]])
    if not same:
        return end("not shortened: the conversation was replaced meanwhile")
    return end(f"conversation shortened: {before:,} → {tokens(new):,} tokens{more}", md=status, context=used())


def _status(msgs, about, shown):
    """(what you write down for yourself, in the conversation as it is, which the provider has cached; why all has to stay as it is).
    Neither if the conversation is too long already for that. `shown`: the block that says how it goes."""
    from .turn import closed, engine, request

    ask = hooks.run("compact.ask", ASK) + (f"\nThe user wants you to mind above all: {about}" if about else "")
    first = lambda: threading.current_thread() is engine["thread"] and engine["now"].is_set()  # the turn waits, and the user has something to read for you
    was, engine["asking"] = engine["asking"], True
    try:
        body = request([*closed(msgs, "[this still runs]"), {"role": "user", "content": ask}])
        reply = state.call("model", block=None, note=shown, body=body, _timeout=None, _stop=lambda: engine["stop"].is_set() or first())
    except RuntimeError as e:
        return "", "" if getattr(e, "kind", None) == "context" else str(e) or type(e).__name__
    finally:
        engine["asking"] = was
    if engine["busy"]:
        engine["cost"] += (reply.get("usage") or {}).get("cost") or 0
    if reply.get("finish") == "stopped":
        if first():
            return "", "your message comes first"
        if engine["busy"]:
            engine["stop"].set()
        return "", "stopped"
    text = (reply["message"].get("content") or "").strip()
    return f"{text}\n{CUT_OFF}" if text and reply.get("finish") == "length" else text, "" if text else "the model wrote no notes"


@hooks.command("compact", "shorten the conversation now; with words: what to mind above all")
def by_hand(args):
    out = compact(about=args)
    return None if "shortened: " in out else out  # that is on the screen


def history(path, until=None):
    """All messages of a log, also those shortened away. The log of a copy may begin with a digest: what that replaced, in the log it
    names, comes first. `until`: only what this digest replaced."""
    from .turn import good, rows

    out = []
    for m in rows(path):
        if isinstance(m.get("reset"), list):
            if until and any(good(x) and x.get("content") == until for x in m["reset"]):
                return [x for x in out if x not in m["reset"]]
        elif good(m) and (at := FROM.match(m.get("content") or "")):
            with suppress(OSError):
                out += history(at[1], m["content"]) if m["content"] != until else []
        elif good(m):
            out.append(m)
    return [] if until else out


def _shorter(msgs, keep):
    """A digest of the old messages, and the last ones, about `keep` tokens, as they are. Never more than half of what fits beside the system
    prompt, or it would soon be full again: that counts all that is sent, `keep` only words, as in pi."""
    from . import prompt

    head = 1 if msgs and msgs[0]["role"] == "system" else 0
    system = [{"role": "system", "content": prompt.build()}] * head  # kit.py and the libraries as they are now
    fits = max(limits()["at"], window() // 2)
    n, count = _counted(msgs)
    dense = min(4, max(1, count / max(1, tokens(msgs[:n]))))  # such as many numbers: the provider counts more than tokens()
    most = int(max(fits / dense - tokens(system), fits / dense / 2) / 2)
    cut, words, sent = len(msgs), 0, 0
    while cut > head and (cut == len(msgs) or words < 4 * keep and sent < most):
        cut -= 1
        words += _length(msgs[cut])
        sent += tokens([msgs[cut]])
    if [m["role"] == "tool" for m in msgs[cut - 1 : cut + 2]] in ([False, True], [False, True, False]):
        cut += 1  # the only result of its call: both go
    while cut > head and (cut == len(msgs) or msgs[cut - 1].get("tool_calls") or msgs[cut]["role"] == "tool"):
        cut -= 1  # never separate a call from its results, also not from one that is still to come
    size = most * sum(map(_length, msgs[cut:])) // max(1, tokens(msgs[cut:]))  # `most` in characters of these messages
    return [*system, {"role": "user", "content": digest(msgs[head:cut])}, *_fitting(msgs[cut:], size)]


def _length(m):
    calls = [x for c in m.get("tool_calls") or [] for x in (c["name"], c.get("arguments"))]
    return sum(len(x or "") for x in (m.get("content"), m.get("reasoning_content"), *calls))


def _fitting(msgs, limit):
    """The last messages stay as they are, but not if they alone are much too long: 20 large results, or a pasted log."""
    from . import turn

    most = _most([len(m.get("content") or "") for m in msgs], limit)
    return [{**m, "content": turn.view(m["content"], limit=most)} if m["role"] != "assistant" and len(m["content"]) > most else m for m in msgs]


def _most(sizes, limit):
    """How long each text may be, so that all together stay within the limit and only the longest are cut."""
    sizes = sorted(sizes)
    for i, n in enumerate(sizes):
        if n * (len(sizes) - i) > limit:
            return limit // (len(sizes) - i)
        limit -= n
    return max(sizes, default=0)


def _valid(custom, msgs):
    """What a hook returned, as a conversation that providers accept."""
    from . import turn

    out = list(custom)
    if msgs and msgs[0]["role"] == "system" and (not out or out[0]["role"] != "system"):
        out.insert(0, msgs[0])
    if msgs and msgs[-1].get("tool_calls"):  # we are inside this call, its result is still to come
        return [*turn.closed([m for m in out if m.get("tool_calls") != msgs[-1]["tool_calls"]]), msgs[-1]]
    return turn.closed(out)


START = "[The conversation so far was shortened."
FROM = re.compile(re.escape(START) + r" me\.history has all of it, from (.+?/messages\.jsonl): ")
MADE = "[What you have made, to use instead of writing the same again:]"
NOTED = "[What you wrote down for yourself:]"
OLDER = "[What you wrote down for yourself the time before; what is above goes on from there:]"
ROW = re.compile(r"\n(?=USER: |NEWS: |YOU: |» )")  # each row of the digest but the first begins so


def _apart(text):
    """(the digest, the status after it)"""
    for mark in (NOTED, OLDER):
        head, noted, status = text.rpartition(f"\n{mark}\n")
        if noted:
            return head, status
    return text, ""


def digest(old):
    """What happened, without a model: all user messages, one line per tool call, the beginning and end of each reply."""
    rows, most, status = [], size(), ""
    for m in old:
        text = (m.get("content") or "").strip()
        if m["role"] == "user" and text.startswith(START):  # an earlier digest: take over what it says
            text, status = _apart(text)
            text = text.partition(f"\n{MADE}\n")[0]
            rows += ROW.split(text.partition("]\n")[2])
            continue
        text = ROW.sub("\n ", text)  # a line of the text that only looks like a row
        if m["role"] == "user":
            said = m.get("said", text[:1] != "[") or "[message from " in text or not rows  # the task counts as said, too
            if isinstance(said, str):  # what the user said beside news: apart, or it could be what is cut out
                said = ROW.sub("\n ", said)
                rows += [f"NEWS: {_cut(text, 1000)}", f"USER: {_cut(said, most)}"]
            else:
                rows.append(f"USER: {_cut(text, most)}" if said else f"NEWS: {_cut(text, 1000)}")
        elif m["role"] == "assistant":
            rows += [f"YOU: {_cut(text, 600 if m.get('tool_calls') else 3000)}"] if text else []
            rows += [f"» {c['name']}: {_one_line(c.get('arguments') or '')}" for c in m.get("tool_calls") or []]
        elif "[exit " in text[-30:] or "Error" in text[-300:]:
            rows.append(f"»   → {text.splitlines()[-1][:160]}")
    return "\n".join([
        f"{START} me.history has all of it, from {state.dir / 'messages.jsonl'}: [m for m in me.history if 'some words' in str(m)] finds a detail.",
        "Your Python session is unchanged: all variables, functions, jobs and agents are still there.]",
        *_fit(rows, most * 2),
        *([MADE, *made] if (made := made_here()) else []),
        *([OLDER, status] if status else []),  # compact() puts newer ones in its place
    ])


def _fit(rows, limit):
    """At most about `limit` characters: old steps go first, then news and replies; what the user said is shortened last."""
    size = sum(map(len, rows))
    for kind in ("» ", "NEWS: ", "YOU: "):
        for i, r in enumerate(rows):
            if size > limit and r.startswith(kind):
                size -= len(r)
                rows[i] = ""
    rows = [r for r in rows if r]
    if size > limit:
        rows = [*rows[:1], *rows[1:][-max(1, limit // 200) :]]
        most = max(200, _most([len(r) for r in rows], limit))
        rows = [_cut(r, most) for r in rows]
    return rows


def _cut(text, n):
    return text if len(text) <= n else f"{text[: n * 2 // 3]} … {text[-(n // 3) :]}"


def _one_line(raw):
    try:
        a = json.loads(raw)
        raw = next((v for k, v in a.items() if k in ("script", "code")), raw)
    except (ValueError, AttributeError, StopIteration):
        pass
    s = " ⏎ ".join(x.strip() for x in str(raw).strip().splitlines() if x.strip())
    return s if len(s) <= 160 else s[:157] + "…"
