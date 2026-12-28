"""A change is looked at before it's committed: a good one passes, a swallowed error, a query in a loop, a key and an excuse in a comment are found."""

from invented import SHOP, git, harness, shop

shop()
(SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 4\n")
harness("1-good", "verify-changed", "src/prices.py")
harness("1-good", "land-check", "src/prices.py")
git("commit", "-qam", "Prices go up")
(SHOP / "src/orders.py").write_text(
    "def load(db, ids):\n    out = []\n    for one in ids:\n        out.append(db.execute('SELECT * FROM orders WHERE id = ?', (one,)).fetchone())\n    return out\n"
)
(SHOP / "src/quiet.py").write_text("try:\n    import prices\nexcept Exception:\n    pass\n")  # fmt: skip
harness("2-faults", "verify-changed", "src/orders.py", "src/quiet.py")
harness("2-faults", "sensors", "src/orders.py", "src/quiet.py")
(SHOP / "src/key.py").write_text(f'KEY = "AKIA{"QYLPMN5HFIQR7XYA"}"\n')
git("add", ".")
git("commit", "-qm", "Orders")
harness("3-keys", "leak", "scan", "--range", "origin/main..HEAD")
harness("4-reach", "reach", "origin/main..HEAD")
harness("5-routes", "routes")
(SHOP / "src/wait.py").write_text(
    "def total(n: int) -> int:\n    # Wait a little, the other side is slow today.\n    return n  # noqa: RET504\n"
)
harness("6-comments", "verify-changed", "src/wait.py")
harness("6-comments", "verify-changed", "--fix", "src/wait.py")
