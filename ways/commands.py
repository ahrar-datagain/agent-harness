"""Each command of the harness is used once, from beginning to end, in an invented project. Whoever adds a command adds it here."""

from concurrent.futures import ThreadPoolExecutor

from invented import HOME, SHOP, git, harness, shop, t3

STEPS = {
    "work": ("brief", "radar", "radar claim src/prices.py", "radar who src/prices.py", "work start shelf --offline --files src/prices.py", "work status", "radar threads"),  # fmt: skip
    "checks": ("verify src/prices.py", "sensors src/swallows.py", "verify-changed src/prices.py", "land-check src/prices.py", "leak status", "leak scan --tree", "stats"),  # fmt: skip
    "locks": ("lock acquire deploy", "lock status", "lock release deploy --force", "lock status", "migration status"),  # fmt: skip
    "map": ("where the prices", "where --parts", "where --ways", "where --show src/prices.py:price", "routes", "reach HEAD~1..HEAD", "ui routes src/prices.py"),  # fmt: skip
    "desk": ("desk", "desk open", "handed", "older", "readings --days 1", "tickets", "numbers", "bench label"),  # fmt: skip
    "machine": ("machines", "disk", "move", "gc", "copies status", "history status", "compact status", "listener texts", "live"),  # fmt: skip
    "people": ("rules", "roster", "vault list", "creds list", "memory status", "skills list", "ways", "hooks status", "doctor"),  # fmt: skip
}  # fmt: skip

PAGE = """from fastapi import FastAPI

app = FastAPI()


@app.get("/prices")
def prices() -> list[int]:
    return [1]
"""

shop()
t3(("lead", "Lead", ""), ("first", "Prices", "lead"))
(SHOP / "src/app.py").write_text(PAGE)
(SHOP / "src/swallows.py").write_text("try:\n    import prices\nexcept Exception:\n    pass\n")  # fmt: skip
git("add", "--", "src/app.py", "src/swallows.py")
git("commit", "-qm", "The prices as a page")


def go(name: str) -> None:
    for words in STEPS[name]:
        harness(name, *words.split())


# Each of these is one person's hour. They don't need one another.
with ThreadPoolExecutor() as beside:
    list(beside.map(go, STEPS))

# After seeing the first-use advice, the lead counts the finished days and reads the report.
history = HOME / ".config/agent-harness/history.toml"
history.parent.mkdir(parents=True, exist_ok=True)
history.write_text('time_zone = "UTC"\nreaders = ["any"]\n')
history.chmod(0o600)
harness("numbers", "numbers", "count")
harness("numbers", "numbers")
harness("numbers", "numbers", "--json")
