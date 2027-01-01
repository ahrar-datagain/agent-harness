import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

import vault_request
from invented import HOME, ROOT, SHOP, git, harness, shop, t3

from harness_core import own_changes

ABOUT = "Each command of the harness is used once, from beginning to end, in an invented project."

STEPS = {
    "work": ("brief", "radar", "radar claim src/prices.py", "radar who src/prices.py", "work status", "radar threads"),
    "checks": (
        "verify src/prices.py",
        "sensors src/swallows.py",
        "verify-changed src/prices.py",
        "land-check src/prices.py",
        "leak status",
        "leak scan --tree",
    ),
    "locks": ("lock acquire deploy", "lock status", "lock release deploy --force", "lock status", "migration status"),
    "map": (
        "where the prices",
        "where --files",
        "where --parts",
        "where --ways",
        "where --ways --ticket SHOP-7",
        "where --show src/prices.py:price",
        "where --show src/app.py:",
        "reach HEAD~1..HEAD",
        "ui routes src/prices.py",
    ),
    "desk": ("desk", "desk open", "handed", "older", "readings --days 1", "tickets", "numbers", "bench label"),
    "machine": ("machines", "disk", "move", "gc", "copies status", "history status", "compact status", "listener texts", "live"),
    "people": ("rules", "roster", "vault list", "creds list", "memory status", "ways", "ways last", "hooks loss status", "doctor"),
}

PAGE = """from fastapi import FastAPI

app = FastAPI()


@app.get("/prices")
def prices() -> list[int]:
    return [1]


if __name__ == "__main__":
    from uvicorn import run
    run(app)
"""

shop()
harness(
    "people",
    "skills",
    "install",
    "--dry-run",
    "--home",
    f"claude={HOME}/.claude/skills",
    at=ROOT,
)
t3(("lead", "Lead", ""), ("first", "Prices", "lead"))
(SHOP / "src/app.py").write_text(PAGE)
(SHOP / "src/swallows.py").write_text("try:\n    import prices\nexcept Exception:\n    pass\n")
git("add", "--", "src/app.py", "src/swallows.py")
git("commit", "-qm", "The prices as a page")


def go(name: str) -> None:
    for words in STEPS[name]:
        harness(name, *words.split())


def reconcile() -> None:
    from invented import ENV, ROOT, put

    home = SHOP.parent / "quiet"
    source = home / "userdata/statev2.sqlite"
    source.parent.mkdir(parents=True)
    now = datetime.now(UTC).isoformat()
    run = {"startedAt": now, "activeAttemptId": "attempt", "modelSelection": {"instanceId": "local", "model": "alpha"}}
    turn = {"model": "alpha", "turnTokenUsage": {"models": ["alpha"]}}
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript((ROOT / "ways/t3_tables.sql").read_text())
        put(db, "effect_sql_migrations", migration_id=164, name="runs")
        put(db, "orchestration_v2_projection_threads", thread_id="prices", project_id="shop", payload_json="{}")
        put(
            db,
            "orchestration_v2_projection_runs",
            run_id="one",
            thread_id="prices",
            ordinal=1,
            status="completed",
            requested_at=now,
            completed_at=now,
            payload_json=json.dumps(run),
        )
        put(
            db,
            "orchestration_v2_projection_provider_turns",
            provider_turn_id="turn",
            thread_id="prices",
            run_attempt_id="attempt",
            ordinal=1,
            status="completed",
            payload_json=json.dumps(turn),
        )
    with patch.dict(ENV, T3CODE_HOME=str(home), XDG_STATE_HOME=str(home / "state")):
        harness("reconcile", "roster", "sync")
        shutil.copyfile(source, source.with_suffix(".copy")).replace(source)
        harness("reconcile", "roster", "reconcile")
        harness("reconcile", "roster", "reconcile", "--apply", "--json")
        harness("reconcile", "roster", "sync")


reconcile()
vault_request.run()

with ThreadPoolExecutor() as beside:
    list(beside.map(go, STEPS))

history = HOME / ".config/agent-harness/history.toml"
history.parent.mkdir(parents=True, exist_ok=True)
history.write_text('time_zone = "UTC"\nreaders = ["any"]\n')
history.chmod(0o600)
harness("numbers", "numbers", "count")
harness("numbers", "numbers")
harness("numbers", "numbers", "--json")

history.with_name("rules.md").write_text(
    "# General rules\n\n## Work\n\n- Work by path.\n  <!-- why: shared files | whose: the owner -->\n\n"
    "- Check which files the other writer owns.\n  <!-- why: overlapping changes | whose: the lead | when: delegate, edit -->\n\n<!-- end -->\n"
)
history.with_name("starts.toml").write_text(f'provider = "codex"\nuntil = 2099-01-01T00:00:00+05:30\n[repos]\n"{own_changes.identity(SHOP)}" = "Shop"\n')
harness("rules", "rules", "show", "--for", "codex")
harness("rules", "rules", "show", "--for", "leads")
harness("rules", "rules", "why", "other writer")
