"""A conversation as it was at any time. Its files, messages.jsonl and blocks.jsonl, only ever get lines appended: read up to
some line, they are what it was then. A line {"reset": […]} says what is left of what came before, by going back or shortening."""
import json
import re

RUNS = "[no result yet: {!r} is still running this]"  # in a copy, for a call of the conversation that it was made from
UNREAD = "queued", "later", "withdrawn"  # states of a message of the user that the agent has not in its conversation


def rows(lines):
    """The dicts of a file; damaged lines are skipped."""
    for line in lines:
        try:
            x = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(x, dict):
            yield x


def messages(rows):
    out = []
    for m in rows:
        if isinstance(m.get("reset"), list):
            out = list(m["reset"])
        elif "role" in m:  # else it says which model was chosen
            out.append(m)
    return out


def blocks(rows):
    """({id: block} of what is on the screen, the same of all there ever was). A later row with the same id replaces fields."""
    shown, every = {}, {}
    for b in rows:
        id = b.get("id")
        if isinstance(b.get("reset"), list):
            shown = {i: every[i] for i in b["reset"] if isinstance(i, str) and i in every}
        elif isinstance(id, str):
            new = {**every.get(id, {}), **b}
            if id in shown or id not in every:
                shown[id] = new
            every[id] = new
    return begun(shown), begun(every)


def begun(blocks):
    """The same in the order in which they began. In the file they are in that in which they ended, and a call ends after what it shows."""
    runs, place, waiting, last = {}, {}, [], (-1, 0)
    for id, b in blocks.items():
        m = re.fullmatch(r".*-(\d+\.\d+)-(\d{1,9})", id)  # made by the session: its start, and a number that counts up
        if not m:  # by the supervisor, such as the card of an agent: below all that had begun by then, also the call that ends next
            waiting.append(id)
            continue
        at = runs.setdefault(m[1], len(runs)), int(m[2])
        place[id] = (*max(last, at), 1) if b.get("kind") == "user" else at  # a message came before it was read, and stands where it was read
        place |= dict.fromkeys(waiting, (*(max(last, at) if b.get("kind") == "tool" else last), 1))
        waiting, last = [], max(last, at)
    place |= dict.fromkeys(waiting, (*last, 1))
    return {id: blocks[id] for id in sorted(blocks, key=place.get)}


NAMED = "[You are now {new}, as the user has given you another name]"
LOST = "[ended with the old one: "  # what a new process says of the jobs of the one before


def name_in(messages):
    """The name by which the agent of a conversation knows itself: what the last of its messages that speaks of it says, or None."""
    said = "\n".join(str(m.get("content")) for m in messages)
    return (re.findall(r"(?:\bYou are|\[You are now) ([\w-]+), (?:an agent working in|a copy of|as the user has given)", said) or [None])[-1]


def since(every, kept):
    """(when the last message of these blocks began, when what came after them did, also if that was cut before); None if there is none."""
    said = [(id, b.get("time")) for id, b in every.items() if b.get("kind") in ("user", "text")]  # others may have a time of their own
    last = max((n for n, (id, _) in enumerate(said) if id in kept), default=-1)
    time = lambda rows: next((t for _, t in rows if isinstance(t, (int, float))), None)  # noqa: E731
    return time(said[: last + 1][::-1]), time(said[last + 1 :])


def upto(said, shown, at=None):
    """(rows of messages.jsonl, rows of blocks.jsonl, text) as far as they went at block `at`, or all: before a message of the
    user, whose text comes back; after an answer and the calls it made."""
    every = blocks(shown)[1]
    if at is not None and at not in every:
        raise LookupError("this message is not on disk yet")
    b, n, k, ids = every.get(at, {}), len(said), len(shown), [at]
    if at and b.get("state") not in UNREAD:
        n = _message(said, every, b)
        if b["kind"] == "user":
            ids = said[n].get("blocks") or ids  # several messages of the user may have come as one
            k = next(i for i, x in enumerate(shown) if x.get("id") in ids and x.get("state") not in UNREAD)
        else:
            calls, n, k = said[n].get("tool_calls"), n + 1, next(i for i, x in enumerate(shown) if x.get("id") == at) + 1
            for i in range(n, len(said)):
                if said[i].get("role") == "tool":
                    n = i + 1
                elif "role" in said[i]:  # a call may have shortened the conversation or chosen a model
                    break
            while calls and k < len(shown) and not _next(shown[k]):
                k += 1
    mine = ids if b.get("kind") == "user" else ()
    left = [i for i, x in blocks(shown[:k])[0].items() if i not in mine and x.get("state") not in ("queued", "later")]
    return said[:n], [*shown[:k], {"reset": left}], "\n".join(str(every[i].get("text", "")) for i in mine if i in every)


def _next(row):
    """Does the next step begin with this row?"""
    return "reset" in row or row.get("kind") in ("text", "event") or row.get("kind") == "user" and row.get("state") not in UNREAD


def _message(said, every, b):
    """Where the message of a block is. In logs without ids by its text: the third block with it belongs to the third message with it,
    if there are as many of both."""
    if (n := next((n for n, m in enumerate(said) if b["id"] in (m.get("blocks") or ())), None)) is not None:
        return n
    (role, field), known = ("user", "text") if b["kind"] == "user" else ("assistant", "md"), {i for m in said for i in m.get("blocks") or ()}
    same = [i for i, x in every.items() if x.get("kind") == b["kind"] and x.get(field) == b.get(field) and x.get("state") != "withdrawn" and i not in known]
    texts = {n: str(m.get("content")).partition("\n\n[your thinking level: ")[0] for n, m in enumerate(said) if m.get("role") == role and not m.get("blocks")}
    whole = [n for n, x in texts.items() if x == b.get(field)]
    for old in whole, [n for n, x in texts.items() if f"\n{b.get(field)}\n" in f"\n{x}\n"]:  # it may have come together with other news
        if len(old) == len(same):
            return old[same.index(b["id"])]
    raise LookupError("this message cannot be found in the conversation")
