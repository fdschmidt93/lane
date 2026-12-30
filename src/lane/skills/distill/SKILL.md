---
name: distill
description: Read past sessions for what was written, failed or was corrected again and again, and turn it into libraries and notes that later sessions have
---

The result is less work for later sessions: a few functions they import instead of writing them again, and the facts they had to find
out each time. Each library costs every session tokens for its signatures, so few and small ones win. "Nothing worth keeping" is a good result.

# 1. Where the sessions are

- lane: `.lane/s/*/messages.jsonl` in each project; one dict per line, a cell is in `tool_calls`; skip lines with `reset`, they repeat what is above
- pi: `~/.pi/agent/sessions/**/*.jsonl`; Claude Code: `~/.claude/projects/**/*.jsonl`

Never open files with keys, such as `auth.json`, `models.json` and `.env`. Logs can contain keys, too: copy none into a library, a note or
your answer. Ask which projects and how far back, if the user has not said it.

# 2. Extract with code, not by reading

The logs are too long to read. Write a function that turns each format into rows `(session, time, who, code or text, failed)`, look at three
rows of each to see that it is right, and then count over all of them:

- **Written again**: functions and commands that are the same but for names and values. Parse Python with `ast` and compare the calls in it;
  compare shell commands by program and flags. Count sessions, not occurrences.
- **Failed again**: the same error in several sessions, and what finally worked.
- **Corrected**: messages of the user that begin with or contain "no", "don't", "always", "again", "why", right after something you did.
- **Found out again**: the same file, namespace, image, bucket or flag looked up at the start of several sessions.

Then read only the places behind the highest counts. With many projects, give each to an agent of its own and merge the rows, not the reports.

# 3. Decide

Keep what at least three sessions needed. For each show one row, with `show(rows, "candidates")`:
what, how many sessions, tokens spent on it, where it should go, one place as evidence (file and line).

| what it is | where it goes |
|---|---|
| code | a function in a library: `~/.config/lane/lib` for all projects, `.lane/lib` for this one |
| a fact or a rule for one topic | a skill: `~/.config/lane/skills/NAME/SKILL.md`; it costs nothing until it is called |
| a rule for all work in a project | its AGENTS.md, one line |
| something the user looks at often | a panel, see the skill `ui` |

First look at what is there already: extend a function before you add one, and delete what no session has used.

# 4. Propose, then write

Show the user the rows and ask which to take. Only then write, one library after the other:

- Wrap what the user already has, such as an internal package, instead of doing the same beside it.
- Functions return plain values, dicts and lists, that go on into `show()`, `bash()` and the next function. No classes where a function does it,
  no options that no session needed.
- Type hints, and a docstring with one line that says what it does and one or two real calls from the logs. That is all later sessions see.
- Try it on a case from the logs, with the same result as then. What changes something outside, such as a job or a bucket, only after a yes.

At the end say what is new and which of the counts it would have saved.
