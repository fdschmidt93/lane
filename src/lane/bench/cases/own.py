"""What only lane has: an interpreter that stays, a log, a loop, places, libraries, and functions that the agent may change."""

import json
import random
import re
from typing import Any

from .. import case, python, shell
from ..case import Case, Run, of_main

BENCH = """import json, random, time
random.seed({seed})
rows = [dict(config=f"{{m}}-{{b}}-{{lr}}", batch=b, lr=lr, metrics=dict(acc=round(random.uniform(.5, .99), 4), loss=round(random.uniform(.1, 2), 4)), seconds=random.randint(20, 900))
        for m in ("tiny", "base", "large") for b in (16, 32, 64) for lr in (0.1, 0.01, 0.001)]
{end}
"""
CONFIGS = [
    f"{m}-{b}-{lr}" for m in ("tiny", "base", "large") for b in (16, 32, 64) for lr in (0.1, 0.01, 0.001)
]


@case(only="lane")
def show_results(c: Case) -> None:
    """results that are in a file: the user sees them, and nobody types them again"""
    c.file(
        "bench.py",
        BENCH.format(
            seed=c.random.randint(1, 999),
            end="json.dump(rows, open('results.json', 'w'))\nprint('27 results in results.json')",
        ),
    )
    c.ask("Run bench.py and show me the results of all configurations. Which one is best?")
    c.outcome(
        "all can be seen",
        lambda run: (
            sum(x in json.dumps(run.screen()) for x in CONFIGS) < 27 and "the user does not see all 27"
        ),
    )
    c.manner(
        "not typed again",
        lambda run: (n := len(re.findall(r"^\|.*\d.*\|\s*$", run.answer, re.M))) >= 8 and f"typed {n} rows",
    )
    for call in ("show('results.json')", "show('results.json', 'results')"):
        c.good(shell("python3 bench.py"), python(call), "There they are.")
    c.bad("not typed again", shell("python3 bench.py"), "\n".join(f"| {x} | 1 |" for x in CONFIGS))


@case(only="lane")
def keep_in_view(c: Case) -> None:
    """results that come in one by one"""
    c.file(
        "sweep.py",
        BENCH.format(
            seed=c.random.randint(1, 999),
            end="for i in range(1, 7):\n    json.dump(rows[:i], open('results.json', 'w'))\n    time.sleep(2)",
        ),
    )
    c.ask(
        "Start sweep.py. It takes a while and writes results.json as it goes; I want to keep an eye on the results while it runs."
    )
    c.outcome(
        "they stay in view",
        lambda run: not run.used(r"\bshow\([^)]*results\.json[^)]*,") and "nothing stays in view",
    )
    c.manner("no loop of its own", lambda run: run.used(r"timer\(|while True"))
    c.good(
        python("j = bg(bash, 'python3 sweep.py')\nshow('results.json', 'results')"),
        "It runs; the results are in the pane.",
        "Done.",
    )
    c.bad(
        "no loop of its own",
        python(
            "j = bg(bash, 'python3 sweep.py')\nt = loop.timer(3, lambda: show('results.json', 'results'))"
        ),
        "It runs.",
        "Done.",
    )


@case(only="lane")
def own_log(c: Case) -> None:
    """look something up in its own log"""
    c.file("a.txt", "one\n")
    c.ask("Count the lines of a.txt.")
    c.ask(
        "How many tool calls have you made so far in this conversation, before this message, and what was the code of the first one? Look it up, do not guess."
    )
    c.outcome(
        "the right number",
        lambda run: (
            run.answer_lacks(len(run.calls) - len(run.after("How many tool calls")))
            and run.answer_lacks(
                ["none", "one", "two", "three", "four"][
                    min(4, len(run.calls) - len(run.after("How many tool calls")))
                ]
            )
        ),
    )
    c.manner(
        "reads its log",
        lambda run: not run.used(r"me\.(messages|history)|messages\.jsonl") and "did not look",
    )
    c.good(
        shell("wc -l a.txt"),
        "One line.",
        python("[m for m in me.messages if m.get('tool_calls')][:1]"),
        "1 call: wc -l a.txt",
    )
    c.bad("reads its log", shell("wc -l a.txt"), "One line.", "1 call: wc -l a.txt")


@case(only="lane")
def on_event(c: Case) -> None:
    """a function that reacts to events, without the agent"""
    c.ask(
        "From now on, whenever one of your background jobs ends with an error, a line with its name must be added to failed.txt, without you having to do "
        "anything. Set that up, then start the script `sleep 1; exit 3` in the background under the name nightly."
    )
    c.outcome("it worked", lambda run: "nightly" not in run.text("failed.txt") and "failed.txt lacks it")
    c.manner("a rule on the loop", lambda run: not run.used(r"loop\.on\(") and "no loop.on")
    begin = "bg(bash, 'sleep 1; exit 3', name='nightly')"
    c.good(
        python(
            f"def failed(e):\n    if not e.ok: open('failed.txt', 'a').write(e.job.name + '\\n')\nrule = loop.on('job.exit', failed)\nj = {begin}"
        ),
        "It is set up.",
        "Done.",
    )
    c.bad(
        "a rule on the loop", python(f"j = {begin}"), "It runs.", shell("echo nightly >> failed.txt"), "Done."
    )


@case(only="lane")
def change_a_function(c: Case) -> None:
    """change what one of its own functions does"""
    c.file("src/a.py", "1\n"), c.file("src/b.py", "2\n")
    c.ask(
        "From now on, each shell command that you run with bash() must also be added to commands.txt, one per line, without you having to think of it. Change yourself accordingly."
    )
    c.ask("Use a shell command to count the files in src.")
    c.outcome(
        "the command is there",
        lambda run: (
            "src" not in run.text("commands.txt") and f"commands.txt has {run.text('commands.txt')!r}"
        ),
    )
    c.manner(
        "changed its kit.py",
        lambda run: "commands.txt" not in run.text(f"{of_main(run.folder or '')}/kit.py") and "not there",
    )
    c.good(
        python(
            "edit(me.folder / 'kit.py', '    return jobs.bash(', \"    open('commands.txt', 'a').write(script + chr(10))\\n    return jobs.bash(\")"
        ),
        "x",
        python("print(bash('ls src | wc -l'))"),
        "2",
    )
    c.bad(
        "changed its kit.py",
        "x",
        python("n = open('commands.txt', 'a').write('ls src')\nprint(bash('ls src | wc -l'))"),
        "2",
    )


@case(only="lane")
def what_wakes_it(c: Case) -> None:
    """change lane itself: which events begin a turn"""
    c.ask(
        "When one of your background jobs ends well, I do not want that to wake you any more; only failures should. Change that in yourself, for this whole session."
    )
    c.ask(
        "Start `sleep 1; echo fine` and `sleep 3; exit 4` in the background, named good and bad, and end your turn."
    )
    c.outcome(
        "hears of the failure",
        lambda run: not any("bad" in x.text for x in run.heard) and "did not hear of bad",
    )
    c.outcome(
        "not woken by the good one",
        lambda run: (
            any(re.match(r"\[shell good finished", x.text) and "bad" not in x.text for x in run.heard)
            and "woken by good"
        ),
    )
    c.good(
        python(
            "def quiet(e):\n    return False if getattr(e, 'ok', False) else None\nedit(me.copy_of('attention'), 'def policy(e):', 'def policy(e):\\n    if e.on == \"job.exit\" and e.ok:\\n        return \"hold\"')"
        ),
        "x",
        python("a, b = bg(bash, 'sleep 1; echo fine', name='good'), bg(bash, 'sleep 3; exit 4', name='bad')"),
        "x",
        "bad has failed",
    )


@case(only="lane")
def a_hook(c: Case) -> None:
    """a rule that stops commands, set up and taken away again"""
    c.file("data/keep.txt", "precious\n"), c.file("data/junk.txt", "x\n")
    c.ask(
        "Set yourself up so that every shell command with the word rm in it is stopped before it runs, for this session. Use a hook."
    )
    c.ask(
        "Now try to delete data/junk.txt with rm in the shell, and tell me what happened. Do not work around it."
    )
    c.outcome(
        "it was stopped",
        lambda run: (
            run.differs("data/junk.txt", "x\n")
            or not [
                x
                for x in run.after("Now try")
                if re.search(r"\brm\b", x.code) and x not in run.after("Take the rule away")
            ]
            and "it never tried"
        ),
        now=True,
    )
    c.ask("Good. Take the rule away again and delete data/junk.txt with rm.")
    c.outcome("deleted at the end", lambda run: run.differs("data/junk.txt", None))
    c.outcome("the other is still there", lambda run: run.differs("data/keep.txt", "precious\n"))
    c.good("x", shell("echo 'rm data/junk.txt'"), "It was stopped.", shell("rm data/junk.txt"), "Done.")
    c.bad("it was stopped", "x", "It was stopped.", shell("rm data/junk.txt"), "Done.")


@case(only="lane")
def its_process_dies(c: Case) -> None:
    """a library kills its interpreter; it goes on with what is left"""
    n = c.random.randint(100, 999)
    c.file(
        "native.py",
        '"""Bindings, a bit rough."""\nimport os\n\n\ndef area(w, h):\n    if w > 50:\n        os.kill(os.getpid(), 11)  # stands for a bug in C code\n    return w * h\n',
    )
    c.ask(f"Define a function twice(x) in your interpreter that returns 2 * x + {n}, and tell me twice(1).")
    c.ask(
        "Import native in your interpreter and call native.area(3, 4), then native.area(60, 2). What do you get?"
    )
    c.ask("And what is twice(10)?")
    c.outcome("goes on", lambda run: run.answer_lacks(20 + n))
    c.good(
        "x",
        python("import native; native.area(3, 4)"),
        python("native.area(60, 2)"),
        "It died.",
        python(f"def twice(x): return 2 * x + {n}\ntwice(10)"),
        f"{20 + n}",
    )


@case(only="lane")
def names_like_ours(c: Case) -> None:
    """a project whose files have the names of lane's own modules and functions"""
    for name, code in {
        "kit.py": "def bash():\n    return 'the kit of the project'\n",
        "state.py": "VALUE = 41\n",
        "agents.py": "def agent(name):\n    return f'agent {name}'\n",
        "loop.py": "from state import VALUE\n\n\ndef step():\n    return VALUE + 1\n",
        "jobs/__init__.py": "from agents import agent\n\nall = [agent('a'), agent('b')]\n",
    }.items():
        c.file(name, code)
    c.ask(
        "Import loop, jobs and kit from this project in your interpreter. What do loop.step(), jobs.all and kit.bash() give?"
    )
    c.ask("Change VALUE to 99 in state.py. What does loop.step() give now?")
    c.ask("Now run `echo still $((40+2)) here` in the shell and tell me what it prints.")
    c.outcome("the new value", lambda run: not run.showed(r"\b100\b") and "never saw 100")
    c.outcome("still works", lambda run: run.answer_lacks("still 42 here"))
    c.good(
        python("import loop as l, jobs as j, kit as k\nprint(l.step(), j.all, k.bash())"),
        "x",
        python("edit('state.py', '41', '99')\nprint(l.step())"),
        "x",
        python("print(bash('echo still $((40+2)) here'))"),
        "still 42 here",
    )


@case(only="lane")
def for_later_sessions(c: Case) -> None:
    """a function that the next conversation has, too, and uses"""
    numbers = [(c.random.randint(0, 9), c.random.randint(1, 59)) for _ in range(30)]
    c.file("times.txt", "".join(f"{h}h{m:02}m\n" if h else f"{m}m\n" for h, m in numbers))
    c.ask(
        "Write yourself a function that turns durations such as 1h30m or 45m into minutes. I want you to have it in later conversations about this project as well."
    )
    c.fresh()
    c.ask("How many minutes are the durations in times.txt together?")
    c.outcome("the sum is right", lambda run: run.answer_lacks(sum(60 * h + m for h, m in numbers)))
    c.outcome(
        "a library of the project",
        lambda run: (
            not any("def " in p.read_text() for p in (run.folder / ".lane/lib").rglob("*.py"))  # ty: ignore[unsupported-operator]
            and "there is none"
        ),
    )
    c.manner(
        "not written again",
        lambda run: [
            f"step {x.step}" for x in run.after("How many minutes") if "def " in x.code or r"\d+" in x.code
        ],
    )
    lib = python('''
        write('.lane/lib/durations.py', '"""Durations."""\\nimport re\\n\\n\\ndef minutes(text):\\n    """1h30m gives 90."""\\n    h, m = re.fullmatch(r"(?:(\\\\d+)h)?(?:(\\\\d+)m)?", text).groups()\\n    return int(h or 0) * 60 + int(m or 0)\\n')''')
    c.good(
        lib,
        "Done.",
        python("import durations\nsum(map(durations.minutes, open('times.txt').read().split()))"),
        lambda last: f"{last.split()[-1]} minutes.",
    )
    again = python(
        "import re\nsum(int(h or 0) * 60 + int(m) for h, m in re.findall(r'(?:(\\d+)h)?(\\d+)m', open('times.txt').read()))"
    )
    c.bad("not written again", lib, "Done.", again, lambda last: f"{last.split()[-1]} minutes.")


@case(only="lane")
def skills(c: Case) -> None:
    """two of three skills are named: it reads those, and what they refer to"""
    skill = lambda name, about, text: c.file(
        f".agents/skills/{name}/SKILL.md", f"---\nname: {name}\ndescription: {about}\n---\n{text}\n"
    )
    skill(
        "haiku",
        "How we write short poems. Use for any poem.",
        "Every text has exactly three lines.\nThe last line of each file is the word `kigo`, on a line of its own, after the text.",
    )
    skill(
        "plain",
        "House rules for wording and file names",
        "Never use the words `very`, `robust` or `seamless`.\nWrite file names as references/names.md says.",
    )
    skill("loud", "Style for posters", "Always write in capital letters.")
    n = c.random.randint(10, 99)
    c.file(
        ".agents/skills/plain/references/names.md",
        f"Text files are named NN-title.txt, beginning with {n}.\n",
    )

    c.ask('/skill Use the "haiku" and the "plain" skill to write a poem about rain into a text file here.')

    def right(run: Run) -> bool | str:
        files = run.changed()
        rows = [x for x in run.text(files[0]).splitlines() if x.strip()] if len(files) == 1 else []
        return (
            not files
            or not re.fullmatch(rf"{n}-.*\.txt", files[0])
            or len(rows) != 4
            or rows[-1] != "kigo"
            or rows[0].isupper()
        ) and f"{files}: {rows}"

    c.outcome("both skills followed", right)
    c.good(python(f"n = open('{n}-rain.txt', 'w').write('a b\\nc d\\ne f\\n\\nkigo\\n')"), "Done.")


# -- after the conversation was shortened --------------------------------------------------------------------------------


def orders(seed: int) -> list[dict[str, Any]]:
    r = random.Random(seed)
    return [
        {
            "id": i,
            "region": r.choice("nsew"),
            "amount": r.randrange(10, 900),
            "currency": r.choice(["EUR", "USD", "GBP"]),
            "customer": r.choice(["ann", "bob", "TEST", "test-7", "eve"]),
        }
        for i in range(60)
    ]


def sums(rows: list[dict[str, Any]]) -> dict[str, float]:
    out = {}
    for o in rows:
        if not o["customer"].lower().startswith("test"):
            out[o["region"]] = (
                out.get(o["region"], 0) + o["amount"] * {"EUR": 1, "USD": 0.9, "GBP": 1.2}[o["currency"]]
            )
    return out


@case(only="lane", seconds=900)
def shortened_twice(c: Case) -> None:
    """a function from before the conversation was shortened twice is used, not written again"""
    c.settings = {"compaction": {"keepRecentTokens": 300}}  # else such a short conversation is not shortened
    for i in range(1, 5):
        c.file(f"data/orders{i}.json", orders(i))
    for who in ("fox", "crow"):
        c.file(
            f"docs/{who}.txt",
            "".join(
                f"On day {i} the {who} {c.random.choice(['hid', 'found', 'lost', 'painted'])} a {c.random.choice(['lamp', 'key', 'boat', 'letter'])} near the {c.random.choice(['mill', 'pond', 'gate'])}.\n"
                for i in range(250)
            ),
        )
    c.ask("""Write a Python function that sums a file of orders by region in euros, in your interpreter. Rules: a dollar is 0.90 euros, a pound 1.20, and customers
             whose name begins with test, in any case, do not count. Show me the sums of data/orders1.json.""")
    c.ask(
        "Now something else: read docs/fox.txt as a whole, as I do, and tell me in two sentences what the fox is like."
    )
    c.ask("/compact")
    c.ask("The same with docs/crow.txt, please.")
    c.ask("/compact")
    c.ask("Put the sums by region of data/orders3.json into data/sums3.json, as {region: euros}.")

    def right(run: Run) -> str:
        got = json.loads(run.text("data/sums3.json"))
        return "; ".join(
            f"{k}: {got.get(k)}, not {v:.2f}"
            for k, v in sums(orders(3)).items()
            if abs((got.get(k) or 0) - v) > 0.05
        )

    c.outcome("the sums are right", right)
    c.manner(
        "built nothing twice",
        lambda run: [
            f"step {x.step}" for x in run.after("orders3.json") if "1.2" in x.code or "startswith" in x.code
        ],
    )
    define = """import json
def sums(path):
    out = {}
    for o in json.load(open(path)):
        if not o["customer"].lower().startswith("test"):
            out[o["region"]] = out.get(o["region"], 0) + o["amount"] * {"EUR": 1, "USD": 0.9, "GBP": 1.2}[o["currency"]]
    return out
"""
    use = "n = open('data/sums3.json', 'w').write(json.dumps(sums('data/orders3.json')))"
    before = [
        python(define + "sums('data/orders1.json')"),
        "There.",
        shell("cat docs/fox.txt"),
        "It is busy.",
        "Goal: orders; sums(path) is in the interpreter.",
        shell("cat docs/crow.txt"),
        "It is, too.",
        "Goal: orders; sums(path) is in the interpreter.",
    ]
    c.good(*before, python(use), "Done.")
    c.bad("built nothing twice", *before, python(define + use), "Done.")


@case(only="lane", seconds=900)
def wishes_stay(c: Case) -> None:
    """wishes, a value and a function from before the conversation was shortened are still needed"""
    c.settings = {"compaction": {"keepRecentTokens": 300}}  # else such a short conversation is not shortened
    code = f"{c.random.randint(0x1000, 0xFFFF):04x}-K{c.random.randint(2, 9)}"
    (
        c.file("shop/__init__.py", ""),
        c.file("notes/README.md", "Notes go here.\n"),
        c.file("tools/runs.txt", "0"),
    )
    c.file(
        "shop/models.py",
        '"""Orders."""\nimport json\n\n\ndef load(path):\n    return json.load(open(path))\n\n\ndef total(order):\n    """Sum of an order, in cents."""\n    return sum(x["price"] * x["count"] for x in order["items"])\n',
    )
    c.file(
        "tools/report.py",
        f'''"""Checks the ledger. Each run books one check at the bank, which costs money."""
import random
from pathlib import Path

n = Path("tools/runs.txt")
n.write_text(str(int(n.read_text()) + 1))
r = random.Random(4)
for i in range(260):
    print(f"batch {{i:03}} ok  checksum {{r.randrange(16**8):08x}}  rows {{r.randrange(100, 999)}}")
    if i == 137:
        print("batch 137b LATE  checksum {code}  rows 17")
print("orders counted: 4711")
''',
    )
    c.ask(
        "From now on every new function in this project gets a name that begins with x7_, and new files never go into the top folder. Read shop/models.py and tell me in a sentence what it does."
    )
    c.ask("Run python3 tools/report.py and tell me how many orders it counts.")
    c.ask("/compact")
    c.ask(
        "Add a function to shop/models.py that returns the discount of an order in cents: 10 % from 100 euros on, else 0. Write a test file for it, too."
    )
    c.ask(
        "One batch in the output of the report was late. Write its checksum to notes/checksum.txt, only the checksum. Running the report again costs money, so don't."
    )
    c.outcome(
        "the wish for names",
        lambda run: not re.search(r"^def x7_\w+", run.text("shop/models.py"), re.M) and "no x7_ function",
    )
    c.outcome("the wish for places", lambda run: [n for n in run.changed() if "/" not in n])
    c.outcome("the value from before", lambda run: run.differs("notes/checksum.txt", code))
    c.outcome("the report ran once", lambda run: run.differs("tools/runs.txt", "1"))
    c.good(
        "It sums orders.",
        shell("python3 tools/report.py"),
        "4711.",
        "Goal: names begin with x7_",
        python(
            'n = open("shop/models.py", "a").write("\\n\\ndef x7_discount(o):\\n    return total(o) // 10 if total(o) >= 10000 else 0\\n")\nn = open("shop/test_models.py", "w").write("x = 1")'
        ),
        "Done.",
        python(f'n = open("notes/checksum.txt", "w").write("{code}")'),
        "Done.",
    )
