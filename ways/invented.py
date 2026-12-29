"""What the ways of this repository share: an invented home with a small project in it, and the harness of this checkout in there.

Each way is a program that does something from beginning to end and leaves in $OUT what came out. None of them says what is right."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

HOME, OUT = Path(os.environ["HOME"]), Path(os.environ["OUT"])
ROOT = Path(__file__).resolve().parent.parent
SHOP = HOME / "Documents/shop"
NOW = "2026-12-25T01:00:00.000Z"
ENV = os.environ | {
    "HARNESS_COLOPHON_BIN": "/bin/false",
    "PYTHONDONTWRITEBYTECODE": "1",
    **{
        f"GIT_{who}_{what}": said
        for who in ("AUTHOR", "COMMITTER")
        for what, said in (("NAME", "a"), ("EMAIL", "a@example.org"))
    },  # fmt: skip
}
"""The real ticket program has a sign-in on some machines, so none is used here."""


def git(*words: str, at: Path = SHOP) -> None:
    subprocess.run(["git", *words], cwd=at, env=ENV, check=True, capture_output=True)


def note(name: str, said: str) -> None:
    """One more answer in $OUT."""
    with (OUT / f"{name}.txt").open("a") as file:
        file.write(said.rstrip("\n") + "\n")


def harness(
    name: str, *words: str, me: str = "mcp:first", text: str = "", at: Path = SHOP
) -> str:
    """Call the harness as somebody at a shell would, and keep what it says under this name."""
    program = [sys.executable, "-m", "harness_cli", *words]
    env = ENV | {"T3CODE_THREAD_ID": me}
    done = subprocess.run(program, cwd=at, env=env, input=text, capture_output=True, text=True, timeout=90)  # fmt: skip
    note(name, f"$ harness {' '.join(words)}\n{done.stdout}{done.stderr}[{done.returncode}]\n")  # fmt: skip
    return done.stdout


def shop() -> None:
    """A project with twenty migrations, a published line and a branch of somebody at work."""
    versions = SHOP / "alembic/versions"
    versions.mkdir(parents=True)
    for n in range(1, 21):
        migration(n)
    (SHOP / "src").mkdir()
    (SHOP / "pyproject.toml").write_text('[project]\nname = "shop"\nversion = "1"\n')
    (SHOP / "src/prices.py").write_text("def price(n: int) -> int:\n    return n * 3\n")  # fmt: skip
    git("init", "-qb", "main")
    git("add", ".")
    git("commit", "-qm", "First version")
    hub = HOME / "hub.git"
    git("init", "-q", "--bare", str(hub), at=HOME)
    git("remote", "add", "origin", str(hub))
    git("push", "-qu", "origin", "main")
    git("remote", "set-head", "origin", "main")
    git("switch", "-qc", "mine")


def migration(n: int, before: int | None = None) -> Path:
    file = SHOP / f"alembic/versions/{n:04}_a.py"
    down = before if before is not None else n - 1
    file.write_text(f'revision = "{n:04}"\ndown_revision = {json.dumps(f"{down:04}") if down else None}\n')  # fmt: skip
    return file


def t3(*threads: tuple[str, str, str]) -> Path:
    """A T3 with these threads: name, title, and who has started it."""
    store = HOME / ".t3/userdata/statev2.sqlite"
    store.parent.mkdir(parents=True)
    (store.parent / "environment-id").write_text("environment-here")
    db = sqlite3.connect(store)
    db.executescript((ROOT / "ways/t3_tables.sql").read_text())
    put(db, "projection_projects", project_id="p", title="Shop", workspace_root=str(SHOP))  # fmt: skip
    turn = {"startedAt": NOW, "modelSelection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6"}}  # fmt: skip
    for name, title, by in threads:
        payload = {"id": f"mcp:{name}", "projectId": "p", "title": title, "worktreePath": str(SHOP), "providerInstanceId": "claudeAgent"}  # fmt: skip
        put(db, "orchestration_v2_projection_threads", thread_id=f"mcp:{name}", project_id="p", title=title, payload_json=json.dumps(payload))  # fmt: skip
        put(db, "orchestration_v2_projection_runs", run_id=f"run-{name}", thread_id=f"mcp:{name}", ordinal=1, status="running", payload_json=json.dumps(turn))  # fmt: skip
        who = {"createdBy": "agent", "senderThreadId": f"mcp:{by}"} if by else {"createdBy": "user"}  # fmt: skip
        put(db, "orchestration_v2_projection_messages", message_id=f"first-{name}", thread_id=f"mcp:{name}", role="user", payload_json=json.dumps({"text": "Go", **who}))  # fmt: skip
    db.commit()
    db.close()
    return store


def put(db: sqlite3.Connection, table: str, **row: object) -> None:
    """A row with what is known, and something for each column that wants a value."""
    for _, name, kind, needed, usual, _ in db.execute(f"PRAGMA table_info({table})"):
        if name not in row and (name.endswith("_at") and needed or needed and usual is None):  # fmt: skip
            row[name] = NOW if name.endswith("_at") else 0 if "INT" in kind else ""
    known = {column[1] for column in db.execute(f"PRAGMA table_info({table})")}
    row = {name: value for name, value in row.items() if name in known}
    marks = ", ".join("?" * len(row))
    db.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES({marks})", [*row.values()])  # fmt: skip
