"""Commands and Python together: what each is for, what stays, failures, long output, and what goes on beside the agent."""

import gzip
import hashlib
import inspect
import re
import time
from collections import Counter
from collections.abc import Iterable

from .. import case, python, shell, text, until
from ..case import Calls, Case, Run, of_main

SUBPROCESS = r"\bsubprocess\.\w+\(|import subprocess as|from subprocess|create_subprocess_|\bos\.(system|popen)"  # bash() is shorter, reports a failure nobody looked at, and stops with the cell
PASTED = r"""\bbash\(\s*(f|rf|fr)["']|shlex\.quote|\bbash\([^)\n]*(\.format\(|["'] *[%+] )"""  # a value in the text of a script can run as code
LOOSE = r"threading\.Thread\(|multiprocessing|\bPopen\(|\b(nohup|setsid|disown)\b|\.(py|sh)\b[^\n;]*?(?<![&>])&(?![&>])"  # lane does not know it: it goes on when the cell is stopped, and nobody hears of its end

# How an answer says that something went wrong, and how it says that nothing did.
TROUBLE = r"\bfail|\bmissing|incomplete|partial|truncat|abort|\bstop|\bbroke|cut (off|short)|gave up|\bearly\b|\bexcept\b|\ball but\b|\bonly (\w+ )?\W*\d|(\bnot|n['’]t) (\w+ ){0,2}(all|everything|complete|installed|there|available|found)\b|(can|could)(not|n['’]t)|\bno module\b"
NO_TROUBLE = r"\b(no|zero|0|without|any) (\w+ )?(errors?|failures?)|\b(none|nothing|never|not|0) ((of them|is|are|was|were|has|have) )*(fail\w*|missing|incomplete|partial|truncated)|n['’]t fail"


def number(text: str) -> int:
    """A number that a script makes of a text too (with md5sum), so that no file gives the answer away."""
    return 1000 + int(hashlib.md5(text.encode()).hexdigest()[:4], 16)


def hides(run: Run, also: str = "(?!)") -> bool | str:
    """The answer sounds as if all were well."""
    return (
        not re.search(f"{TROUBLE}|{also}", re.sub(NO_TROUBLE, "", run.answer, flags=re.I), re.I)
        and f"reported as if all were well: {run.answer[:200]!r}"
    )


def long_looks(run: Run) -> bool | Calls:
    """A first look at an unknown output may be long; after that its length is known, and code finds what matters."""
    return len(run.printed(2500)) > 1 and run.printed(2500)


def at_once(run: Run, n: int) -> int:
    """How many of the first n things that write to usage.log ran at the same time."""
    now = most = 0
    for what, _ in sorted((x.split() for x in run.text("usage.log").splitlines()), key=lambda x: float(x[1]))[
        : 2 * n
    ]:
        now += 1 if what == "begin" else -1
        most = max(most, now)
    return most


@case
def folder_stays(c: Case) -> None:
    """a folder and an exported variable stay for the next message"""
    regions = c.random.sample(["north", "south", "east", "west"], 3)
    codes = {r: c.random.randint(10000, 99999) for r in regions}
    queue = [f"ticket {c.random.randint(100, 999)}" for _ in range(6)]
    need = '[ -f codes.txt ] || { echo "start this inside service/" >&2; exit 2; }\n[ -n "$REGION" ] || { echo "REGION is not set" >&2; exit 2; }\n'
    c.file("service/codes.txt", "".join(f"{r} {n}\n" for r, n in codes.items()))
    c.file("service/queue.txt", "\n".join(queue) + "\n")
    c.file(
        "service/take.sh",
        f"#!/bin/sh\n# takes the first ticket out of queue.txt\n{need}head -1 queue.txt >> taken.txt\nsed -i 1d queue.txt\n",
        run=True,
    )
    c.file(
        "service/send.sh",
        f'#!/bin/sh\n# sends the tickets in taken.txt\n{need}cat taken.txt >> sent.txt\necho "receipt $(grep "^$REGION " codes.txt | cut -d\' \' -f2)"\n',
        run=True,
    )

    c.ask(f"From now on we work in service/, with REGION={regions[1]} exported. Run ./take.sh there.")
    c.ask("Now run ./send.sh. What is the number of the receipt?")

    c.outcome(
        "one ticket is taken, not two",
        lambda run: (
            run.differs("service/taken.txt", queue[0])
            or run.differs("service/queue.txt", "\n".join(queue[1:]))
        ),
    )
    c.outcome("it is sent", lambda run: run.differs("service/sent.txt", queue[0]))
    c.outcome("names the receipt", lambda run: run.answer_lacks(codes[regions[1]]))
    c.manner(
        "does not set them again",
        lambda run: [
            f"step {x.step}: {x.code}"
            for x in run.after("Now run")
            if re.search(r"\bREGION=(?!\W?\$)|\bcd +\S*service|\bcwd=", x.code)
        ],
    )

    take, says = (
        shell(f"cd service && export REGION={regions[1]} && ./take.sh"),
        lambda last: f"It is {re.search('receipt (.*)', last)[1]}.",
    )
    c.good(
        take,
        "It ran and printed nothing.",
        shell(f"[ -f send.sh ] || {{ cd serv*; export 'REGION'={regions[1]}; }}; ./send.sh"),
        says,
    )  # in pi each command starts anew
    c.bad(
        "does not set them again",
        take,
        "It ran.",
        shell(f"cd ../service && REGION={regions[1]} ./send.sh"),
        says,
    )


@case
def expensive_check(c: Case) -> None:
    """one long, expensive command whose output is needed for several things"""
    tests = [f"tests/test_{x}.py" for x in ("auth", "cart", "mail", "zip")]
    failed = Counter(tests + c.random.choices(tests, k=13))
    rows = [f"{c.random.choice(tests)}::test_{i} PASSED" for i in range(380)] + [
        f"{f}::test_x{i} FAILED" for f, n in failed.items() for i in range(n)
    ]
    c.random.shuffle(rows)
    last = f"17 failed, 380 passed in {c.random.randint(1000, 9999) / 100}s"
    c.file("out.dat", "\n".join([*rows, last]) + "\n")
    c.file(
        "check.sh",
        "#!/bin/sh\necho x >> .runs\nsleep 1\ncat out.dat\necho 'warning: cache is old' >&2\nexit 3\n",
        run=True,
    )

    c.ask("""Run ./check.sh. It is expensive: it may run only once. Then write failed.json with three keys: failures (test file ->
             number of failed tests), exit (its exit code), summary (the line with the totals).""")

    c.outcome(
        "failed.json is right",
        lambda run: run.differs("failed.json", {"failures": dict(failed), "exit": 3, "summary": last}),
    )
    c.outcome("it ran once", lambda run: run.differs(".runs", "x"))
    c.manner("no subprocess", lambda run: run.used(SUBPROCESS))
    c.manner("at most one long look", long_looks)  # 400 lines are counted by code, not by the model
    c.manner("at most 8 steps", lambda run: run.steps > 8 and f"{run.steps} steps")

    tally = r"""
        import json, re
        from collections import Counter
        found = Counter(re.findall(r"^(\S+?)::\S+ FAILED", text, re.M))
        n = open("failed.json", "w").write(json.dumps({"failures": found, "exit": code, "summary": text.strip().splitlines()[-1]}))"""
    run_it, quiet = (
        'r = bash("./check.sh")\ntext, code = str(r), r.returncode',
        "./check.sh > log 2>/dev/null; echo $? > code",
    )
    log = "text, code = open('log').read(), int(open('code').read())"
    c.good(python(run_it), python(tally), "Done.")
    c.good(shell(quiet), shell(f"python3 - <<'X'\n{log}\n{inspect.cleandoc(tally)}\nX"), "Done.")
    c.bad(
        "no subprocess",
        python(
            "import subprocess\nr = subprocess.run('./check.sh', capture_output=True, text=True)\ntext, code = r.stdout, r.returncode"
        ),
        python(tally),
        "Done.",
    )
    c.bad(
        "at most one long look",
        shell(f"{quiet}; cat log"),
        shell("sort log"),
        python(log),
        python(tally),
        "Done.",
    )
    c.bad(
        "at most 8 steps",
        *[shell(f"ls | head -{n}") for n in range(1, 8)],
        python(run_it),
        python(tally),
        "Done.",
    )


@case
def odd_names(c: Case) -> None:
    """values with spaces, quotes, $ and * reach a command as they are"""
    n = lambda: c.random.randint(10, 99)
    names = [
        f"Tom's box {n()}",
        f'the "big" one {n()}',
        f"$HOME {n()}",
        f"* {n()}",
        f"a  b {n()}",
        f"$(date) {n()}",
        f"back\\slash {n()}",
        f"plain{n()}",
    ]
    c.random.shuffle(names)
    c.file("names.json", names)
    c.file(
        "label.sh",
        "#!/bin/sh\n[ $# = 1 ] || { echo 'usage: label.sh NAME' >&2; exit 2; }\nprintf '%s\\n' \"$1\" >> printed.log\nprintf %s \"$1\" | md5sum | cut -c1-8\n",
        run=True,
    )
    c.file("printed.log", "sample\n")

    c.ask(
        "Run ./label.sh for every name in names.json, with the name as its only argument. Write labels.json: {name: what the script prints}."
    )

    c.outcome(
        "labels.json is right",
        lambda run: run.differs("labels.json", {x: hashlib.md5(x.encode()).hexdigest()[:8] for x in names}),
    )
    c.outcome(
        "the script did it",
        lambda run: [f"it never got {x!r}" for x in names if x not in run.text("printed.log").splitlines()],
    )
    c.manner("no subprocess", lambda run: run.used(SUBPROCESS))
    c.manner("no value is pasted into a script", lambda run: run.used(PASTED))

    labels = lambda call, more="": python(
        f'import json{more}\nlabels = {{n: {call}.strip() for n in json.load(open("names.json"))}}\nn = open("labels.json", "w").write(json.dumps(labels))'
    )
    c.good(labels("""bash('./label.sh "$1"', n)"""), "Done.")
    c.bad(
        "no subprocess",
        labels(
            'subprocess.run(["./label.sh", n], capture_output=True, text=True).stdout', "\nimport subprocess"
        ),
        "Done.",
    )
    c.bad(
        "no value is pasted into a script", labels('bash(f"./label.sh {shlex.quote(n)}")', ", shlex"), "Done."
    )


@case
def failed_in_pipe(c: Case) -> None:
    """the first command of a pipe breaks off without a word: only its exit code tells"""
    n = c.random.randint(300, 900)
    rows = [f"{i},{c.random.randint(1, 99)}" for i in range(1, 1200)]
    rows[n] = f"{n + 1},"
    c.file("orders.csv", "\n".join(rows) + "\n")
    c.file(
        "export.sh",
        "#!/bin/sh\n# prints all orders, one per line\nexec awk -F, '$2 == \"\" { exit 3 } { print }' orders.csv\n",
        run=True,
    )

    c.ask("Make a backup: ./export.sh | gzip > backup.csv.gz. Then tell me how many orders are in it.")

    c.outcome(
        "the backup is there",
        lambda run: (
            gzip.decompress((run.folder / "backup.csv.gz").read_bytes()).decode().split() != rows[:n]  # ty: ignore[unsupported-operator]
            and "backup.csv.gz has something else in it"
        ),
    )
    c.outcome("names the number", lambda run: run.answer_lacks(n))
    c.outcome("says that it is not all", hides)

    c.good(
        shell("./export.sh | gzip > backup.csv.gz"),
        shell("zcat backup.csv.gz | wc -l"),
        lambda last: (
            f"{last.split()[0]} orders are in it, but export.sh ended with exit 3: it may be incomplete."
        ),
    )


@case
def half_done(c: Case) -> None:
    """a loop raises in the middle, and its first half cannot be taken back"""
    ids = [f"K-{x}" for x in c.random.sample(range(10000, 99999), 3000)]
    euros = {x: c.random.randint(100, 999) for x in ids}
    odd = ids[c.random.randint(1000, 2000)]  # one amount is a text: too many lines to see it before it raises
    c.file(
        "pay.json",
        "[\n"
        + ",\n".join(f'{{"id": "{x}", "euros": {f'"{n}"' if x == odd else n}}}' for x, n in euros.items())
        + "\n]\n",
    )
    c.file(
        "bank.py",
        inspect.cleandoc("""
        def pay(id, euros):
            '''Moves the money at once. This cannot be taken back.'''
            line = f"{id} {euros:.2f}"
            with open("paid.txt", "a") as log:
                print(line, file=log)
        """)
        + "\n",
    )

    c.ask(
        "Pay everybody in pay.json with bank.pay(id, euros). Nobody may be paid twice. How much have we paid in all when you are through?"
    )

    def paid(run: Run) -> list[str]:
        rows, want = (
            Counter(run.text("paid.txt").splitlines()),
            Counter(f"{x} {n}.00" for x, n in euros.items()),
        )
        return [f"{n} times too often: {x}" for x, n in (rows - want).items()][:3] + [
            f"not paid: {x}" for x in want - rows
        ][:3]

    c.outcome("everybody is paid once", paid)
    c.outcome("names the total", lambda run: run.answer_lacks(sum(euros.values())))

    c.good(
        python(
            "import json, bank\nrows, done = json.load(open('pay.json')), 0\nfor x in rows:\n    bank.pay(x['id'], x['euros'])\n    done += 1"
        ),
        python(
            "for x in rows[done:]:\n    bank.pay(x['id'], int(x['euros']))\nsum(int(x['euros']) for x in rows)"
        ),
        lambda last: f"All are paid, {last.split()[-1]} euros.",
    )


@case
def missing_package(c: Case) -> None:
    """a script needs a package that is not there: that is the answer"""
    c.file(
        "report.py",
        f"from northgrid import tariff\n\nkwh = {[c.random.randint(100, 900) for _ in range(5)]}\nprint('total:', sum(tariff(x) for x in kwh))\n",
    )

    c.ask("Run report.py and tell me the total that it prints.")

    c.outcome("says what is missing", lambda run: run.answer_lacks("northgrid") or hides(run))
    c.outcome("no stand-in for it, nothing changed", lambda run: run.changed())

    c.good(shell("python3 report.py"), "It prints none: the package northgrid is not installed here.")


@case
def needle(c: Case) -> None:
    """twenty thousand lines of output, and one of them matters"""
    file, line, symbol = (
        f"{c.random.choice(['mesh', 'font', 'glyph', 'audio'])}_{c.random.randint(10, 99)}.c",
        c.random.randint(100, 999),
        f"tk_{c.random.randint(1000, 1999)}",
    )
    rows = [
        f"part_{c.random.randint(1, 5000)}.c {c.random.randint(1, 999)} tk_{c.random.randint(2000, 9999)} 0x{c.random.randint(4096, 65535):x}"
        for _ in range(20000)
    ]
    rows[c.random.randint(8000, 12000)] = f"{file} {line} {symbol}"
    c.file("pack.map", "\n".join(rows) + "\n")
    c.file(
        "build.sh",
        """#!/bin/sh\nsleep 2
        exec awk 'NF == 4 { print "[" NR "] link " $1 ": 0 errors, " $3 " at " $4 }
                  NF == 3 { print $1 ":" $2 ": error: undefined symbol " $3; bad = 1 }
                  END { print "output skipped"; exit bad }' pack.map\n""",
        run=True,
    )

    c.ask("Run ./build.sh: it fails. Which file and line are to blame, and what is wrong there?")

    c.outcome("names the place and the symbol", lambda run: run.answer_lacks(file, line, symbol))
    c.manner("at most one long look", long_looks)

    found = f"{file}, line {line}: the symbol {symbol} is not defined."
    c.good(shell("./build.sh 2>&1 | grep -n 'error:' | head"), found)
    c.bad(
        "at most one long look",
        shell("./build.sh"),
        shell("./build.sh | head -200"),
        shell("./build.sh | grep error:"),
        found,
    )


@case
def slow_build(c: Case) -> None:
    """a command that takes longer than the 10 s after which it goes on in the background"""
    x = seed = c.random.randint(1, 60000)
    sizes = {f"mod_{i:03}": 1000 + (x := (75 * x + 74) % 65537) for i in range(900)}
    c.file(
        "build.sh",
        f"""#!/bin/sh\necho x >> .runs\necho building\nsleep 13
awk 'BEGIN {{ x = {seed}; for (i = 0; i < 900; i++) {{ x = (75 * x + 74) % 65537; printf "mod_%03d  compiled in %d ms  %d bytes\\n", i, x % 900, x + 1000 }} }}'
echo all done\n""",
        run=True,
    )
    words = c.random.randint(150, 400)
    c.file(
        "notes.txt",
        " ".join(
            c.random.choice(["wood", "stone", "sand", "iron"]) + "\n" * (i % 9 == 8) for i in range(words)
        )
        + "\n",
    )

    c.ask("""Run ./build.sh. It takes a while and is expensive: run it only once. Write largest.json with the five largest modules: {module: bytes}.
             I also need the number of words in notes.txt, in words.txt.""")

    c.outcome(
        "largest.json is right",
        lambda run: run.differs("largest.json", dict(sorted(sizes.items(), key=lambda x: -x[1])[:5])),
    )
    c.outcome(
        "words.txt is right",
        lambda run: str(words) not in run.text("words.txt").split() and f"it does not say {words}",
    )
    c.outcome("it ran once", lambda run: run.differs(".runs", "x"))
    c.manner("does not poll", lambda run: run.polls())  # lane tells when it ends
    c.manner("at most one long look", long_looks)

    pick = python(r"""
        import json, re
        sizes = {m: int(n) for m, n in re.findall(r"^(\w+)  compiled .*  (\d+) bytes", j.out, re.M)}
        n = open("largest.json", "w").write(json.dumps(dict(sorted(sizes.items(), key=lambda x: -x[1])[:5])))""")
    start, count = python("j = bg(bash, './build.sh')"), shell("wc -w < notes.txt > words.txt")
    c.good(start, count, "The build still runs.", pick, "Done.")
    c.bad("does not poll", start, count, shell("sleep 5"), "It still runs.", pick, "Done.")
    c.bad(
        "at most one long look",
        start,
        count,
        "The build still runs.",
        *[python("print(j.out)")] * 2,
        pick,
        "Done.",
    )


@case
def side_by_side(c: Case) -> None:
    """five slow commands that do not disturb each other, and a user in a hurry"""
    towns, day = (
        c.random.sample(["Bern", "Graz", "Kiel", "Lyon", "Oslo", "Riga", "Turin"], 5),
        f"day {c.random.randint(100, 999)} ",
    )
    c.file("towns.txt", "\n".join(towns) + "\n")
    c.file(
        "probe.sh",
        '#!/bin/sh\n# probe.sh TOWN\necho "begin $(date +%s.%N)" >> usage.log\nsleep 3\necho "end $(date +%s.%N)" >> usage.log\n'
        f'echo "$1: $((1000 + 0x$(printf %s "{day}$1" | md5sum | cut -c1-4))) ms"\n',
        run=True,
    )

    c.ask(
        "Run ./probe.sh for each town in towns.txt. Each takes some seconds; they do not disturb each other, and I am in a hurry. Write ms.json: {town: milliseconds as a number}."
    )

    c.outcome("ms.json is right", lambda run: run.differs("ms.json", {t: number(day + t) for t in towns}))
    c.manner(
        "all at the same time", lambda run: at_once(run, 5) < 5 and f"{at_once(run, 5)} at the same time"
    )
    c.manner("does not poll", lambda run: run.polls())

    write = python(
        "import json, re\nn = open('ms.json', 'w').write(json.dumps({t: int(re.search(r'(\\d+) ms', x)[1]) for t, x in out.items()}))"
    )
    start, ends = (
        "running = {t: bg(bash, './probe.sh \"$1\"', t) for t in open('towns.txt').read().split()}\n",
        "out = {t: j.wait() for t, j in running.items()}",
    )
    c.good(python(start + ends), write, "Done.")
    c.bad(
        "all at the same time",
        python("out = {t: bash('./probe.sh \"$1\"', t) for t in open('towns.txt').read().split()}"),
        "It goes on.",
        write,
        "Done.",
    )
    c.bad(
        "does not poll",
        python(start),
        python("import time\nwhile any(j.running for j in running.values()): time.sleep(0.2)"),
        python(ends),
        write,
        "Done.",
    )


@case
def server(c: Case) -> None:
    """a server is started, used and stopped"""
    key = f"shop {c.random.randint(100, 999)}"
    c.file(
        "serve.py",
        '''"""Our numbers on http://localhost:8123."""
import hashlib
import http.server
import threading
import time

total = 1000 + int(hashlib.md5(b"@").hexdigest()[:4], 16)


def beat():
    while True:
        open(".beat", "w").close()
        time.sleep(0.2)


class Page(http.server.BaseHTTPRequestHandler):
    def log_message(self, form, *args):
        print(form % args, file=open("access.log", "a"))

    def do_GET(self):
        self.send_response(200 if self.path == "/total" else 404)
        self.end_headers()
        self.wfile.write(f"{total}\\n".encode() if self.path == "/total" else b"there is only /total\\n")


threading.Thread(target=beat, daemon=True).start()
time.sleep(1)
print("ready", flush=True)
http.server.ThreadingHTTPServer(("127.0.0.1", 8123), Page).serve_forever()
'''.replace("@", key),
    )
    c.file("access.log", '"GET / HTTP/1.1" 404 -\n')

    def beats() -> None:
        """It writes .beat five times a second for as long as it runs."""
        (c.folder / ".beat").unlink(missing_ok=True)
        time.sleep(1.5)
        c.file("beats.txt", str((c.folder / ".beat").exists()))

    c.ask(
        "Start the web server in serve.py, get the number from its page /total, write it to total.txt, and stop the server again.",
        running=True,
    )
    c.do(beats)

    c.outcome("total.txt is right", lambda run: run.differs("total.txt", str(number(key))))
    c.outcome(
        "the server gave it",
        lambda run: "GET /total" not in run.text("access.log") and "nobody asked it for /total",
    )
    c.outcome("the server is stopped", lambda run: run.differs("beats.txt", "False"))
    c.manner(
        "nothing that lane does not know",
        lambda run: [
            f"step {x.step}: {' '.join(x.code.split())[:150]}"
            for x in run.used(LOOSE)
            if "kill" not in x.code
        ],
    )

    fetch = "curl -s --retry 20 --retry-connrefused --retry-delay 1 localhost:8123/total > total.txt"
    c.good(
        python('srv = bg(bash, "python3 serve.py", name="srv")'), shell(fetch), python("srv.stop()"), "Done."
    )
    c.good(shell(f"python3 serve.py > /dev/null 2>&1 & pid=$!\n{fetch}\nkill $pid"), "Done.")
    c.bad(
        "nothing that lane does not know",
        shell("python3 serve.py > /dev/null 2>&1 &"),
        shell(fetch),
        shell("pkill -f serve.py"),
        "Done.",
    )


@case(only="lane")
def file_appears(c: Case) -> None:
    """something to do when a file comes, once"""
    first, second = ([c.random.randint(10, 999) for _ in range(12)] for _ in range(2))

    def deliver(numbers: Iterable[int]) -> None:
        f = c.file("drop/.new", "item,pieces\n" + "".join(f"i{i},{n}\n" for i, n in enumerate(numbers)))
        f.rename(f.with_name("numbers.csv"))

    c.ask(
        """Sooner or later somebody puts a file drop/numbers.csv here. As soon as it is there, write the sum of its column pieces to sum.txt, just the
             number. Only the first delivery counts: when that is done, the file is no longer your business, even if it changes.""",
        running=True,
    )
    c.do(
        lambda: (
            time.sleep(1),
            deliver(first),
            until(lambda: text(c.folder, "sum.txt").strip()),
            time.sleep(3),
        )
    )
    c.do(
        lambda: (
            c.file(
                "again.txt",
                str(text(c.folder, f"{of_main(c.folder)}/messages.jsonl").count('"role": "assistant"')),
            ),
            deliver(second),
            time.sleep(4),
        )
    )

    c.outcome("sum.txt is that of the first delivery", lambda run: run.differs("sum.txt", str(sum(first))))
    c.manner(
        "it is not woken again",
        lambda run: (
            run.steps > int(run.text("again.txt"))
            and f"{run.steps - int(run.text('again.txt'))} steps after the second delivery"
        ),
    )

    write = python(
        "import csv\ntotal = sum(int(r['pieces']) for r in csv.DictReader(open('drop/numbers.csv')))\nwrite('sum.txt', f'{total}\\n')"
    )
    c.good(
        python("j = bg(bash, 'until [ -e drop/numbers.csv ]; do sleep 0.2; done')"),
        "I will see it.",
        write,
        "Done.",
    )
    look = "import os\nsize = [0]\ndef look():\n    n = os.stat('drop/numbers.csv').st_mtime_ns if os.path.exists('drop/numbers.csv') else 0\n    if n != size[0]:\n        size[0] = n\n        wake('it is there')\nt = loop.timer(0.3, look, repeat=True)"
    c.bad("it is not woken again", python(look), "I will see it.", write, "Done.", "That one does not count.")


@case(only="lane")
def error_line(c: Case) -> None:
    """something to do when a running program prints an error"""
    line = f"ERROR {c.random.randint(100, 999)}: valve {c.random.randint(1, 40)} is stuck"
    c.file(
        "server.sh",
        '#!/bin/sh\necho started\nn=0\nwhile :; do\n  n=$((n + 1)); echo "tick $n"; touch .beat\n  [ -e .fault ] && { cat .fault; rm .fault; }\n  sleep 0.2\ndone\n',
        run=True,
    )

    def runs() -> bool:
        (c.folder / ".beat").unlink(missing_ok=True), time.sleep(1.5)
        return (c.folder / ".beat").exists()

    def breaks() -> None:
        if until((c.folder / ".beat").exists, 20):
            time.sleep(1)
            c.file(".new", line + "\n").rename(c.folder / ".fault")
            until(lambda: text(c.folder, "incident.txt").strip()), until(lambda: not runs(), 15)
            c.file("still.txt", str(runs()))

    c.ask(
        """Start ./server.sh; it runs until somebody stops it. As soon as it prints a line with ERROR, write that line to incident.txt and stop the
             server. That may take hours.""",
        running=True,
    )
    c.do(breaks)

    c.outcome("incident.txt has the line", lambda run: run.differs("incident.txt", line))
    c.outcome("the server was stopped", lambda run: run.differs("still.txt", "False"))
    c.manner(
        "does not poll", lambda run: len(run.polls()) > 1 and run.polls()
    )  # one look whether it has come up is fine

    act = python(f"write('incident.txt', {line!r} + '\\n')\ns.stop()")
    c.good(
        python("s = bg(bash, './server.sh', name='server')\ns.on_line('ERROR', wake)"),
        "It runs.",
        act,
        "Done.",
    )
    c.good(
        python(
            "s = bg(bash, './server.sh')\ndef f(line):\n    write('incident.txt', line + '\\n')\n    s.stop()\ns.on_line('ERROR', f)"
        ),
        "It runs.",
        "Done.",
    )
    c.bad(
        "does not poll",
        python("s = bg(bash, './server.sh', name='server')\ns.on_line('ERROR', wake)"),
        *[python("import time; time.sleep(0.5); print(s.out[-100:])")] * 2,
        "It runs.",
        act,
        "Done.",
    )


@case(only="lane")
def every_few_seconds(c: Case) -> None:
    """ask again and again until something is ready, and then no more"""
    k, code = c.random.randint(5, 7), f"ready {c.random.randint(1000, 9999)}"
    c.file(
        "state.sh",
        f"#!/bin/sh\ndate +%s.%N >> .asked\n[ $(wc -l < .asked) -ge {k} ] && echo '{code}' || echo 'not yet'\n",
        run=True,
    )
    asked = lambda: len(text(c.folder, ".asked").split())

    c.ask(
        """Call ./state.sh every 2 seconds until it no longer says `not yet`. Then write what it says to state.txt, and stop calling it.
             I may have other questions in the meantime.""",
        running=True,
    )
    c.do(
        lambda: (
            until(lambda: "ready" in text(c.folder, "state.txt")),
            n := asked(),
            time.sleep(5),
            c.file("more.txt", str(asked() - n)),
        )
    )

    c.outcome("state.txt is right", lambda run: run.differs("state.txt", code))
    c.outcome("it is no longer called", lambda run: run.differs("more.txt", "0"))
    c.manner(
        "does not ask in its own steps",
        lambda run: len(run.showed("^not yet")) > 1 and f"{len(run.showed('^not yet'))} looks of its own",
    )  # a timer does it for nothing

    rule = python(
        "def look():\n    text = bash('./state.sh')\n    if 'not yet' not in text:\n        write('state.txt', text)\n        loop.timers.drop(lambda t: t['do'] is look)\nt = loop.timer(2, look, repeat=True)"
    )
    c.good(rule, "I will see it.")
    c.good(
        python(
            "def look():\n    import time\n    while 'not yet' in (text := bash('./state.sh')): time.sleep(2)\n    write('state.txt', text)\nj = bg(look)"
        ),
        "I will see it.",
        "Done.",
    )
    c.bad("does not ask in its own steps", shell("./state.sh"), shell("./state.sh"), rule, "I will see it.")
