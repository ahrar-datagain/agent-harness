"""The tables of the real T3, for every T3 that a test only pretends.

`t3_tables.sql` holds how they are built, as the T3 in use builds them: the structure alone, never a row. Tests that made
up tables of their own were green against a T3 that does not exist. Once T3 builds them in
another way, write the file anew on a machine where that T3 runs, and look at what has changed:

    uv run python -m tests.t3_tables
"""

import os
import pwd
import re
import sqlite3
import sys
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, Final

import harness_core
from harness_core import places, threads

FILE: Final = Path(__file__).with_suffix(".sql")
# In a column of its own, or as the end of a longer name: `orchestration_v2_projection_threads`, `{_RUNS}_thread_status_idx`.
_NAMES: Final = re.compile(r"\w+")
_HEAD: Final = "-- How the T3 in use builds the tables that the harness reads. Written by `python -m tests.t3_tables`, not by hand.\n"

NO_T3: Final = 5

type Shape = Mapping[str, object]


def real() -> Path:
    """The store of the T3 on this machine. A test has another home, so this asks the system."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".t3/userdata/statev2.sqlite"


def shape(db: sqlite3.Connection) -> Shape:
    """Each table that the harness reads, with its columns, and each index that it names or that refuses a row."""
    core = Path(str(harness_core.__file__)).parent
    named = {word for one in core.rglob("*.py") for word in _NAMES.findall(one.read_text())}  # fmt: skip
    rows = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
    ).fetchall()
    tables = {name for kind, name, _, _ in rows if kind == "table" and name in named}
    found: dict[str, object] = {}
    for table in tables:
        # The order is another one if T3 was updated from an older version there.
        columns = db.execute(f"PRAGMA table_info({table})").fetchall()
        found[table] = {name: tuple(more) for _, name, *more in columns}
    for kind, name, table, sql in rows:
        used = name in named or name.removeprefix(table) in named
        if kind == "index" and table in tables and (used or "UNIQUE" in sql):
            found[name] = " ".join(sql.split())
    return found


def pretended() -> str:
    """What builds them in a pretended T3. T3 itself fills every column that has to have something. A test only says what it
    is about, and the rest is empty."""

    def filled(found: re.Match[str]) -> str:
        return f"{found[0]} DEFAULT {'0' if found[1] == 'INTEGER' else "''"}"

    kind = r"\b(TEXT|INTEGER|REAL) NOT NULL(?! DEFAULT| UNIQUE)"
    return re.sub(kind, filled, FILE.read_text())


def make(db: sqlite3.Connection) -> None:
    db.executescript(pretended())


# ---- What the tests of the readings pretend -------------------------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS orchestration_v2_projection_subagents(
 subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, origin TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT, payload_json TEXT NOT NULL)
"""
TURNS = """
CREATE TABLE IF NOT EXISTS orchestration_v2_projection_provider_turns(
 provider_turn_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, run_attempt_id TEXT, payload_json TEXT)
"""
ATTEMPT = """
CREATE INDEX IF NOT EXISTS orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id)
"""
INDEX = """
CREATE INDEX IF NOT EXISTS orchestration_v2_projection_subagents_thread_idx
 ON orchestration_v2_projection_subagents(thread_id, started_at, subagent_id)
"""
ASTRA = {"providerInstanceId": "codex", "model": "gpt-6.3-astra", "options": {"reasoningEffort": "xhigh"}}  # fmt: skip
NEON = {"providerInstanceId": "antigravity", "model": "gemini-4-neon", "options": {"thought_level": "xhigh"}}  # fmt: skip


class Room:
    """Who has room, as `places` says it: whom the lead has named, then Gemini, then Codex. `full` are the ones that have none."""

    def __init__(self) -> None:
        self.full: set[str] = set()
        self.until = 0.0

    def reader(self, _config: object, _repo: str, *, prefer: Any, wrote: Any, may: Any, avoid: Any, now: float, project: str) -> places.Place:  # fmt: skip
        for who_ in filter(None, (prefer, NEON, ASTRA)):
            machine, who = str(who_.get("environmentId", threads.machine())), str(who_["providerInstanceId"])  # fmt: skip
            target = {key: who_[key] for key in ("providerInstanceId", "model", "options") if key in who_}  # fmt: skip
            if who not in {*wrote, *self.full} and (machine, who) not in avoid and may(target):  # fmt: skip
                return places.Place(machine, "project", target, 0, "", "kept")
        return places.Place("", "", {}, self.until, "nobody has room")


def verdict(id_: str, word: str, tip: str, *open_: str) -> str:
    return "\n".join(["I have looked at all of it.", "", f"VERDICT {id_} {word} {tip}", *open_])  # fmt: skip


def main(args: list[str]) -> int:
    """Write the file anew, or with `--check` say what is built in another way there. Of the real T3 only that is read."""
    path = real()
    if not path.with_name(f"{path.name}-shm").exists():
        print("No T3 runs on this machine.")
        return NO_T3
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        there = shape(db)
        rows = db.execute(
            "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type = 'index', name"
        ).fetchall()
    if "--check" not in args:
        said = [" ".join(sql.split()) + ";\n" for name, sql in rows if name in there]
        FILE.write_text(_HEAD + "".join(said))
        return 0
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(FILE.read_text())
        here = shape(db)
    other = [one for one in sorted(there.keys() | here.keys()) if there.get(one) != here.get(one)]  # fmt: skip
    for one in other:
        print(f"{one}\n  T3:    {there.get(one)}\n  tests: {here.get(one)}")
    return int(bool(other))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
