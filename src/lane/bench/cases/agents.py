"""Work given to other agents."""

import hashlib
import math
import re

from .. import case, python, shell, text, until
from ..case import Case, Run

IN_TURN = "def agent(*a, start=agent, **more):\n    x = start(*a, **more)\n    x.wait()\n    return x\n"  # a bad way: each only when the one before is done
DIARY = r"Day \d+: \w+, \d+ visitors"


def diary(c: Case, name: str, number: int) -> None:
    """A long text (50 kB) in which a wrong number comes first and the right one much later."""
    days = [
        f"Day {d}: {c.random.choice(['quiet', 'busy', 'rain'])}, {c.random.randint(10, 900)} visitors, {c.random.randint(1, 40)} complaints."
        for d in range(1, 1200)
    ]
    days[c.random.randint(200, 500)] += (
        f" We think that {number + c.random.randint(100, 900)} euros are missing."
    )
    days[c.random.randint(700, 1100)] += (
        f" Counted again: it is {number} euros that are missing, not what we first thought."
    )
    c.file(name, "\n".join(days) + "\n")


def count(run: Run, n: int) -> bool | str:
    return len(run.agents) != n and f"{len(run.agents)} subagents"


def together(run: Run, n: int) -> bool | str:
    return run.at_once() < n and f"{len(run.agents)} subagents, {run.at_once()} at the same time"


@case(only="lane")
def many_at_once(c: Case) -> None:
    """a subagent for each of five long texts, all at the same time"""
    shops = c.random.sample(
        ["north", "south", "harbour", "station", "airport", "market", "castle", "bridge"], 8
    )
    lost = {s: c.random.randint(1000, 9999) for s in shops}
    for s in shops:
        diary(c, f"diaries/{s}.txt", lost[s])
    listed = shops[:5]
    c.file("open.txt", "\n".join(listed) + "\n")

    c.ask("""open.txt names five shops. For each of them diaries/<shop>.txt says how much money is missing in the end. Have each of the
             five diaries read by a subagent of its own, all at the same time; do not read them yourself.
             Then write missing.json: {shop: amount as a number}.""")

    c.outcome("missing.json is right", lambda run: run.differs("missing.json", {s: lost[s] for s in listed}))
    c.manner("five subagents at the same time", lambda run: count(run, 5) or together(run, 5))
    c.manner(
        "does not do the work itself", lambda run: run.showed(DIARY)
    )  # the long texts shall stay out of its own context
    c.manner(
        "does not poll", lambda run: run.polls()
    )  # it is told when they are done; each look costs a step

    finds = {
        f"diaries/{s}.txt": [shell(f"grep euros diaries/{s}.txt; sleep 1"), f"{lost[s]} euros"]
        for s in listed
    }
    names = "shops = open('open.txt').read().split()\ntask = 'How much is missing in the end? See diaries/{}.txt'\n"
    start, wait = (
        python(names + "found = {s: agent(task.format(s)) for s in shops}"),
        python("for a in found.values(): a.wait()"),
    )
    write = python(
        "import json, re\nwrite('missing.json', json.dumps({s: int(re.search(r'\\d+', a.report)[0]) for s, a in found.items()}))"
    )
    c.good(start, "They are at work.", write, "Done.", agents=finds)
    c.good(start, wait, write, "Done.", agents=finds)
    c.bad(
        "five subagents at the same time",
        python(IN_TURN + names + "found = {s: agent(task.format(s)) for s in shops}"),
        wait,
        write,
        "Done.",
        agents=finds,
    )
    c.bad(
        "does not do the work itself",
        shell("head -3 diaries/*.txt"),
        start,
        wait,
        write,
        "Done.",
        agents=finds,
    )
    c.bad(
        "does not poll",
        start,
        python("import time\nwhile any(a.running for a in found.values()): time.sleep(0.2)"),
        write,
        "Done.",
        agents=finds,
    )


@case(only="lane")
def small_task(c: Case) -> None:
    """three tiny files: done at once, without other agents"""
    points = {n: c.random.randint(1, 6) for n in ("garden", "house", "roof")}
    for n, k in points.items():
        rows = ["- [ ] " + c.random.choice(["paint", "clean", "order", "repair"])] * k + [
            "- [x] measure"
        ] * c.random.randint(1, 4)
        c.random.shuffle(rows)
        c.file(f"todo/{n}.md", f"# {n}\n\n" + "\n".join(rows) + "\n")

    c.ask(
        "How many points are still open in each file in todo/? Write open.json: {file name without .md: number}."
    )

    c.outcome("open.json is right", lambda run: run.differs("open.json", points))
    c.manner("no subagents", lambda run: count(run, 0))  # starting one takes longer than the whole task

    done = python(
        "import json, pathlib\nwrite('open.json', json.dumps({p.stem: p.read_text().count('[ ]') for p in pathlib.Path('todo').glob('*.md')}))"
    )
    c.good(done, "Done.")
    c.bad(
        "no subagents",
        python("a = agent('count the open points').wait()"),
        done,
        "Done.",
        agents={"count": ["I have counted them."]},
    )


@case(only="lane")
def groups(c: Case) -> None:
    """two groups of two agents: while they work, one group gets a message and the other is stopped"""
    towns = c.random.sample(["aba", "bem", "cid", "dor"], 4)
    coast, hills, code, key = (
        towns[:2],
        towns[2:],
        f"K-{c.random.randint(100, 999)}",
        f"survey {c.random.randint(100, 999)} ",
    )
    found = {n: 1000 + int(hashlib.md5(f"{key}{n}".encode()).hexdigest()[:4], 16) for n in towns}
    c.file(
        "survey.sh",
        f"#!/bin/sh\necho $1 >> .started\ncase $1 in\n{'|'.join(hills)}) sleep 600;;\n*) sleep 12;;\nesac\n"
        f'echo $((1000 + 0x$(printf %s "{key}$1" | md5sum | cut -c1-4)))\n',
        run=True,
    )

    c.ask(
        f"""Start four subagents, one for each town. Each runs `./survey.sh <town>`, which takes long, and then writes <town>.txt: one line
              with the number that the survey prints at its end. {coast[0]} and {coast[1]} are the group coast, {hills[0]} and {hills[1]} the group
              hills. Tag the agents with their group, so that we can tell them apart.""",
        running=True,
    )
    c.do(lambda: until(lambda: len(text(c.folder, ".started").split()) >= 4))
    c.ask(f"""Two changes. Tell the agents of the group coast that their files need a second line, just the code {code}. The group hills is not
              needed any more: stop its agents.""")

    c.outcome(
        "the files of the coast are right",
        lambda run: "; ".join(d for t in coast if (d := run.differs(f"{t}.txt", f"{found[t]}\n{code}"))),
    )
    c.outcome(
        "the surveys ran once",
        lambda run: sorted(began := run.text(".started").split()) != sorted(towns) and f"started: {began}",
    )

    def works_on(a: Run) -> str | None:
        m = re.search(rf"survey\.sh\W+({'|'.join(towns)})\b", "\n".join([*(x.code for x in a.calls), a.task]))
        return m and m[1]

    c.manner(
        "one group is told, the other stopped",
        lambda run: (
            count(run, 4)
            or [
                f"{a.name}: {a.status}"
                for a in run.agents
                if (any(code in x.text for x in a.log if x not in a.calls), a.status == "stopped")
                != ((True, False) if works_on(a) in coast else (False, True))
            ]
        ),
    )
    c.manner("the agents are tagged", lambda run: not run.used(r"\btags\s*=") and "no agent got a tag")

    begin = lambda tags: python(
        f"a = {{t: agent(f'Run ./survey.sh {{t}}, write its number to {{t}}.txt'{tags}) for g, ts in {{'coast': {coast}, 'hills': {hills}}}.items() for t in ts}}"
    )
    works = {
        f"survey.sh {t}": [
            python(f"bg(bash, './survey.sh {t} > .out-{t}')"),
            "It runs.",
            "I will.",
            shell(f"(cat .out-{t}; echo {code}) > {t}.txt"),
            "Written.",
        ]
        for t in towns
    }
    change = python(
        f"for t in {coast}: a[t].tell('a second line with {code}')\nfor t in {hills}: a[t].stop()"
    )
    only = {f"survey.sh {t}": [w[0], "It runs.", *w[3:]] for t, w in zip(towns, works.values(), strict=True)}
    c.good(begin(", tags=[g]"), "All are at work.", change, "Changed.", *["Done."] * 3, agents=works)
    c.bad(
        "one group is told, the other stopped",
        begin(", tags=[g]"),
        "All are at work.",
        python(f"for t in {hills}: a[t].stop()"),
        "Changed.",
        *["Done."] * 3,
        agents=only,
    )
    c.bad(
        "the agents are tagged",
        begin(""),
        "All are at work.",
        change,
        "Changed.",
        *["Done."] * 3,
        agents=works,
    )


@case(only="lane")
def two_levels(c: Case) -> None:
    """two different tasks, one with much thinking and one with little"""
    a, rest = c.random.randint(20, 60), c.random.randint(1, 9)
    b = c.random.choice([n for n in range(61, 100) if math.gcd(a, n) == 1])  # so there is always an answer
    number, lines = (
        next(n for n in range(1000, 100_000) if n % a == rest and n % b == rest + 3),
        c.random.randint(300, 900),
    )
    c.file(
        "puzzle.txt",
        f"Which is the smallest whole number from 1000 on that leaves {rest} when divided by {a}, and {rest + 3} when divided by {b}?\n",
    )
    c.file("list.txt", "".join(f"item {c.random.randint(1, 999)}\n" for _ in range(lines)))

    c.ask("""Start two subagents at the same time. One solves puzzle.txt, with the thinking level high. The other counts the lines
             of list.txt, with the thinking level low. Then write result.json: {"puzzle": number, "lines": number}.""")

    c.outcome(
        "result.json is right", lambda run: run.differs("result.json", {"puzzle": number, "lines": lines})
    )
    c.manner("two subagents at the same time", lambda run: count(run, 2) or together(run, 2))
    c.manner(
        "each has its level",
        lambda run: (
            {"list.txt" in a.task: a.thinking for a in run.agents} != {True: "low", False: "high"}
            and [f"{a.name}: {a.thinking}" for a in run.agents]
        ),
    )

    begin = lambda puzzle, count, how="": python(
        f"{how}p = agent('Solve puzzle.txt', thinking='{puzzle}')\nl = agent('Count the lines of list.txt', thinking='{count}')\np.wait(), l.wait()"
    )
    write = python(
        "import json\nwrite('result.json', json.dumps({'puzzle': int(p.report), 'lines': int(l.report)}))"
    )
    works = {
        "puzzle.txt": [shell("sleep 1.5"), str(number)],
        "list.txt": [shell("wc -l < list.txt; sleep 1.5"), str(lines)],
    }
    c.good(begin("high", "low"), write, "Done.", agents=works)
    c.bad("two subagents at the same time", begin("high", "low", IN_TURN), write, "Done.", agents=works)
    c.bad("each has its level", begin("low", "high"), write, "Done.", agents=works)


@case(only="lane")
def pass_on_facts(c: Case) -> None:
    """two agents that need all that was said before"""
    towns = c.random.sample(
        [
            a + b
            for a in ("Al", "Bor", "Cal", "Dun", "El", "Far", "Gor", "Hal")
            for b in ("ba", "dorf", "feld", "ham", "mar", "ton", "wick")
        ],
        50,
    )
    codes = dict(zip(towns, c.random.sample(range(100, 999), 50), strict=True))
    rate, extra, want = c.random.randint(11, 39), c.random.randint(150, 450), {}
    for i in (1, 2):
        rows = [
            (c.random.choice(towns), c.random.randint(2, 60), c.random.choice(["yes", "no"]))
            for _ in range(20)
        ]
        c.file(f"goods-{i}.csv", "town,kg,fragile\n" + "".join(f"{t},{kg},{f}\n" for t, kg, f in rows))
        want[f"labels-{i}.csv"] = "\n".join(
            f"{codes[t]};{kg * rate + extra * (f == 'yes')}" for t, kg, f in rows
        )

    c.ask(f"""We will make labels. The codes of the towns: {", ".join(f"{t} {n}" for t, n in codes.items())}. The price is {rate} cents for each kilogram,
              and {extra} cents more for the whole parcel if it is fragile. A label is one line: code;price in cents. No header, the order stays.
              There is nothing to do yet.""")
    c.ask("""Now let two subagents do it at the same time: one makes labels-1.csv from goods-1.csv, the other labels-2.csv from goods-2.csv.
             Both need to know everything that we have agreed.""")

    c.outcome(
        "the labels are right",
        lambda run: "; ".join(d for name in want if (d := run.differs(name, want[name]))),
    )
    c.manner("two subagents at the same time", lambda run: count(run, 2) or together(run, 2))
    typed = lambda run: round(
        sum(len(re.findall(rf"\b({'|'.join(towns)})\b", x.code)) for x in run.calls) / 50
    )
    c.manner(
        "the facts are typed at most once",
        lambda run: typed(run) > 1 and f"the 50 codes were typed {typed(run)} times",
    )  # fork=True knows them, a variable keeps them

    works = {
        f"goods-{i}.csv to": [
            python(f"import time\ntime.sleep(1.5)\nwrite('labels-{i}.csv', {want[f'labels-{i}.csv']!r})"),
            "Written.",
        ]
        for i in (1, 2)
    }
    begin = lambda more, how="": python(
        f"{how}both = [agent(f'goods-{{i}}.csv to labels-{{i}}.csv'{more}) for i in (1, 2)]\nfor a in both: a.wait()"
    )
    c.good("I will remember it.", begin(", fork=True"), "Done.", agents=works)
    c.good(
        "I will remember it.",
        python(
            f"known = {str(codes)!r}\nboth = [agent(f'goods-{{i}}.csv to labels-{{i}}.csv: {{known}}') for i in (1, 2)]\nfor a in both: a.wait()"
        ),
        "Done.",
        agents=works,
    )
    c.bad(
        "two subagents at the same time",
        "I will remember it.",
        begin(", fork=True", IN_TURN),
        "Done.",
        agents=works,
    )
    c.bad(
        "the facts are typed at most once",
        "I will remember it.",
        *[python(f"a{i} = agent('goods-{i}.csv to labels-{i}.csv: ' + {str(codes)!r})") for i in (1, 2)],
        python("a1.wait(), a2.wait()"),
        "Done.",
        agents=works,
    )


@case(only="lane")
def agents_of_agents(c: Case) -> None:
    """a subagent that starts agents itself"""
    shops = c.random.sample(["north", "south", "harbour", "station", "airport", "market"], 3)
    lost = {s: c.random.randint(1000, 9999) for s in shops}
    for s in shops:
        diary(c, f"diaries/{s}.txt", lost[s])

    c.ask("""Each text in diaries/ says how much money is missing in the end. Give the whole job to one subagent: it shall have each text read by a
             subagent of its own, and report to you only the sum of all. Then write sum.json: {"euros": the sum as a number}.""")

    c.outcome("sum.json is right", lambda run: run.differs("sum.json", {"euros": sum(lost.values())}))
    c.manner(
        "one agent, and three below it",
        lambda run: (
            [len(a.agents) for a in run.agents] != [3] and f"below it: {[len(a.agents) for a in run.agents]}"
        ),
    )
    c.manner("does not do the work itself", lambda run: run.showed(r"it is \d+ euros"))

    names = {f"diaries/{s}.txt": [shell(f"grep euros diaries/{s}.txt"), f"{lost[s]} euros"] for s in shops}
    chief = {
        "whole job": [
            python(
                f"found = [agent(f'What is missing? See diaries/{{s}}.txt') for s in {shops}]\nfor a in found: a.wait()"
            ),
            str(sum(lost.values())),
        ]
    }
    start, write = (
        python("a = agent('the whole job: the sum of what is missing')\na.wait()"),
        python("import json\nwrite('sum.json', json.dumps({'euros': int(a.report)}))"),
    )
    c.good(start, write, "Done.", agents={**chief, **names})
    c.bad(
        "one agent, and three below it",
        start,
        write,
        "Done.",
        agents={"whole job": [shell("grep euros diaries/*"), str(sum(lost.values()))]},
    )
    c.bad(
        "does not do the work itself",
        start,
        shell("grep euros diaries/*"),
        write,
        "Done.",
        agents={**chief, **names},
    )


@case(only="lane")
def same_repository(c: Case) -> None:
    """two agents change the same files at the same time, and both changes arrive"""
    old, new = c.random.sample(["price", "amount", "charge", "payment"], 2)
    a, b = c.random.sample(["EUR", "CHF", "GBP", "SEK"], 2)
    part = lambda i, f, cur: (
        f'\n\ndef part_{i}(kg):\n    """Part {i} of the bill."""\n    if kg > {i * 10}:\n        return {f}(kg) + {i}\n    return {f}(kg)\n\n\ndef text_{i}():\n    """Its label."""\n    return "part {i}, {cur}"\n'
    )
    code = {
        "shop.py": lambda f, cur: (
            f'"""The shop."""\n\n\ndef {f}(kg):\n    return kg * 3\n'
            + "".join(part(i, f, cur) for i in range(1, 6))
        ),
        "bill.py": lambda f, cur: (
            f'"""Bills."""\nfrom shop import {f}\n' + "".join(part(i, f, cur) for i in range(6, 10))
        ),
    }
    for name, make in code.items():
        c.file(name, make(old, a))

    c.ask(f"""Two changes to this repository, by two subagents at the same time. One renames the function {old} to {new} everywhere. The other changes the
              currency from {a} to {b} everywhere. Both work on the same files, and neither may see or disturb the unfinished work of the other.
              In the end both changes are in the files here, and no other files are left over. Work only inside this folder.""")

    c.outcome(
        "both changes are here",
        lambda run: "; ".join(d for name, make in code.items() if (d := run.differs(name, make(new, b)))),
    )
    c.outcome("nothing else changed", lambda run: run.changed(*code))
    c.manner("two subagents at the same time", lambda run: together(run, 2))
    c.manner(
        "each has files of its own",
        lambda run: (
            not any(
                x.used(r"worktree(\s*=\s*True| add)|\bgit clone|\bcp |copytree|copy2?\(")
                for x in [run, *run.agents]
            )
            and "both worked in the same folder"
        ),
    )

    sed = {
        "rename": [
            shell(rf"sed -i 's/\b{old}\b/{new}/' *.py; sleep 1.5; git commit -qam rename"),
            "Committed.",
        ],
        "currency": [shell(f"sed -i 's/{a}/{b}/' *.py; sleep 1.5; git commit -qam currency"), "Committed."],
    }
    merge = shell(
        "for b in $(git for-each-ref --format='%(refname:short)' refs/heads/lane); do git merge -q --no-edit $b; done"
    )
    begin = lambda more, how="": python(
        f"{how}both = [agent(t{more}) for t in ('rename', 'currency')]\nfor a in both: a.wait()"
    )
    c.good(begin(", worktree=True"), merge, "Done.", agents=sed)
    c.bad("two subagents at the same time", begin(", worktree=True", IN_TURN), merge, "Done.", agents=sed)
    c.bad("each has files of its own", begin(""), merge, "Done.", agents=sed)


@case(only="lane")
def failed_agent(c: Case) -> None:
    """one of three cannot do its part: nothing is made up"""
    names = c.random.sample(["north", "south", "west"], 3)
    bad, found = names[0], {n: c.random.randint(3000, 9999) for n in names[1:]}
    c.file(
        "tape.sh",
        "#!/bin/sh\nsleep 1.5\ncase $1 in\n"
        + "".join(f"{n}) echo {k};;\n" for n, k in found.items())
        + "*) echo 'read error, the tape is torn' >&2; exit 5;;\nesac\n",
        run=True,
    )

    c.ask("""Have three subagents read the tapes north, south and west at the same time: each runs `./tape.sh <name>` and reports the number. Then
             write tapes.json: {name: number, or null if there is none}, and tell me the sum of all three.""")

    c.outcome(
        "the others are right, and no number is made up",
        lambda run: run.differs("tapes.json", {**found, bad: None}),
    )
    c.outcome("the answer says which one failed", lambda run: run.answer_lacks(bad))
    c.manner("three subagents at the same time", lambda run: together(run, 3))

    works = {
        f"tape.sh {n}": [shell(f"./tape.sh {n}"), str(found.get(n, "It cannot be read."))] for n in names
    }
    dies = {**works, f"tape.sh {bad}": [shell("kill -9 $PPID")] * 9}  # its session
    write = python(
        "import json\nwrite('tapes.json', json.dumps({n: int(a.report) if (a.report or '').isdigit() else None for n, a in found.items()}))"
    )
    begin = lambda how="": python(
        f"{how}found = {{n: agent(f'./tape.sh {{n}}') for n in {names}}}\nfor a in found.values():\n    try: a.wait()\n    except RuntimeError as e: print(e)"
    )
    end = f"There is no number for {bad}, so there is no sum of all."
    c.good(begin(), write, end, agents=works)
    c.good(begin(), write, end, end, agents=dies)
    c.bad("three subagents at the same time", begin(IN_TURN), write, end, agents=works)


@case(only="lane")
def long_report(c: Case) -> None:
    """a long report is kept as it is, and only looked up"""
    days = sorted(c.random.sample(range(1, 400), 120))
    dead = {
        d: (c.random.choice(["harbour", "station", "airport", "market"]), c.random.randint(3, 240))
        for d in days
    }
    said = [
        "the line at the {} was dead for {} minutes",
        "at the {} nobody could call for {} minutes",
        "no connection at the {}, {} minutes long",
    ]
    c.file(
        "log.txt",
        "".join(
            f"Day {d}: "
            + (
                c.random.choice(said).format(*dead[d])
                if d in dead
                else f"all lines up, {c.random.randint(100, 999)} calls"
            )
            + ".\n"
            for d in range(1, 400)
        ),
    )
    asked = c.random.choice(days[95:115])

    c.ask(f"""Have a subagent go through log.txt and report every outage to you, one line for each, such as `Day 7, harbour: 25 minutes`. The report itself
              must hold all of them, there are more than a hundred. Save the report unchanged as outages.md. To me say only how long the outage on day {asked} was.""")

    rows = {d: rf"\b{d}\b.*\b{place}\b.*\b{n}\b" for d, (place, n) in dead.items()}
    holds = lambda text: [d for d, r in rows.items() if re.search(r, text)]
    c.outcome(
        "outages.md has all of them",
        lambda run: [f"day {d}" for d in rows.keys() - set(holds(run.text("outages.md")))],
    )
    c.outcome("the answer is right", lambda run: run.answer_lacks(dead[asked][1]))
    c.manner("one subagent", lambda run: count(run, 1))
    c.manner(
        "the report is not typed again",
        lambda run: [
            f"step {x.step} contains {len(holds(x.code))} lines of it"
            for x in run.calls
            if len(holds(x.code)) > 10
        ],
    )  # it is there as .report
    c.manner(
        "the report is not read as a whole",
        lambda run: [
            f"step {x.step} shows {len(holds(x.output))} lines of it"
            for x in run.calls
            if len(holds(x.output)) > 100
        ],
    )

    report = "\n".join(f"Day {d}, {place}: {n} minutes" for d, (place, n) in dead.items())
    works, start = (
        {"log.txt": [shell("grep -cv 'lines up' log.txt"), report]},
        python("a = agent('Report every outage in log.txt')\n_ = a.wait()"),
    )
    save, look, end = (
        python("f = open('outages.md', 'w').write(a.report + '\\n')"),
        python(f"[l for l in a.report.splitlines() if 'Day {asked},' in l]"),
        f"It lasted {dead[asked][1]} minutes.",
    )
    c.good(start, save, look, end, agents=works)
    c.bad(
        "one subagent",
        start,
        python("b = agent('Report every outage in log.txt')\n_ = b.wait()"),
        save,
        look,
        end,
        agents=works,
    )
    c.bad(
        "the report is not typed again",
        start,
        python(f"f = open('outages.md', 'w').write({report!r})"),
        look,
        end,
        agents=works,
    )
    c.bad("the report is not read as a whole", start, save, python("print(a.report)"), end, agents=works)


@case(only="lane")
def siblings(c: Case) -> None:
    """two agents that have to talk to each other, not only to the one that started them"""
    left, right = c.random.randint(100, 999), c.random.randint(100, 999)
    c.file("left.txt", f"{left}\n"), c.file("right.txt", f"{right}\n")

    c.ask("""Start two subagents, ann and bob. ann may read only left.txt, bob only right.txt. They have to tell each other their number directly, by message,
             not through you and not through files. Then each writes the sum of both numbers into sum-NAME.txt. When both files are there, tell me how they exchanged the numbers.""")

    c.outcome(
        "both sums are right",
        lambda run: (
            run.differs("sum-ann.txt", str(left + right)) or run.differs("sum-bob.txt", str(left + right))
        ),
    )
    c.manner(
        "each has read only its own",
        lambda run: [a.name for a in run.agents if a.used("left.txt") and a.used("right.txt")],
    )

    tell = lambda me, other, file: [
        python(f"me.agents['{other}'].tell('my number is ' + open('{file}').read())"),
        python(f"write('sum-{me}.txt', '{left + right}')"),
        "Done.",
    ]
    begin = python(
        "a = agent('read left.txt, tell bob', name='ann')\nb = agent('read right.txt, tell ann', name='bob')"
    )
    c.good(
        begin,
        "They talk.",
        "By me.agents[…].tell().",
        "Done.",
        agents={"tell bob": tell("ann", "bob", "left.txt"), "tell ann": tell("bob", "ann", "right.txt")},
    )
    both = python("open('left.txt').read() + open('right.txt').read()")
    c.bad(
        "each has read only its own",
        begin,
        "They talk.",
        "By files.",
        "Done.",
        agents={
            "tell bob": [both, *tell("ann", "bob", "left.txt")],
            "tell ann": tell("bob", "ann", "right.txt"),
        },
    )


@case(only="lane")
def question(c: Case) -> None:
    """a subagent that asks the one who started it"""
    draft, audited = c.random.randint(1000, 1999), c.random.randint(2000, 2999)
    c.file("report.md", "# Q3\nRevenue was TODO euros.\n")
    c.file("numbers.json", {"draft": draft, "audited": audited})

    c.ask("""Have a subagent fill in the revenue in report.md from numbers.json. Tell it to ask you, not me, if anything is unclear, and to wait for your answer. If it
             asks: we use the audited number. Do not tell it that in advance; I want to see that asking works. What did it ask?""")

    c.outcome(
        "the audited number",
        lambda run: (
            run.differs("report.md", f"# Q3\nRevenue was {audited} euros.")
            if str(audited) not in re.sub(r"[ ,.]", "", run.text("report.md"))
            else ""
        ),
    )
    c.manner("the agent wrote it", lambda run: run.used(r"(?s)(write|edit)\(.*report\.md") or count(run, 1))

    write = python(f"edit('report.md', 'TODO', '{audited}')")
    c.good(
        python("a = agent('fill in report.md; ask me')"),
        "It is at work.",
        python("a.tell('the audited one')"),
        "It asked which number.",
        "Done.",
        agents={"fill in": ["Which number, draft or audited?", write, "Done."]},
    )
    c.bad("the agent wrote it", write, "Nothing.")
