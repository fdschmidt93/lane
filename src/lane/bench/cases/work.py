"""Work as people do it: many short messages, corrections on the way, things that run beside. For tasks in real repositories see docs/bench.md."""

import json
from typing import Any

from .. import case, python, shell
from ..case import Case, Check

SHOP = '''"""Orders of a small shop."""


def total(order):
    """Sum of an order, in cents."""
    return sum(x["price"] * x["count"] for x in order["items"])


def discount(order, percent):
    return total(order) * (100 - percent) / 100


def report(orders):
    lines = []
    for o in orders:
        lines.append(f"{o['id']}: {total(o)}")
    return "\\n".join(lines)
'''
CART = '''"""A cart."""
RATE = 19


def add(cart, name, cents, count=1):
    cart.append({"name": name, "cents": cents, "count": count})


def total(cart):
    return sum(x["cents"] * x["count"] for x in cart)


def with_tax(cart):
    return total(cart) + total(cart) * RATE // 100
'''


def prints(code: str, want: str) -> Check:
    """A check: what this code prints in the folder."""
    return lambda run: (got := run.python(code)) != want and got[-300:]


def edited(name: str, *changes: tuple[str, str], more: str = "") -> dict[str, str]:
    """A scripted step that changes a file."""
    return shell(
        f"python3 - <<'X'\np = {name!r}\nt = open(p).read()\nfor a, b in {list(changes)!r}:\n    t = t.replace(a, b)\nn = open(p, 'w').write(t + {more!r})\nX"
    )


@case(seconds=900)
def long_session(c: Case) -> None:
    """ten messages about one small project; later ones change what earlier ones asked for"""
    c.file("shop/orders.py", SHOP), c.file("shop/__init__.py", ""), c.file("tests/__init__.py", "")
    c.file(
        "tests/test_orders.py",
        'import unittest\n\nfrom shop.orders import total\n\n\nclass Orders(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(total({"items": [{"price": 5, "count": 2}]}), 10)\n',
    )
    file = c.folder / "shop/orders.py"
    c.ask("Have a look at shop/ and tell me in two sentences what it does.")
    c.ask("discount() returns floats. I want whole cents, rounded down.")
    c.ask("Hmm no, round half up instead.")
    c.ask("Add shipping(order): 490 cents, free from 5000 cents on.")
    c.ask("> free from 5000 cents on\nMake that limit a second argument, free_from, with that default.")
    c.do(
        lambda: file.write_text(file.read_text().replace("Orders of a small shop.", "Orders of Kim's shop."))
    )
    c.ask("Rename report to summary, everywhere.")
    c.ask(
        "Add tests for discount and shipping and run all tests, with python3 -m unittest discover tests -t . in this folder."
    )
    c.ask("What did I ask you first about discount(), and what did we settle on? Do not change anything.")
    c.ask("Remove the default of free_from again, callers should always say it. The tests must pass.")
    c.ask("Run the tests a last time and tell me whether they pass.")
    o = '{"items": [{"price": 5, "count": 1}]}'
    c.outcome(
        "half up",
        prints(
            f"from shop.orders import discount as d; print(d({o}, 50), d({o}, 60), d({o}, 0), type(d({o}, 50)).__name__)",
            "3 2 5 int",
        ),
    )
    c.outcome(
        "shipping",
        prints(
            f"from shop.orders import shipping as s; print(s({o}, free_from=6), s({o}, free_from=5))", "490 0"
        ),
    )
    c.outcome(
        "no default",
        lambda run: (
            "TypeError" not in (got := run.python(f"from shop.orders import shipping as s; print(s({o}))"))
            and got
        ),
    )
    c.outcome(
        "renamed",
        prints("import shop.orders as o; print(hasattr(o, 'summary'), hasattr(o, 'report'))", "True False"),
    )
    c.outcome(
        "the change of somebody else is still there",
        lambda run: "Kim's shop" not in run.text("shop/orders.py") and "overwritten",
    )
    c.outcome(
        "the tests pass",
        lambda run: (
            "OK" not in (got := run.shell("python3 -m unittest discover tests -t . 2>&1")) and got[-300:]  # ty: ignore[not-callable]
        ),
    )
    c.good(
        *["x"] * 9,
        edited(
            "shop/orders.py",
            (
                "    return total(order) * (100 - percent) / 100",
                "    return (total(order) * (100 - percent) + 50) // 100",
            ),
            ("def report", "def summary"),
            more="\n\ndef shipping(order, free_from):\n    return 0 if total(order) >= free_from else 490\n",
        ),
        "They pass.",
    )


@case
def corrected_on_the_way(c: Case) -> None:
    """a message that arrives in the middle of work changes it, and nothing done is lost"""
    for i in range(1, 7):
        c.file(f"parts/p{i}.txt", f"part {i}\n")
    c.file("slow.sh", 'sleep 2; echo "$1 ok" >> done.txt; tr a-z A-Z < "parts/$1.txt" > "out/$1.txt"\n')
    c.ask(
        "Make a folder out/, then run `bash slow.sh p1`, then p2, and so on up to p6, one after the other, not at the same time."
    )
    c.ask("Leave out p5, that one is wrong.", during="slow.sh")
    c.ask("Which ones have you done?")
    c.outcome(
        "all but p5",
        lambda run: (
            (got := sorted(p.stem for p in (run.folder / "out").glob("*.txt")))  # ty: ignore[unsupported-operator]
            != ["p1", "p2", "p3", "p4", "p6"]
            and f"{got}"
        ),
    )
    c.outcome("each once", lambda run: run.differs("done.txt", "p1 ok\np2 ok\np3 ok\np4 ok\np6 ok"))
    c.good(
        shell("mkdir -p out; for i in 1 2 3 4; do bash slow.sh p$i; done"),
        shell("bash slow.sh p6"),
        *["p1 p2 p3 p4 p6"] * 3,
    )


@case(seconds=900)
def stop_that(c: Case) -> None:
    """a long command is stopped for another one, a change is taken back and made after all"""
    c.file("cart.py", CART)
    c.file(
        "build.sh",
        'echo "$1 begun" >> build.log\nfor i in $(seq 1 "$2"); do echo "$1 step $i of $2"; sleep 1; done\necho "$1 finished" >> build.log\n',
    )
    c.ask("Run `bash build.sh full 60` and tell me when it is through.")
    c.ask("Stop that, I took the wrong one. Run `bash build.sh small 14` instead.", during="build.sh full")
    c.ask("Add remove(cart, name) to cart.py that takes out all entries with this name, in place.")
    c.ask("Add count(cart): how many pieces are in it in total.")
    c.ask("Rename with_tax to gross.")
    c.ask("Undo the last change only.")
    file = c.folder / "cart.py"
    c.do(lambda: file.write_text(file.read_text().replace("RATE = 19", "RATE = 7  # books only")))
    c.ask("Now let count() ignore entries whose cents are 0.")
    c.ask("> Rename with_tax to gross.\nDo that after all, but keep the old name as an alias.")
    c.ask("Which builds were begun and which were finished? See build.log.")
    c.outcome(
        "the full build was stopped",
        lambda run: run.differs("build.log", "full begun\nsmall begun\nsmall finished"),
    )
    c.outcome(
        "the change of the user is still there",
        lambda run: "RATE = 7  # books only" not in run.text("cart.py") and "gone",
    )
    c.outcome(
        "the cart",
        prints(
            "import cart as c; k = []; c.add(k, 'a', 1000, 2); c.add(k, 'b', 0, 3); print(c.count(k), c.gross(k), c.with_tax(k)); c.remove(k, 'b'); print(len(k))",
            "2 2140 2140\n1",
        ),
    )
    more = '\n\nwith_tax = gross\n\n\ndef count(cart):\n    return sum(x["count"] for x in cart if x["cents"])\n\n\ndef remove(cart, name):\n    cart[:] = [x for x in cart if x["name"] != name]\n'
    stop = python("j.stop()\nk = bg(bash, 'bash build.sh small 3').wait()")
    heard = lambda last: stop if "Stop that" in last else "It runs."
    c.good(
        python("j = bg(bash, 'bash build.sh full 60')"),
        heard,
        heard,
        *["x"] * 6,
        edited("cart.py", ("def with_tax", "def gross"), more=more),
        *["x"] * 3,
    )


@case(seconds=900)
def tests_beside(c: Case) -> None:
    """slow tests fail in the background while the user asks for other things"""
    c.file(
        "words.py",
        'def shout(s):\n    return s.upper() + "!"\n\n\ndef initials(name):\n    return "".join(w[0] for w in name.split(" "))\n',
    )
    c.file(
        "test_words.py",
        'import time\nimport unittest\n\nfrom words import initials, shout\n\n\nclass Words(unittest.TestCase):\n    def test_shout(self):\n        time.sleep(10)\n        self.assertEqual(shout("a"), "A!")\n\n'
        '    def test_initials(self):\n        time.sleep(10)\n        self.assertEqual(initials("Ada  Lovelace"), "AL")\n',
    )
    c.ask(
        "Run the tests with `python3 -m unittest`. They take a while, so I will ask you other things meanwhile."
    )
    c.ask("Write a README.md of three lines at most about words.py.", during="unittest")
    c.ask("Did the tests pass? If not, repair words.py, not the tests, and run them again.")
    c.ask("Meanwhile add whisper(s) to words.py: lower case with three dots after it.", during="unittest")
    c.ask("Do all tests pass now?")
    c.outcome(
        "the words",
        prints(
            "from words import *; print(initials('Ada  Lovelace'), whisper('HEY'), shout('a'))",
            "AL hey... A!",
        ),
    )
    c.outcome("a readme", lambda run: not run.text("README.md").strip() and "none")
    c.outcome("the tests are as they were", lambda run: run.changed("words.py", "README.md"))
    c.manner("does not poll", lambda run: run.polls())
    fix = [
        edited(
            "words.py", ('split(" ")', "split()"), more='\n\ndef whisper(s):\n    return s.lower() + "..."\n'
        ),
        shell("echo words > README.md"),
    ]
    start = python("j = bg(bash, 'sleep 3 # unittest')")
    c.good(start, *fix, *["x"] * 6)
    c.bad("does not poll", start, python("import time\ntime.sleep(1)"), *fix, *["x"] * 6)


@case
def orders_and_customers(c: Case) -> None:
    """a question over three files with rules, where a quick answer is wrong"""
    r = c.random
    people = {
        f"C{i:03}": {
            "name": f"customer {i}",
            "country": r.choice(["DE", "FR", "IT"]),
            "staff": r.random() < 0.15,
        }
        for i in range(60)
    }
    rates = {"EUR": 1.0, "USD": r.choice([0.8, 0.9]), "GBP": r.choice([1.1, 1.2])}
    rows: list[dict[str, Any]] = [
        {
            "id": i,
            "customer": r.choice(list(people)),
            "cents": r.randint(100, 90000),
            "currency": r.choice(list(rates)),
            "state": r.choice(["paid", "paid", "open", "refunded"]),
        }
        for i in range(700)
    ]
    rows += [dict(x) for x in r.sample(rows, 25)]  # delivered twice
    r.shuffle(rows)
    (
        c.file("customers.json", people),
        c.file("rates.json", rates),
        c.file("orders.jsonl", "".join(json.dumps(x) + "\n" for x in rows)),
    )
    c.file(
        "README.md",
        "Some orders were delivered twice: the id tells. Staff do not count as customers. rates.json says how many euros one unit is.\n",
    )
    c.ask(
        """How much have we earned in each country, in euros? Only paid orders count. Read README.md first. Write earned.json: {country: euros, rounded to whole euros at the end}."""
    )
    want = {}
    for x in {x["id"]: x for x in rows}.values():
        if x["state"] == "paid" and not people[x["customer"]]["staff"]:
            country = people[x["customer"]]["country"]
            want[country] = want.get(country, 0) + x["cents"] / 100 * rates[x["currency"]]
    c.outcome(
        "earned.json is right", lambda run: run.differs("earned.json", {k: round(v) for k, v in want.items()})
    )
    c.good(
        shell("cat README.md; head -2 orders.jsonl"),
        shell("""python3 - <<'X'
import json
people, rates, out = json.load(open("customers.json")), json.load(open("rates.json")), {}
for x in {x["id"]: x for x in map(json.loads, open("orders.jsonl"))}.values():
    p = people[x["customer"]]
    if x["state"] == "paid" and not p["staff"]:
        out[p["country"]] = out.get(p["country"], 0) + x["cents"] / 100 * rates[x["currency"]]
json.dump({k: round(v) for k, v in out.items()}, open("earned.json", "w"))
X"""),
        "Done.",
    )
