"""What the ways of this repository share: an invented home with a small project in it, and the harness of this checkout in there.

Each way is a program that does something from beginning to end and leaves in $OUT what came out. None of them says what is right."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOME, OUT = Path(os.environ["HOME"]), Path(os.environ["OUT"])
ROOT = Path(__file__).resolve().parent.parent
SHOP, TREES = HOME / "Documents/shop", HOME / ".t3/worktrees/shop"
KEPT = HOME.parent / f"{HOME.name}-kept"
"""A copy of the home after `day`. With `back` the home is that again."""
NOW = "2026-12-25T01:00:00.000Z"
ENV = os.environ | {
    "PATH": f"{HOME}/.local/bin:{os.environ['PATH']}",
    "HARNESS_COLOPHON_BIN": "/bin/false",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONHASHSEED": "0",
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


def t3(*threads: tuple[str, str, str], own: str = "") -> Path:
    """A T3 with these threads: name, title, and who has started it. `own`: which of them has a checkout of its own."""
    store = HOME / ".t3/userdata/statev2.sqlite"
    store.parent.mkdir(parents=True)
    (store.parent / "environment-id").write_text("environment-here")
    db = sqlite3.connect(store)
    db.executescript((ROOT / "ways/t3_tables.sql").read_text())
    put(db, "projection_projects", project_id="p", title="Shop", workspace_root=str(SHOP))  # fmt: skip
    turn = {"startedAt": NOW, "modelSelection": {"instanceId": "claudeAgent", "model": "claude-opus-5-6"}}  # fmt: skip
    if own:
        git("worktree", "add", "-qb", f"t3/{own}", str(TREES / own), "main")
    for name, title, by in threads:
        at = str(TREES / name if name == own else SHOP)
        payload = {"id": f"mcp:{name}", "projectId": "p", "title": title, "worktreePath": at, "providerInstanceId": "claudeAgent"}  # fmt: skip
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


def back() -> None:
    """The home is again what it was after `day`. Only what differs is written, so that it can be done hundreds of times."""

    def its(file: str) -> tuple[int, ...]:
        about = os.stat(file)
        return about.st_mode, about.st_size, about.st_mtime_ns

    def copy(a: str, b: str) -> None:
        if not os.path.exists(b) or its(a) != its(b):
            Path(b).unlink(missing_ok=True)
            shutil.copy2(a, b)

    for one in [*HOME.rglob("*")][::-1]:
        if not os.path.lexists(KEPT / one.relative_to(HOME)):
            one.rmdir() if one.is_dir() else one.unlink()
    shutil.copytree(KEPT, HOME, copy_function=copy, dirs_exist_ok=True)


def tells() -> dict[str, Any]:
    """What this machine tells the others after a look."""
    from harness_core import neighbours, neighbours_list, neighbours_look, paths

    neighbours_look.look(paths.resolve(), asked=())
    with neighbours.opened(paths.resolve().state) as db:
        its = neighbours_list.own(db, "environment-here")
    return {name: said for name, (_, said) in its.items()}


def comes(whose: str, state: Path, its: dict[str, Any]) -> None:
    """A machine tells its list to the one that has this state."""
    from harness_core import neighbours, neighbours_list

    now = time.time()
    rows = [[whose, name, int(now * 1e6), 0, neighbours_list.packed(said, now).hex()] for name, said in its.items()]  # fmt: skip
    with neighbours.writing(state) as db:
        neighbours_list.take_in(db, rows, whose, "", now)
        db.execute("DELETE FROM machines WHERE id = ?", (whose,))
        put(db, "machines", id=whose, name=whose.rpartition("-")[2], first=now, heard=now)  # fmt: skip


def day(ask: Callable[[str, str], object]) -> None:
    """The shop on a working day: a lead with two threads, one in a checkout of its own, unfinished files, settings, hooks of ours and of
    somebody else, what they have claimed, asked, handed in and noted, and another machine that says the same. `ask` gives a command to
    the harness as one of them."""
    from harness_core import paths

    shop()
    t3(("lead", "LEAD · the shop", ""), ("first", "PRICE TAGS · with tax", "lead"), ("helper", "ORDER LIST · loads at once", "lead"), own="helper")  # fmt: skip
    room = "cores=2 memory_gb=4 disk_gb=5 max_load=64 keep_idle_cores='off' max_disk_wait='off' keep_free_memory_gb=1 keep_free_disk_gb=1 only_on_cpus='off' pause_file='off' end=true"  # fmt: skip
    far = "ssh='far.invalid' folder='~/runs' python='python3' uv='uv' checkouts=['~/Documents']"  # fmt: skip
    hook = HOME / ".local/share/agent-harness/hook.sh"
    ours = [{"hooks": [{"type": "command", "command": f"sh {hook} agent-harness"}]}]
    hooks = json.dumps({"hooks": {"PreToolUse": ours, "SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}, *ours]}})  # fmt: skip
    for name, text in {
        ".config/agent-harness/host.toml": f"[machines.far]\n{far}\n[room]\n{room}\n".replace(" ", "\n"),
        ".config/agent-harness/history.toml": "readers=['any']\ntime_zone='UTC'\n",
        ".claude/settings.json": hooks,
        ".codex/hooks.json": hooks,
        f".claude/projects/{re.sub('[^A-Za-z0-9]', '-', str(SHOP))}/memory/MEMORY.md": "",
        str(hook): "cat >/dev/null\necho '{}'\n",
        "bin/ssh": "#!/bin/sh\nexit 255\n",
        "report.md": "".join(f"### HIGH: {what}\nWhere: src/prices.py:2 in main\nWhen: every order\n\n" for what in ("the sum is wrong", "the tax is added twice")),
        str(SHOP / "src/open.py"): "OPEN = 1\n",
        str(SHOP / "new/plan.py"): "PLAN = 1\n",
    }.items():  # fmt: skip
        (HOME / name).parent.mkdir(parents=True, exist_ok=True)
        (HOME / name).write_text(text)
        (HOME / name).chmod(0o700)
    ENV["PATH"] = f"{HOME / 'bin'}:{ENV['PATH']}"
    os.environ.update(ENV)
    fact = "memory add --type project --name {0} --description 'What we know of {0}' --body-file ../../report.md"  # fmt: skip
    for me, said in (
        ("first", "radar claim src/prices.py --goal 'Prices with tax'"),
        ("first", "migration next"),
        ("first", fact.format("prices")),
        ("first", fact.format("taxes")),
        ("helper", "desk say 'Which list comes first?' --word 'Orders or prices?' --until-then 'I do the orders'"),
        ("helper", "desk say 'The list opens at once.' --ready --asked 'Open it within one second.' --seen 'It opened in 0.2 s.' --not-done nothing --different nothing --people 'The list is there at once.'"),
        ("lead", "older add ../../report.md"),
        ("lead", "copies write"),
        ("lead", "history write"),
        ("lead", "numbers count"),
    ):  # fmt: skip
        ask(me, said)
    comes("environment-far", paths.resolve().state, tells())
    shutil.copytree(HOME, KEPT)
