"""Everything that an everyday answer reads is broken: each file is closed once, all of them lack something once, and once all of it comes
from a newer version. What comes out is each answer that then breaks itself, or loses something: what is closed without a word, or what is
still good. Nobody lists the files: Python says what an answer opens. What only an invented byte brings about stands there every time and
is known. A new line is a new mistake."""

import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from functools import partial
from pathlib import Path
from typing import Any

for N in range(3):
    if not os.fork():
        break
else:
    sys.exit(any([os.wait()[1] for _ in range(3)]))
os.environ["HOME"] += f"/{N}/home"
Path.home().mkdir(parents=True)

from invented import HOME, KEPT, SHOP, TREES, back, comes, day, note, put, tells  # noqa: E402  # fmt: skip

import harness_cli  # noqa: E402
from harness_core import desk, listener_work, paths, processes, stays, version_there  # noqa: E402  # fmt: skip

stays.load("harness_core", "harness_cli")
processes.apart = lambda command, **_: subprocess.Popen(command if "import make" in str(command) else ["true"])  # fmt: skip
"""Nothing goes on here once an answer is over, except the map that `harness where` waits for."""
SAID, FILES = HOME.parent / "said", list[Path]()
BROKE = re.compile("internal_error|Traceback|itself broke")
SAYS_SO = re.compile(r"can.?t|could ?n.t|could not|unread|unknown|not (be )?read|denied|damaged|invalid|missing|unset|nobody (can|knows)|unavailable|Error", re.I)  # fmt: skip


def call(me: str, asked: str | Callable[[], object]) -> tuple[list[str], list[Path]]:
    """The lines that it says and the files that it reads, in a fork of this program, so that nothing has to be loaded again."""
    if not (child := os.fork()):
        signal.alarm(30)
        os.environ["T3CODE_THREAD_ID"] = f"mcp:{me}"
        os.chdir(TREES / me if me == "helper" else SHOP)
        file, seen = os.open(SAID, os.O_RDWR | os.O_CREAT | os.O_TRUNC), set[Any]()
        os.dup2(file, 1)
        os.dup2(file, 2)
        sys.addaudithook(lambda event, args: seen.add(args[0]) if event in ("open", "sqlite3.connect") else None)  # fmt: skip
        with suppress(SystemExit):
            sys.argv = ["harness", *shlex.split(asked if isinstance(asked, str) else "")]  # fmt: skip
            harness_cli.main() if isinstance(asked, str) else asked()
        names = [os.fsdecode(one) for one in seen if not isinstance(one, int | None)]
        print("\0", *names, *map(os.path.abspath, names), "", sep="\n", flush=True)
        os._exit(0)
    os.waitpid(child, 0)
    text, ended, names = SAID.read_text().replace(str(HOME), "~").partition("\0")
    text = re.sub(r"\b[0-9a-f]{7,64}\b|\d+(\.\d+)?", "#", text) + "\nTraceback" * (not ended)  # fmt: skip
    files = [one for one in FILES if str(one) in names or f"\n{one.name}\n" in names]
    return [*filter(None, map(str.strip, text.splitlines()))], files


def hears(event: str, **more: object) -> None:
    """What a hook tells an agent."""
    body = {"session_id": "first", "hook_event_name": event, "cwd": str(SHOP), **more}
    listener_work._does({"provider": "claude", "event": event, "env": {"T3CODE_THREAD_ID": "mcp:first"}}, json.dumps(body).encode(), lambda row: print(row.get("said") or ""))  # fmt: skip


def there() -> None:
    """What a lead reads on another machine after this one has looked."""
    comes("environment-here", HOME / "far", tells())
    world = desk.world(HOME / "far", "environment-far")
    print(world.trouble, *world.blind, *world.asks, *world.lines, *world.titles.values(), sep="\n")  # fmt: skip


def widen(data: Any, new: str) -> None:
    """Beside the last entry of each list and each table come others: each lacks one thing, or has a `new` word where a word stands."""
    its = [*data.values()] if isinstance(data, dict) else data if isinstance(data, list) else []  # fmt: skip
    for one in its:
        widen(one, new)
    if its and all(isinstance(one, dict) for one in its):
        more = [its[-1] | {name: new or None} for name, value in its[-1].items() if (isinstance(value, str) and value.isalpha() if new else value)]  # fmt: skip
        data.extend(more) if isinstance(data, list) else data.update((f"{[*data][-1][:-2]}{n:02}", one) for n, one in enumerate(more))  # fmt: skip


def breaks(files: list[Path], new: str) -> None:
    """Lists have entries that lack something, and settings end one line sooner. Or it all comes from a newer version, with a `new` word and
    one more column, and another machine tells of something that nobody here knows."""
    if new:
        widen(its := tells(), new)
        comes("environment-far", paths.resolve().state, its | {new: {}})
    for at in (HOME / one for one in files):
        if at.suffix == ".toml" and not new:
            at.write_text(at.read_text().rstrip().rpartition("\n")[0])
        elif at.suffix == ".json":
            widen(data := json.loads(at.read_text()), new)
            at.write_text(json.dumps(data))
        elif "sqlite" in at.suffix:
            with closing(sqlite3.connect(at)) as db, db:
                db.row_factory = sqlite3.Row
                for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*'").fetchall():  # fmt: skip
                    widen(rows := [dict(row) for row in db.execute(f"SELECT * FROM {table} LIMIT 1")], new)  # harness: allow-loop-io table by table  # fmt: skip
                    keys = [its["name"] for its in db.execute(f"PRAGMA table_info({table})") if its["pk"]]  # harness: allow-loop-io table by table  # fmt: skip
                    for n, one in enumerate(rows[1:]):
                        with suppress(sqlite3.Error):
                            put(db, table, **one | {key: f"{one[key]}{n}" if isinstance(one[key], str) else 10**6 + n for key in keys})  # fmt: skip
                    if new:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN zz TEXT NOT NULL DEFAULT 'new'")  # harness: allow-loop-io table by table  # fmt: skip


def gone(these: list[str], there: list[str]) -> list[str]:
    """Which of these lines aren't there any more, not even in other words. Of a word the first four letters count."""
    words = {*re.findall(r"\b\w{1,4}", " ".join(there))}
    return [one for one in these if len((its := {*re.findall(r"\b\w{1,4}", one)}) - words) > 0.3 * len(its)]  # fmt: skip


ANSWERS: dict[str, tuple[str, str | Callable[[], object]]] = {
    "another machine": ("first", there),
    "a new version": ("first", lambda: print(version_there.hooks(SHOP, skipped=(skipped := [])), skipped)),
    "a start": ("first", partial(hears, "SessionStart", source="startup")),
    "a start after a summary": ("first", partial(hears, "SessionStart", source="compact")),
    "a message": ("first", partial(hears, "UserPromptSubmit", prompt="Go on")),
    "a step": ("first", partial(hears, "PostToolBatch", tool_calls=[])),
}  # fmt: skip
for me, commands in {
    "lead": "desk, desk units, desk graph, desk open, work place The_list --files src/prices.py, gc, machines --details, gc --worktrees --branches --fix, copies status, history find prices, history status, numbers, numbers count, older, older add ../../report.md, tickets, handed, readings --days 1, hooks status, hooks loss status, disk, vault list, roster, rules, live, ways, move, listener texts",
    "first": "radar, brief, radar threads, migration status, work status, memory find prices, memory status, where the prices, lock status",
    "helper": "desk, radar who src/prices.py",
}.items():  # fmt: skip
    ANSWERS |= {f"{one} ({me})": (me, one) for one in commands.split(", ")}  # fmt: skip

day(call)
FILES += sorted(one.relative_to(KEPT) for one in KEPT.rglob("*") if one.is_file() and one.stat().st_size and not re.search(r"\.lock|/\.git(/|$)|-(wal|shm)$", str(one)))  # fmt: skip
for name, (me, asked) in [*ANSWERS.items()][N::3]:
    back()
    good, files = call(me, asked)
    cases = {f"{'/'.join(one.parts[-2:])} closed": partial(os.chmod, HOME / one, 0) for one in files}  # fmt: skip
    cases |= {"all of it lacks something": partial(breaks, files, ""), "all of it from a newer version": partial(breaks, files, "newer")}  # fmt: skip
    for what, happens in cases.items():
        back()
        happens()
        now, _ = call(me, asked)
        broke, lost = any(map(BROKE.search, now)), gone(good, now)
        if broke or lost:
            how = "breaks itself" if broke else "loses all" if lost == good else "loses something"  # fmt: skip
            says = "" if any(map(SAYS_SO.search, gone(now, good))) else " without a word"  # fmt: skip
            note(f"unread-{N}", re.sub(rf"{os.uname().nodename}|[0-9a-f]{{12,64}}", "#", f"{name} · {what}: {how}{says}"))  # fmt: skip
