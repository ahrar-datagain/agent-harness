"""A change is looked at before it's committed: a good one passes, also when it is asked again, a swallowed error, a query in a loop, a key, an excuse in a comment, a mark that allows nothing and a file that another machine would lack are found. A loop over two names in the code passes."""

from invented import SHOP, git, harness, shop

shop()
(SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 4\n")
harness("1-good", "verify-changed", "src/prices.py")
harness("1-good", "verify-changed", "src/prices.py")
harness("1-good", "land-check", "src/prices.py")
git("commit", "-qam", "Prices go up")
(SHOP / "src/orders.py").write_text(
    "import time\n\n\ndef load(db, ids):\n    out = []\n    for one in ids:\n        out.append(db.execute('SELECT * FROM orders WHERE id = ?', (one,)).fetchone())\n    return out\n"
    "\n\ndef paid(db, one, until):\n    while time.monotonic() < until:\n        if db.execute('SELECT 1 FROM paid WHERE id = ?', (one,)).fetchone():\n            return True\n        time.sleep(0.2)\n    return False\n"
    "\n\ndef empty(db):\n    for table in ('orders', 'paid'):\n        db.execute(f'DELETE FROM {table}')\n"
)
(SHOP / "src/quiet.py").write_text("try:\n    import prices\nexcept Exception:\n    pass\n")  # fmt: skip
harness("2-faults", "verify-changed", "src/orders.py", "src/quiet.py")
harness("2-faults", "sensors", "src/orders.py", "src/quiet.py")
(SHOP / "src/key.py").write_text(f'KEY = "AKIA{"QYLPMN5HFIQR7XYA"}"\n')
git("add", ".")
git("commit", "-qm", "Orders")
harness("3-keys", "leak", "scan", "--range", "origin/main..HEAD")
harness("4-reach", "reach", "origin/main..HEAD")
(SHOP / "src/wait.py").write_text(
    "def total(n: int) -> int:\n    # Wait a little, the other side is slow today.\n    return n  # noqa: RET504\n"
)
harness("5-comments", "verify-changed", "src/wait.py")
harness("5-comments", "verify-changed", "--fix", "src/wait.py")
MANY = [f"src/many{n}.py" for n in range(5)]
for name in MANY:
    (SHOP / name).write_text("def many(n: int) -> int:\n" + "    # The tax is rounded down since 2019.\n    n += 1\n" * 9 + "    return n\n")  # fmt: skip
harness("5-comments", "verify-changed", *MANY)
harness("5-comments", "verify-changed", "--json", MANY[0])
git("add", *MANY)
git("commit", "-qm", "Many")
for name in MANY:
    (SHOP / name).write_text((SHOP / name).read_text().replace("return n", "return -n"))
harness("5-comments", "verify-changed", "--fix", *MANY)
MARK = "    # harness: allow-loop-io a few at most\n"
(SHOP / "src/mark.py").write_text(
    f"def load(db, ids):\n    for one in ids:\n    {MARK}        db.execute('SELECT ?', (one,))\n"
    f"\n\ndef all_of(db, ids):\n{MARK}    return db.execute('SELECT * FROM json_each(?)', (ids,))\n"
)
harness("7-marks", "verify-changed", "src/mark.py")
(SHOP / "src/nap.py").write_text("import time\n\n\ndef nap() -> None:\n    time.sleep(5)\n")  # fmt: skip
git("add", "src/nap.py")
git("commit", "-qm", "Wait for the other side")
(SHOP / "src/nap.py").write_text("def nap() -> None:\n    return None\n")
git("commit", "-qm", "Wait for nothing", "--", "src/nap.py")
RULE = SHOP.parent / "nap.yml"
RULE.write_text(
    "id: no-fixed-wait\nlanguage: python\nmessage: A fixed wait hides what it waits for.\nnote: Wait for the thing itself.\nrule: {pattern: time.sleep($N)}\n"
)
harness("6-rule", "older", "rule", str(RULE))
harness("6-rule", "older", "rule", str(RULE), "--looked", "0")
(SHOP / "src/late.py").write_text("import time\n\ntime.sleep(3)\n")
harness("6-rule", "verify-changed", "src/late.py")
(SHOP / ".harness.toml").write_text('[travels]\nthere = ["src/there.py:CODE"]\n')
(SHOP / "src/there.py").write_text('CODE = ("there",)\n\n\ndef cost(n: int) -> int:\n    from prices import price\n\n    return price(n)\n')  # fmt: skip
harness("7-travels", "verify-changed", "src/there.py")
(SHOP / "src/there.py").write_text((SHOP / "src/there.py").read_text().replace('("there",)', '("there", "prices")'))  # fmt: skip
harness("7-travels", "verify-changed", "src/there.py")
(SHOP / ".harness-sensors.json").write_text('{"strict_python_comments": true}')
(SHOP / "src/prices.py").write_text('"""Prices."""\nRATE = 4\n"""The rate."""\n')
harness("8-strings", "verify-changed", "src/prices.py")
