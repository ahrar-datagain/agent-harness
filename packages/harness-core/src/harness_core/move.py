"""One thread goes to another machine, with its code, its open work, its notes and its conversation.

Everything that can fail happens before the conversation leaves, and can be taken back. After that only names are changed
over there. Which side a thread is on is decided by T3's own state of the thread, never by our notes: `settle` asks T3 and
goes forward or back from there. So a move that was cut off anywhere is brought to an end by the next `harness move`.

The record of a move stays here afterwards. It says where the thread went and which commits were proven there, so whoever
clears old folders, or looks for a thread under its old address, finds it.
"""

import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime
from functools import partial
from hashlib import file_digest, sha256
from importlib import import_module
from io import BytesIO
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    credential_text,
    desk,
    files,
    hidden_files,
    host,
    locks,
    machines,
    migration_giver,
    move_code,
    move_rest,
    move_t3,
    move_there,
    neighbours,
    paths,
    radar,
    secret_files,
    t3_runs,
    who_hears,
    words,
)
from harness_core.actor import current_actor
from harness_core.errors import HarnessError
from harness_core.move_there import No, printable, read, run_git
from harness_core.processes import finish_group
from harness_core.trip import Machine

# How often the way is begun anew if somebody works in the folder just then.
_TRIES: Final = 5
_LINE_S: Final = 60.0
_NOTICE_S: Final = 20.0
# As long as the background may take to begin, and whoever has started it to let go.
_HANDS_S: Final = 60.0
_STORE_S: Final = 10.0  # As long as T3 may keep us from reading its store.
_PATIENCE_S: Final = 600.0
LOOK_S: Final = 1.0  # Between two looks at a thread that is not at rest yet.
_CARRY_S: Final = 1800.0
SPARE: Final = 1 << 30
GOES_ALONG: Final = " goes along as open work, and such files hold secrets"
# T3 sends no more of a conversation than this, the newest first.
_MOST_MESSAGES: Final = 2000
_LARGEST_TEXT: Final = 1 << 26

# One line that any Python understands. What we send after it needs ours.
_START: Final = (
    "import sys;f=sys.stdin.buffer;n=int(f.readline());c=f.read(n);v=sys.version_info[:2];"
    "exec(compile(c,'move_there','exec'),{'__name__':'__there__'}) if v>=(3,15) else "
    'print(\'{"no":"The Python over there is %d.%d, and a move needs 3.15. '
    "`python` in the [machines] part of host.toml here names it.\"}'%v)"
)

type Record = dict[str, Any]
type Say = Callable[[str], None]


class Unknown(No):
    """T3 has no such thread here."""


class CalledOff(No):
    """Somebody has taken the wish back while the thread was still working."""


class Incomplete(No):
    """The thread has left, and something over there is still open."""

    def __init__(self, why: str, record: Record) -> None:
        super().__init__(why)
        self.record = record


class Unreached(No):
    """The other machine did not answer. What it did until then is not known."""


# --- the other machine ------------------------------------------------------------------------------------------------


def target(config: paths.HarnessPaths, name: str) -> tuple[Machine, bool]:
    """The machine of this name in host.toml, and whether threads may go there without a click."""
    known = machines.load(config) if "machines" in host.settings(config) else {}
    if name not in known:
        have = ", ".join(sorted(known)) or "none"
        raise No(
            f"host.toml here knows no machine {name} (known: {have}). `docs/move.md` shows the lines it needs."
        )
    return machines.reach(known[name]), known[name].get(machines.CLICK) is True


_THERE: Final = Path(__file__).with_name("move_there.py").read_bytes()
"""What runs over there. Read together with this module, so that both are always of one version."""


def here(config: paths.HarnessPaths) -> str:
    """What people call this machine, for whoever arrives from it."""
    name = ""
    # Its own name for itself often says nothing to anybody. What the others call it, `neighbours` hears from them.
    with suppress(ImportError, AttributeError):
        name = import_module("harness_core.neighbours").name_here(config.state)
    return name or os.uname().nodename


def ask(
    name: str,
    machine: Machine,
    job: Mapping[str, Any],
    parts: Iterable[bytes] = (),
    *,
    seconds: float = _LINE_S,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """One job for the other machine, with our own code for it. It answers with a result or a sentence."""
    code = _THERE
    command = "exec " + shlex.join([machine.python, "-I", "-c", _START])
    process = subprocess.Popen(
        [*machine.reach, machine.shell or command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pipe, process.stdin = process.stdin, None
    assert pipe is not None

    def feed() -> None:
        # A line that breaks is seen by its answer, or by the lack of one.
        with suppress(OSError, ValueError), pipe:
            if machine.shell:
                pipe.write(f"{command}; exit 127\n".encode())
            pipe.write(f"{len(code)}\n".encode() + code)
            pipe.write(json.dumps({**job, "called": name}).encode() + b"\n")
            for part in parts:
                pipe.write(part)

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    out, err, until = b"", b"", time.monotonic() + seconds
    try:
        while True:
            try:
                out, err = process.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > until or (stop is not None and stop.is_set()):
                    raise Unreached(f"{name} did not answer in time.") from None
    finally:
        finish_group(process)
        feeder.join(5)
        for end in (process.stdout, process.stderr):
            if end is not None:
                end.close()
    try:
        said = json.loads(out.splitlines()[-1])
        if "no" in said:
            raise No(said["no"])
        return cast(dict[str, Any], said["ok"])
    except ValueError, LookupError, TypeError:
        why = (err.decode(errors="replace").strip().splitlines() or ["no answer"])[-1]
        raise Unreached(f"{name} can't be reached ({why[:200]}).") from None


# --- what T3 knows of a thread -----------------------------------------------------------------------------------------

_THREADS: Final = "orchestration_v2_projection_threads"
_RUNS: Final = "orchestration_v2_projection_runs"
_ACCOUNTS: Final = "orchestration_v2_projection_provider_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_PROJECTS: Final = "projection_projects"
_TIMES: Final = "scheduled_tasks"
_COLUMNS: Final[dict[str, dict[str, str]]] = {
    _THREADS: dict.fromkeys(
        (
            "thread_id",
            "project_id",
            "title",
            "deleted_at",
            "archived_at",
            "payload_json",
        ),
        "TEXT",
    ),
    _RUNS: dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT"),
    _ITEMS: dict.fromkeys(("thread_id", "type", "payload_json"), "TEXT"),
    _ACCOUNTS: {"thread_id": "TEXT", "payload_json": "TEXT"},
    _MESSAGES: {
        **dict.fromkeys(
            ("message_id", "thread_id", "run_id", "role", "created_at", "payload_json"),
            "TEXT",
        ),
        "streaming": "INTEGER",
    },
    _PROJECTS: {"project_id": "TEXT", "workspace_root": "TEXT"},
    _TIMES: {"thread_id": "TEXT", "title": "TEXT", "enabled": "INTEGER"},
}
_LIVE: Final = "('preparing', 'queued', 'starting', 'running', 'waiting')"
_FIELDS: Final = (
    "worktreePath",
    "handoff",
    "lineage.relationshipToParent",
    "modelSelection.instanceId",
    "modelSelection.model",
    "linkOrigin",
    "pullRequests",
    "creationSource",
    "settledOverride",
)
_ARCHIVED: Final = """
    CASE WHEN t.archived_at IS NOT NULL THEN 1
         WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.archivedAt') IS NOT NULL ELSE 0 END
"""
_ABOUT: Final = f"""
    SELECT t.title, p.workspace_root, {_ARCHIVED},
           CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, {", ".join(f"'$.{one}'" for one in _FIELDS)}) END
      FROM {_THREADS} t LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE t.thread_id = ? AND t.deleted_at IS NULL
"""
_TURNS: Final = f"SELECT status FROM {_RUNS} WHERE thread_id = ? AND status IN {_LIVE}"
_EVER: Final = f"SELECT count(*) FROM {_RUNS} WHERE thread_id = ?"
_OPEN: Final = f"""
    SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.pendingBackgroundTasks') END
      FROM {_ACCOUNTS} WHERE thread_id = ?
"""
_CLOCK: Final = f"SELECT title FROM {_TIMES} WHERE thread_id = ? AND enabled = 1"
_OTHERS: Final = f"""
    SELECT title, path, EXISTS (SELECT 1 FROM {_RUNS} r WHERE r.thread_id = own.thread_id AND r.status IN {_LIVE}) FROM (
        SELECT t.thread_id, t.title, json_extract(t.payload_json, '$.worktreePath') AS path,
               json_extract(t.payload_json, '$.lineage.relationshipToParent') AS relation,
               json_extract(t.payload_json, '$.handoff.state') AS gone
          FROM {_THREADS} t
         WHERE t.deleted_at IS NULL AND NOT ({_ARCHIVED}) AND t.thread_id <> ? AND json_valid(t.payload_json)
    ) own
     WHERE path IS NOT NULL AND gone IS NOT 'departed'
       AND (relation IS NOT 'subagent'
            OR EXISTS (SELECT 1 FROM {_RUNS} r WHERE r.thread_id = own.thread_id AND r.status IN {_LIVE}))
"""
_HELPERS: Final = f"""
    SELECT t.title, CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.worktreePath') END
      FROM {_THREADS} t
     WHERE t.deleted_at IS NULL AND t.thread_id <> ?1
       AND CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.lineage.parentThreadId') END = ?1
       AND CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.handoff.state') END IS NOT 'departed'
     ORDER BY t.thread_id
"""
_SAID: Final = f"""
    SELECT created_at, CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.text') END
      FROM {_MESSAGES} WHERE thread_id = ? AND role IN ('user', 'assistant') AND streaming = 0
     ORDER BY created_at DESC, message_id DESC LIMIT {_MOST_MESSAGES}
"""

_ALL_SAID: Final = f"SELECT count(*) FROM {_MESSAGES} WHERE thread_id = ?"
_ANSWERS: Final = f"""
    SELECT created_at, CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.text') END
      FROM {_MESSAGES} WHERE thread_id = ? AND role = 'assistant' AND streaming = 0
     ORDER BY message_id
"""
# What somebody took back while it still waited, and what was then given to the running turn instead.
_NEVER_BEGUN: Final = f"""
    SELECT m.message_id, m.created_at FROM {_MESSAGES} m JOIN {_RUNS} r ON r.run_id = m.run_id
     WHERE m.thread_id = ?1 AND r.thread_id = ?1 AND m.role = 'user' AND r.status = 'cancelled'
       AND CASE WHEN json_valid(r.payload_json) THEN json_extract(r.payload_json, '$.startedAt') IS NULL END
"""
_GIVEN: Final = f"""
    SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.messageId') END
      FROM {_ITEMS} WHERE thread_id = ? AND type = 'user_message'
"""


# Who gave a thread its work: another one here, or one of another machine.
_LEAD: Final = f"""
    SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.lineage.relationshipToParent',
           '$.lineage.parentThreadId', '$.delegatedFrom') END
      FROM {_THREADS} WHERE thread_id = ?
"""
_WHERE: Final = f"""
    SELECT t.title, t.deleted_at IS NOT NULL, {_ARCHIVED},
           CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.handoff') END
      FROM {_THREADS} t WHERE t.thread_id = ?
"""


@contextmanager
def _store() -> Generator[Any]:
    with t3_runs.table_reader(
        _COLUMNS, {}, functions=("json_extract", "json_valid", "count")
    ) as db:
        yield db


def seen(thread: str) -> dict[str, Any]:
    """The thread as T3 has it now, in one look."""
    with _store() as db:
        about = db.execute(_ABOUT, (thread,)).fetchone()
        if about is None:
            raise Unknown("T3 on this machine knows no such thread.")
        turns = [row[0] for row in db.execute(_TURNS, (thread,))]
        ever: int = db.execute(_EVER, (thread,)).fetchone()[0]
        tasks = [row[0] for row in db.execute(_OPEN, (thread,))]
        clock = [row[0] for row in db.execute(_CLOCK, (thread,))]
        fields = json.loads(about[3]) if about[3] else [None] * len(_FIELDS)
        others: list[tuple[str, str, int]] = db.execute(_OTHERS, (thread,)).fetchall()
        below = db.execute(_HELPERS, (thread,)).fetchall()
    folder, going, relation, account, model, origin, pulls, source, settled = fields
    open_tasks: list[dict[str, Any]] = [
        one for raw in tasks if raw for one in json.loads(raw)
    ]
    watched: list[dict[str, Any]] = pulls or []
    from harness_core import goes_on

    return {
        "never": goes_on.never(thread, about[1] or ""),
        "title": about[0],
        "root": about[1] or "",
        "folder": folder or "",
        "archived": bool(about[2]),
        "settled": settled == "settled",
        "going": going or {},
        # A helper that its lead's own session runs. T3 shows it as a thread, and nobody can write to it.
        "inside": relation == "subagent" and source == "provider",
        "helper": relation == "subagent",
        "fork": relation == "fork",
        "account": account or "",
        "model": model or "",
        "fenced": bool(origin)
        and origin.get("access") != "full-access"
        and origin.get("adopted") is not True,
        "turns": turns,
        # How many there have ever been. One more than before means that somebody has written, also if that turn is over.
        "ever": ever,
        "helpers": [_task(one) for one in open_tasks if one.get("kind") == "subagent"],
        "commands": [_task(one) for one in open_tasks if one.get("kind") != "subagent"],
        "clock": clock,
        "watches": [
            f"{one.get('repository')}#{one.get('number')}"
            for one in watched
            if one.get("watching")
        ],
        "others": [
            f"{title} ({'at work' if busy else 'at rest'})"
            for title, path, busy in others
            if folder and (path == folder or move_there.same_place(path, folder))
        ],
        "below": {path: title for title, path in below if path and path != folder},
    }


def lead_of(thread: str, state: Path | None = None) -> dict[str, Any]:
    """Who gave this helper its work, and where they are now. Empty for a thread that stands by itself.

    `why` says why nobody can write to them. One that has moved is followed to where T3 says it went, and `first` is
    where it was when it gave the work. With the `state` of the harness it is first whoever leads it by somebody's word.
    """
    if state:
        world = desk.world(state, move_t3.here())
        if word := who_hears.by_name(world, (world.here, thread)):
            title = world.titles.get(word, (word[1], 0))[0]
            return where_is({"first": [*word], "title": title})
    with _store() as db:
        row = db.execute(_LEAD, (thread,)).fetchone()
    relation, parent, remote = json.loads(row[0]) if row and row[0] else [None] * 3
    if remote:
        first = [remote["environmentId"], remote["threadId"]]
        return where_is({"first": first, "title": remote["title"]})
    if relation != "subagent" or not parent:
        return {}
    return where_is({"first": [move_t3.here(), parent], "title": parent})


def where_is(lead: Mapping[str, Any]) -> dict[str, Any]:
    """Where a lead is now that somebody has named with `lead_of`. This asks nothing about its helper, so it can be asked
    after that one has gone too."""
    # An older harness has not written down where it was at first.
    environment, thread = lead.get("first") or (lead["environment"], lead["thread"])
    lead = {**lead, "environment": environment, "thread": thread, "why": ""}
    if environment != move_t3.here():
        return lead
    with _store() as db:
        found = db.execute(_WHERE, (thread,)).fetchone()
    if not found:
        return lead | {"why": move_rest.DELETED}
    going: dict[str, str] = json.loads(found[3]) if found[3] else {}
    # T3 calls each entry that somebody has deleted "Deleted thread". That is no name, so what is known before stays.
    lead["title"] = lead["title"] if found[1] else found[0]
    # Whoever has moved is there, whatever became of the old entry here.
    if going.get("state") == "departed":
        lead |= {"environment": going["environmentId"], "thread": going["threadId"]}
    elif found[1]:
        lead["why"] = move_rest.DELETED
    elif found[2]:
        lead["why"] = "it is archived"
    return lead


def last_answer(thread: str) -> str:
    """When the thread began its last answer."""
    with _store() as db:
        rows = [
            ("assistant", at, text or "")
            for at, text in db.execute(_ANSWERS, (thread,))
        ]
    last = max(move_there.answers(rows), default=None)
    return last[0].isoformat() if last else ""


def taken_back(thread: str, since: str) -> list[str]:
    """When messages were written since the last answer that somebody took back before the thread got them."""
    after = move_there.time_of(since)
    with _store() as db:
        rows = [
            (one, move_there.time_of(at))
            for one, at in db.execute(_NEVER_BEGUN, (thread,))
        ]
        if late := {one: at for one, at in rows if at and (not after or at >= after)}:
            for (one,) in db.execute(_GIVEN, (thread,)):
                late.pop(one, None)
    return sorted(at.isoformat() for at in late.values())


def _task(one: Mapping[str, Any]) -> str:
    said = one.get("description") or one.get("command") or one.get("taskId") or "?"
    return str(said).splitlines()[0][:80]


def conversation(thread: str) -> list[tuple[str, str]]:
    """When and what, the newest first, as much of it as T3 takes along."""
    with _store() as db:
        return [(at, text or "") for at, text in db.execute(_SAID, (thread,))]


def said_in(thread: str) -> int:
    """How many messages there are. Another number than before means that somebody has said something."""
    with _store() as db:
        return int(db.execute(_ALL_SAID, (thread,)).fetchone()[0])


def _busy(now: Mapping[str, Any]) -> str:
    if "waiting" in now["turns"]:
        return "it waits for an answer from a person"
    if now["turns"]:
        return "it is still working"
    if now["commands"]:
        return f"a command of it still runs ({now['commands'][0]})"
    return ""


def _may_go(now: Mapping[str, Any]) -> Path:
    if now["never"]:
        raise No(f"This thread stays here: {now['never']}.")
    if now["inside"]:
        raise No(
            "This helper runs inside its lead's own session, so it has no conversation that could go on by itself. "
            "Its lead can start a new one over there, with a short brief."
        )
    if now["archived"]:
        raise No("The thread is archived. Take it out of the archive first.")
    if now["fenced"]:
        raise No(
            "The thread came here over a limited link. A person makes it a normal thread first, in T3."
        )
    if now["going"].get("state") in ("pending", "departing", "departed"):
        raise No(
            f"T3 says that this thread is already moving or gone ({now['going']['state']}, to {now['going'].get('label')})."
        )
    if now["helpers"]:
        raise No(
            f"Helpers of this thread still count as open in T3: {', '.join(now['helpers'])}. End them first."
        )
    if not now["folder"] or move_there.same_place(now["folder"], now["root"]):
        raise No(move_code.NO_FOLDER)
    if now["others"]:
        raise No(
            f"Another open thread has the same folder: {', '.join(now['others'])}. It would lose its branch. "
            + (
                "T3 gives a folder of its own only to a thread that works in the project's own one, so this helper can go "
                "once the others have gone or are archived. Or its lead starts a new one over there, with a short brief."
                if now["helper"]
                else "Archive it in T3 if it is finished."
            )
        )
    folder = Path(now["folder"])
    if not folder.is_dir():
        raise No(f"The folder of this thread is not there any more: {folder}")
    return folder


def works(thread: str) -> bool:
    """Whether a move of this thread has to wait."""
    return bool(_busy(seen(thread)))


def _held(config: paths.HarnessPaths, thread: str, folder: Path) -> list[str]:
    """What the harness keeps for this thread on this machine only. A lock is a reason to stay, the rest is said."""
    mine = radar.owner_ids(thread)
    held = [
        one["name"]
        for one in locks.list_locks(config, folder)
        if one["owner_thread"] in mine
    ]
    if held:
        raise No(
            f"The thread holds the lock {', '.join(held)}, and others here wait for it. Release it first."
        )
    slots, unread = migration_giver.reserved(config, folder)
    left = [
        f"the migration number {one['revision']} stays reserved for it {where}"
        for one in slots
        for where in [f"on {one['machine']}" if one["machine"] else "here"]
        if one.get("owner_thread") in mine
    ]
    return left + [f"{repo.name} can't be read, so nobody can say whether a migration number in it stays reserved for it" for repo in unread]  # fmt: skip


def open_items(
    config: paths.HarnessPaths, thread: str, folder: Path, repos: Sequence[Path]
) -> tuple[list[str], list[str]]:
    """The open work items of this thread, as sentences and as numbers. An item lives on one machine, so it stays, and is
    closed there.

    Only read here. Over there `harness work` knows nothing of them, and starting one there would open it twice.
    An item belongs to where it was started: the project, one of its repositories, or the folder around it.
    """
    from harness_core import work

    where, mine, said = here(config), radar.owner_ids(thread), list[str]()
    keys: list[str] = []
    stores = {
        work.db_path(config, one): radar.canonical_workspace(one)
        for one in (folder, *repos)
    }
    if around := radar.around(folder):
        stores.setdefault(around.store(config, "work"), around.folder)
    for store, place in stores.items():
        try:
            # harness: allow-loop-io one small store per repository of the thread
            items = work.open_names(config, store, mine)
        except (sqlite3.Error, HarnessError, OSError) as error:
            said.append(
                f"The work items of {place} can't be read ({type(error).__name__}), so one of this thread can still be "
                f"open on {where}"
            )
            continue
        if items:
            said.append(_stay_open(items, place, where, work.OPEN_ITEMS_READ))
            keys += [key for key, _, _ in items]
    return said, keys


def _stay_open(
    items: Sequence[tuple[str, str, list[str]]], place: Path, where: str, most: int
) -> str:
    named = ", ".join(f"{key} “{title[:80]}”" for key, title, _ in items[:most])
    one, item = len(items) == 1, items[0][0] if len(items) == 1 else "ITEM"
    more = " and more" if len(items) > most else ""
    close = ["harness", "work", f"--workspace={place}", "done", item]
    close += ["--sha=COMMIT", "--allow-cross-thread"]
    said = (
        f"Work item{'' if one else 's'} {named}{more} stay{'s' if one else ''} open on {where}. To close "
        f"{'it' if one else 'one'}, first bring its new commits there. Then run there: "
        f"`{shlex.join(close)}`"
    )
    several = any(
        len({file.split("/")[0] for file in files}) > 1 for *_, files in items
    )
    if several and not (place / ".git").exists():
        said += ". That judges one repository by its commit, and the others as they lie there"
    return said


# --- the records --------------------------------------------------------------------------------------------------------


def _folder(config: paths.HarnessPaths) -> Path:
    return files.ensure_private_dir(config.state / "moves", base=config.state)


def save(config: paths.HarnessPaths, record: Record, stage: str = "") -> None:
    if stage:
        record["stage"] = stage
    path = _folder(config) / f"{record['move']}.json"
    # Whoever writes can have read it before somebody called the move off. This one place keeps that, whoever it is.
    if (read(path) or {}).get("off"):
        record["off"] = True
    files.atomic_write(path, json.dumps(record).encode())


def records(config: paths.HarnessPaths) -> list[Record]:
    folder = config.state / "moves"
    found = [read(one) for one in folder.glob("*.json")] if folder.is_dir() else []
    return sorted((one for one in found if one), key=lambda one: one["at"])


def named(move: str) -> str:
    """The name of a move, as somebody typed it. It becomes a part of paths."""
    if not re.fullmatch(r"[0-9a-f]{12}", move):
        raise No(
            "A move has a name of twelve letters and digits. `harness move` shows them."
        )
    return move


def record_of(config: paths.HarnessPaths, move: str) -> Record:
    if not (found := read(config.state / "moves" / f"{named(move)}.json")):
        raise No(f"There is no move {move} on this machine.")
    return found


def _lock(config: paths.HarnessPaths, thing: str, kind: str) -> Path:
    return _folder(config) / f"{sha256(thing.encode()).hexdigest()[:16]}.{kind}"


class Taken(No):
    """Somebody else is at this move."""


_mine = threading.local()


@contextmanager
def at_it(
    config: paths.HarnessPaths, thread: str, timeout_s: float = 0.5
) -> Generator[None]:
    """Whoever works on a move of a thread holds this from the first look to the last step, also while they wait for the
    thread to rest. As long as it is held the move is theirs, and once it is free whatever is not finished was cut off. Steps
    inside of each other count as one."""
    lock = _lock(config, thread, "going")
    held: set[Path] = _mine.__dict__.setdefault("held", set())
    if lock in held:
        yield
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(files.exclusive_lock(lock, timeout_s=timeout_s))
        except HarnessError as error:
            if error.code != "state_lock_busy":
                raise
            raise Taken("This thread is already being moved.") from None
        held.add(lock)
        try:
            yield
        finally:
            held.discard(lock)


def _hands(config: paths.HarnessPaths, move: str) -> Path:
    """The background holds this from its very beginning, so that there is no moment in which nobody is at the move."""
    return _lock(config, move, "background")


@contextmanager
def _alone(config: paths.HarnessPaths, record: Mapping[str, Any]) -> Generator[None]:
    """One hand at a time on a thread and on its folder, whichever move it is and whoever looks."""
    things = [record["thread"]]
    if record.get("folder"):
        things.append(os.path.realpath(record["folder"]))
    with ExitStack() as held:
        try:
            for one in things:
                # harness: allow-loop-io the thread and its folder, always in this order
                lock = files.exclusive_lock(_lock(config, one, "lock"), timeout_s=0.5)
                held.enter_context(lock)
        except HarnessError as error:
            if error.code != "state_lock_busy":
                raise
            raise No("This thread or its folder is being moved right now.") from None
        yield


# --- getting ready -------------------------------------------------------------------------------------------------------


def begin(
    config: paths.HarnessPaths, name: str, thread: str, notes: Sequence[Path]
) -> Record:
    """A new record. Nothing is changed yet."""
    for one in notes:
        if not one.exists():
            raise No(f"There are no notes at {one}.")
    with at_it(config, thread):
        return _begin(config, name, thread, notes)


def _reader() -> str:
    """The thread that reads what this command says. Empty if that is a person."""
    actor = current_actor()
    return actor.thread_id if actor.steerable else ""


def _begin(
    config: paths.HarnessPaths, name: str, thread: str, notes: Sequence[Path]
) -> Record:
    for one in bring_to_an_end(config, [thread]):
        if one["stage"] not in ("done", "stayed"):
            raise No(f"This thread is already being moved ({one['move']}).")
    record: Record = {
        "move": secrets.token_hex(6),
        "at": time.time(),
        "asked_by": _reader() or "a person",
        "machine": name,
        "thread": thread,
        "folder": seen(thread)["folder"],
        "notes": [str(one.resolve()) for one in notes],
        "stage": "asked",
    }
    save(config, record)
    return record


def look(
    config: paths.HarnessPaths, record: Record, *, card: bool = False
) -> list[dict[str, Any]]:
    """Everything that could keep the thread here. Looks at both machines, and changes neither.

    Returns what the other machine has of each repository. That can be long, so it is no part of the record.
    """
    name, thread = record["machine"], record["thread"]
    machine, _ = target(config, name)
    now = seen(thread)
    folder = _may_go(now)
    source = move_code.entry(folder, record)
    root = source[0].root if source else folder
    if source and root != folder and not move_there.same_place(now["root"], source[1]):
        raise No("The linked checkout does not belong to this thread's project.")
    tries = 0
    while True:
        try:
            return _scan(config, record, card, machine, now, folder, source)
        except move_code.Again:
            tries += 1
            if not source or tries == _TRIES:
                raise
            source = move_code.refresh(folder, source[0])


def _scan(
    config: paths.HarnessPaths,
    record: Record,
    card: bool,
    machine: Machine,
    now: Mapping[str, Any],
    folder: Path,
    source: move_code.Source | None,
) -> list[dict[str, Any]]:
    name, thread = record["machine"], record["thread"]
    root = source[0].root if source else folder
    record["left"] = _held(config, thread, root)
    if now["fork"]:
        record["left"].append(
            "what was said before this thread was forked stays here, as T3 takes only what is its own"
        )
    record["lead"] = lead = lead_of(thread, config.state)
    # Whoever waits for a person's click can get new work until then.
    record["settled"] = not card and now["settled"]
    # Whoever waits for a person's click goes on answering after this look.
    record["last"] = "" if card else last_answer(thread)
    record["withdrawn"] = [] if card else taken_back(thread, record["last"])
    record["home"] = os.path.realpath(config.home)
    kind, repos = move_code.find(folder, source=source)
    if "kind" in record and kind != record["kind"]:
        raise No("The thread's folder changed during the scan. Try again.")
    record["items"], keys = open_items(config, thread, root, repos)
    if kind == "one":
        if source is None:
            raise No("A repository appeared in the thread's folder. Try again.")
        move_code.pin(record, folder, source[0])
    else:
        source = None
    rows = move_code.each(
        lambda one: move_code.describe(Path(one["path"]), kind, source=source),
        [{"path": str(one)} for one in repos],
    )
    if card and any(one["open"] != one["commit"] for one in rows):
        names = ", ".join(one["name"] for one in rows if one["open"] != one["commit"])
        raise No(
            f"There is open work in {names}. A move that waits for a person can't take it along. Commit it, then ask again."
        )
    project = _project_of(rows, kind)
    record["loose"] = move_code.beside(kind, root, project)
    ids = _searched(record, root)

    def rest(row: dict[str, Any]) -> list[str]:
        row["named"] = move_code.named(Path(row["path"]), ids) if ids else []
        # The last part of an address is its own number, or only which one it was of several that were started at once.
        last = thread.rsplit(":", 1)[-1]
        own = (row["branch"], thread, last if len(last) > 3 else "", *keys)
        return [*move_code.stays(row, own), *_open_secrets(row)]

    record["left"] += [one for said in move_code.each(rest, rows) for one in said]
    record["stashes"] = [
        one
        for said in move_code.each(partial(move_code.stashes, where=here(config)), rows)
        for one in said
    ]
    ignored = move_code.each(partial(move_code.ignored, where=here(config)), rows)
    record["unseen"] = list[str]()
    for row, (alone, said) in zip(rows, ignored, strict=True):
        record["unseen"] += said
        secret = [one for one in alone if secret_files.by_path(one)]
        _stay(record, row, secret, "Git ignores it, and such files hold secrets")
    why = "Git was told not to look at it, so the version that Git knows went there"
    marked = move_code.each(move_code.unshown, rows)
    for row, (changed, unknown) in zip(rows, marked, strict=True):
        _stay(record, row, unknown, hidden_files.NOT_COMPARED)
        _stay(record, row, changed, why)
    for row in rows:
        row["home"] = there_as(config, Path(row["home"]))
    if source:
        move_code.unchanged(folder, source[0])
    there = ask(
        name,
        machine,
        {
            "do": "about",
            "project": there_as(config, project),
            "repos": rows,
            "notes": record["notes"],
            "home": record["home"],
            "account": now["account"],
            "model": now["model"],
            "card": card and kind == "many",
            "lead": lead.get("environment", ""),
        },
    )
    if lead:
        lead |= {"reached": there["reaches"], "known": there["knows"]}
    if not there["there"] or not all(one["there"] for one in there["repos"]):
        lacks = [
            r["name"]
            for r, t in zip(rows, there["repos"], strict=True)
            if not t["there"]
        ]
        raise No(
            f"The project {project.name} is not on {name} ({', '.join(lacks) or 'no folder'}). "
            f"First: `harness move project {project} --to {name}`"
        )
    if kind == "one" and not there["project_id"]:
        raise No(
            f"T3 on {name} doesn't have the project {project.name}. First: `harness move project {project} --to {name}`"
        )
    if there["account"]:
        raise No(there["account"])
    if not there["finishes"]:
        raise No(
            f"The harness on {name} is older than this command, so an agent that comes by a click would find an empty "
            "folder. Bring the harness there up to date first."
        )
    _linked(name, there["environment"])
    record |= {
        "title": now["title"],
        "folder": str(folder),
        "kind": kind,
        "repos": rows,
        "environment": there["environment"],
        "project": str(project),
        "project_there": there["project"],
        "project_id": there["project_id"] if kind == "one" else there["moved_id"],
        "linked": move_code.linked(kind, root, project),
        "notice": now["going"].get("handoffId", ""),
        "label": _label(rows[0], record["move"]),
        "old": _old_paths(config, thread, folder),
        "free": there["free"],
        "used": [
            f"{row['branch']} is in use on {name} in {one['used']}, so {row['name']} arrives without a branch"
            for row, one in zip(rows, there["repos"], strict=True)
            if one["used"]
        ],
    }
    record["left"] += [f"the schedule “{one}” stays here" for one in now["clock"]]
    record["left"] += [f"the watch on {one} stays here" for one in now["watches"]]
    record["left"] += [
        f"the folder of its helper “{title}” stays here: {path}"
        for path, title in now["below"].items()
        if Path(path).is_dir()
    ]
    # What is only said, and leads to no file any more.
    for key in ("left", "unseen", "stashes", "used"):
        record[key] = [printable(one) for one in record[key]]
    for row in rows:
        row["home"] = str(_absolute(row["home"], there["home"]))
    if source:
        move_code.unchanged(folder, source[0], commit=rows[0]["commit"])
    return cast(list[dict[str, Any]], there["repos"])


def _project_of(rows: Sequence[Mapping[str, Any]], kind: str) -> Path:
    homes = [Path(row["home"]) for row in rows]
    if kind == "one":
        return homes[0]
    if len({one.parent for one in homes}) != 1:
        raise No("The repositories of this thread belong to different projects.")
    if odd := [
        r["name"] for r, home in zip(rows, homes, strict=True) if home.name != r["name"]
    ]:
        raise No(f"{', '.join(odd)} has another name in the project's own folder.")
    return homes[0].parent


def _home_of(config: paths.HarnessPaths, path: Path) -> Path:
    """The home folder as this path names it: T3 writes it as it was started, Git as it really is."""
    near = path.is_relative_to(config.home)
    ups = () if near else path.parents
    return next(
        (up for up in ups if move_there.same_place(up, config.home)), config.home
    )


def there_as(config: paths.HarnessPaths, path: Path) -> str:
    """As the other machine can find it, whose home folder may have another name."""
    home = _home_of(config, path)
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def _absolute(text: str, home: str) -> Path:
    return Path(home) / text[2:] if text.startswith("~/") else Path(text)


def _label(row: Mapping[str, Any], move: str) -> str:
    """The branch of the small Git folder, after which T3 names the folder there. Each move has its own."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", row["branch"] or row["name"]).strip("-")
    return f"{slug[:60]}-{move[:8]}"


def _old_paths(
    config: paths.HarnessPaths, thread: str, folder: Path
) -> list[dict[str, str]]:
    """Every path that notes and scripts may still name: this one, and those of the thread's earlier moves."""
    came = [read(one) for one in (move_there.state() / "arrived").glob("*.json")]
    own = [
        one
        for one in came
        if one.get("thread") == thread and move_there.same_place(one["folder"], folder)
    ]
    before: list[dict[str, str]] = (
        max(own, key=lambda x: x["at"])["paths"] if own else []
    )
    rows = [{"path": one["path"], "home": one["home"]} for one in before]
    now = {"path": str(folder), "real": os.path.realpath(folder)}
    return [*rows, now | {"home": str(_home_of(config, folder))}]


def _linked(name: str, environment: str) -> None:
    if not environment:
        raise No(f"T3 has not been started on {name} yet.")
    link = next(
        (one for one in _environments() if one.get("environmentId") == environment),
        None,
    )
    if link is None:
        raise No(f"T3 here is not linked with {name}. Link the two in T3 first.")
    if link.get("access") != "full-access":
        raise No(f"T3's link to {name} is limited, so a thread would arrive locked.")
    if link.get("status") != "reachable":
        raise No(f"T3 on {name} doesn't answer over its link right now.")


def _environments() -> list[dict[str, Any]]:
    try:
        return move_t3.environments()
    except move_t3.Changed as error:
        raise No(f"{error}.") from None


def _stay(
    record: Record, row: Mapping[str, Any], names: Iterable[str], why: str
) -> None:
    """Files of a repository that do not come along. What the search for secrets has said of one counts first. And one that
    somebody has named with `--notes` does come along, if that search has not held it back."""
    noted = [Path(os.path.realpath(one)) for one in record["noted"]]
    for name in names:
        path = Path(row["path"]) / name
        real = Path(os.path.realpath(path.parent)) / path.name
        if not any(real.is_relative_to(one) for one in noted):
            record["kept"].setdefault(printable(str(path)), why)


def _searched(record: Record, folder: Path) -> list[str]:
    """Search the conversation and the notes for secrets, and return what in them could be the number of a commit.

    The record says which kind of secret was found where, and never the value. One file is read at a time.
    """
    said = conversation(record["thread"])
    record["secrets"] = [
        f"{found} in what was written on {_when(at)}"
        for at, text in said
        for found in _secrets(text)
    ]
    ids = move_code.ids_in(text for _, text in said)
    kept, goes = dict[str, str](), list[str]()
    for root in [*record["notes"], *(str(folder / one) for one in record["loose"])]:
        for path in _walk(Path(root)):
            text, why = withheld(path)
            ids |= move_code.ids_in([text])
            if why:
                kept[printable(str(path))] = why
            elif root in record["notes"] and root not in goes:
                goes.append(root)
    # Notes that are held back altogether are not there afterwards, so nobody hears of a place for them.
    record |= {"kept": kept, "noted": goes}
    return sorted(ids)


def _when(at: str) -> str:
    return words.told_at(datetime.fromisoformat(at).timestamp(), "%d %b at %H:%M")


def _secrets(text: str) -> dict[str, int]:
    """The kinds of secrets in it, each with the line of the first one."""
    lines = dict[str, int]()
    for one in credential_text.find(text):
        if one.sure and one.kind not in lines:
            lines[one.kind] = text.count("\n", 0, one.start) + 1
    return dict(sorted(lines.items()))


def _walk(root: Path) -> Generator[Path]:
    if not root.is_dir() or root.is_symlink():
        yield root
        return
    for folder, below, names in root.walk():
        below[:] = sorted(one for one in below if one not in move_code.CACHES)
        yield from (folder / one for one in below if (folder / one).is_symlink())
        yield from (folder / one for one in sorted(names))


def _open_secrets(row: Mapping[str, Any]) -> list[str]:
    """Open work goes along whole, so a file in it that holds secrets by its name is said."""
    repo = Path(row["path"])
    lies = run_git(repo, "ls-files", "-mo", "--exclude-standard", "-z")
    lies += "\0" + run_git(repo, "diff", "--cached", "--name-only", "-z")
    names = sorted({one for one in lies.split("\0") if secret_files.by_path(one)})
    return [f"{row['name']}/{one}{GOES_ALONG}" for one in names]


def withheld(path: Path) -> tuple[str, str]:
    """The text of a note, and why it must not go to another machine."""
    if path.is_symlink():
        return "", ""
    if secret_files.by_path(str(path)):
        return "", "such files hold secrets"
    if not path.is_file():
        return "", "no plain file"
    try:
        with path.open("rb") as source:
            data = source.read(1 << 13)
            if b"\0" in data:
                return "", ""
            if path.stat().st_size > _LARGEST_TEXT:
                return "", "too large to search for secrets"
            data += source.read()
    except OSError:
        return "", "can't be read"
    text = data.decode("utf-8", "replace")
    found = [f"{kind} in line {line}" for kind, line in _secrets(text).items()]
    return text, f"may hold a secret: {', '.join(found)}" if found else ""


def _note(record: Record, here: str) -> dict[str, Any]:
    """What the other machine has to know. It also travels in the folder itself."""
    keep = "name home branch commit open staged named".split()
    return {
        "move": record["move"],
        "from": here,
        "thread": record["thread"],
        "title": record["title"],
        "kind": record["kind"],
        "label": record["label"],
        "project": record["project_there"],
        "home": record["home"],
        "old": record["old"],
        "notes": record["noted"],
        "stashes": record["stashes"],
        "unseen": record.get("unseen", []),
        "items": record["items"],
        "kept": record["kept"],
        "last": record["last"],
        "lead": record["lead"],
        "settled": record["settled"],
        "withdrawn": record["withdrawn"],
        "to": record["machine"],
        "linked": record["linked"],
        "repos": [{key: row[key] for key in keep} for row in record["repos"]],
    }


def send(
    config: paths.HarnessPaths, record: Record, have: Sequence[Mapping[str, Any]]
) -> None:
    """Bring everything there under names that nobody uses. If it fails, nothing of it stays, here or there."""
    checkout = move_code.check(record)
    machine, _ = target(config, record["machine"])
    work = files.ensure_private_dir(
        config.state / "moves" / record["move"], base=config.state
    )
    try:
        repos: list[dict[str, Any]] = record["repos"]

        def pack(row: Mapping[str, Any]) -> tuple[int, int]:
            at: int = row["at"]
            area = move_code.area(record["move"], at)
            return move_code.pack(
                repos[at], have[at], area, work / f"{at}.bundle", checkout=checkout
            )

        sizes = move_code.each(pack, [{"at": at} for at in range(len(repos))])
        parts = [work / f"{at}.bundle" for at, size in enumerate(sizes) if size[0]]
        if packed := _pack_notes(record, work / "notes.tar"):
            parts.append(packed)
        needs = 2 * sum(one.stat().st_size for one in parts) + sum(s[1] for s in sizes)
        if record["free"] < needs + SPARE:
            raise No(
                f"{record['machine']} has {record['free'] >> 30} GB left, and this needs {needs / SPARE:.1f} GB "
                "and one to spare."
            )
        _led(config, record)
        if why := _set_words_aside(config, record):
            raise No(f"What the owner has said there could not be set aside ({why}), and T3 forgets it here after the move.")  # fmt: skip
        note = _note(record, here(config))
        listed = [(one.name, one.stat().st_size, _digest(one)) for one in parts]
        job = {"do": "prepare", "note": note, "parts": listed}
        # From here on something may lie there.
        move_code.check(record)
        save(config, record, "sending")
        told = ask(record["machine"], machine, job, _blocks(parts), seconds=_CARRY_S)
        record["project_id"] = told["moved_id"] or record["project_id"]
        record["note"] = note
        save(config, record, "sent")
    finally:
        _sweep(config, record)


def _led(config: paths.HarnessPaths, record: Record) -> None:
    """Note who gave the thread its work, for the desk of that lead. Over there T3 says that a person began it, and here it
    knows it only until somebody deletes the old entry. A person's click comes at any time, and nobody hears of it before, so
    this is done as soon as the thread can go."""
    try:
        desk.remember(config.state, [record["thread"]], time.time())
    except _FAILS as error:
        record["left"].append(
            f"who gave it its work could not be noted ({reason(error)}), so `harness desk` may not know it after the move"
        )


def _set_words_aside(config: paths.HarnessPaths, record: Record) -> str:
    """What the owner has said there, before anything asks T3. Its list may leave only days after the thread, and by then T3
    can have forgotten all of it here. Returns what went wrong."""
    try:
        words.pack(config.state, record["thread"], here(config), time.time())
    except _FAILS as error:
        return reason(error)
    return ""


def _sweep(config: paths.HarnessPaths, record: Mapping[str, Any]) -> None:
    """What was packed here. Whoever is killed while sending leaves it to the next look."""
    shutil.rmtree(config.state / "moves" / record["move"], ignore_errors=True)


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, sha256).hexdigest()


def _blocks(parts: Iterable[Path]) -> Generator[bytes]:
    for one in parts:
        with one.open("rb") as source:
            while block := source.read(1 << 20):
                yield block


def _pack_notes(record: Record, into: Path) -> Path | None:
    folder = Path(record["folder"])
    roots = [(str(at), Path(one)) for at, one in enumerate(record["noted"])]
    roots += [(f"loose/{one}", folder / one) for one in record["loose"]]
    if not roots:
        return None
    with tarfile.open(into, "w") as tar:
        for name, root in roots:
            for path in _walk(root):
                if printable(str(path)) in record["kept"]:
                    continue
                inside = "" if path == root else f"/{path.relative_to(root)}"
                with suppress(FileNotFoundError):  # Gone since we looked.
                    tar.add(path, f"{name}{inside}", recursive=False)
        if not tar.getmembers():
            tar.addfile(tarfile.TarInfo("empty"), BytesIO())
    return into


# --- leaving ---------------------------------------------------------------------------------------------------------------


def _wanted(config: paths.HarnessPaths, record: Mapping[str, Any]) -> None:
    """Raises `CalledOff` if somebody has taken the wish back. That holds on only inside of `_alone`, so whoever changes
    something asks it there, and never goes by what they have read before."""
    now = record_of(config, record["move"])
    if now["stage"] == "stayed" or now.get("off"):
        raise CalledOff("The move was called off.")


def wait_for_rest(
    config: paths.HarnessPaths, record: Record, until: float, say: Say
) -> None:
    told = ""
    while why := _busy(seen(record["thread"])):
        _wanted(config, record)
        if time.monotonic() > until:
            raise No(f"The thread did not come to rest in time: {why}.")
        if why != told:
            say(f"Waiting, because {why}.")
            told = why
        time.sleep(LOOK_S)


def leave(config: paths.HarnessPaths, record: Record, until: float, say: Say) -> Record:
    """The whole way of a thread that may go without a click. Ends with the thread over there, or with everything as before."""
    with at_it(config, record["thread"], _HANDS_S):
        try:
            _wanted(config, record)
            if record_of(config, record["move"])["stage"] != "asked":
                raise No("This move is ready already, and waits for a person.")
            return _leave(config, record, until, say)
        except Exception as error:
            stays(config, record, reason(error))
            raise


def reason(error: Exception) -> str:
    """For a person. What we did not foresee is named by its kind only, as its text can hold a value."""
    if isinstance(error, No):
        return str(error)
    return error.code if isinstance(error, HarnessError) else type(error).__name__


def stays(config: paths.HarnessPaths, record: Record, why: str) -> None:
    """Why the thread is still here, for the look. Something that still lies over there is not forgotten."""
    record["why"] = why
    if record["stage"] in ("asked", "stayed"):
        save(config, record, "stayed")


def _leave(
    config: paths.HarnessPaths, record: Record, until: float, say: Say
) -> Record:
    tries = 0
    while True:
        wait_for_rest(config, record, until, say)
        before = seen(record["thread"])["ever"]
        with _alone(config, record):
            _wanted(config, record)
            have = look(config, record)
            try:
                _try(partial(send, config, record, have), config, record)
                _try(partial(_hold, config, record), config, record)
            except move_code.Again as again:
                tries += 1
                if tries == _TRIES or time.monotonic() > until:
                    raise
                say(f"Once more, because {again}")
                continue
            _try(partial(_may_leave, config, record), config, record)
            answer = _start(config, record)
        try:
            return settle(config, record, answer)
        except Incomplete, CalledOff:
            raise
        except No:
            # Somebody wrote to the thread in the last second. Their turn comes first, and then it is tried again. A short one
            # can be over by now.
            now = seen(record["thread"])
            if time.monotonic() > until or not _busy(now) and now["ever"] == before:
                raise
            say("The thread got a message in the meantime. That goes first.")
            with _alone(config, record):
                # It stayed because T3 said no. Only this says that a person did.
                if record_of(config, record["move"]).get("off"):
                    raise CalledOff("The move was called off.") from None
                if record["stage"] != "back":
                    # Else something still lies over there. The next try clears it, or whoever ends this move before that.
                    save(config, record, "asked")


def _try(work: Callable[[], None], config: paths.HarnessPaths, record: Record) -> None:
    try:
        move_code.check(record)
        work()
        move_code.check(record)
    except Exception:
        _return(config, record)
        raise


def _may_leave(config: paths.HarnessPaths, record: Record) -> None:
    """The one place where the owner's permission counts: whoever asked, however long ago, and whatever led here."""
    if not target(config, record["machine"])[1]:
        raise No(
            f"The owner has not allowed threads to go to {record['machine']} without a click ({machines.CLICK} in "
            "host.toml). With --card a person confirms it in T3."
        )


def _hold(config: paths.HarnessPaths, record: Record) -> None:
    """Nothing may have changed since it was sent. Then hold everything still."""
    now = seen(record["thread"])
    if why := _busy(now):
        raise move_code.Again(f"the thread is needed again: {why}.")
    _may_go(now)
    folder = Path(now["folder"])
    checkout = move_code.check(record, folder=folder)
    if checkout and record.get("source_head") != move_code.registration(
        folder, checkout, head=True
    ):
        raise move_code.Again("the branch changed while the checkout was being sent.")
    rows = move_code.each(
        lambda row: move_code.describe(Path(row["path"]), record["kind"]),
        record["repos"],
    )
    if not all(map(move_code.same, record["repos"], rows)):
        raise move_code.Again("somebody worked in the folder while it was being sent.")
    # After the folders, as those take the longest.
    if last_answer(record["thread"]) != record["last"]:
        raise move_code.Again("the thread has answered somebody in the meantime.")
    if taken_back(record["thread"], record["last"]) != record["withdrawn"]:
        raise move_code.Again("somebody has taken a message back in the meantime.")
    if seen(record["thread"])["settled"] != record["settled"]:
        raise move_code.Again("somebody has settled it, or taken it out of that.")
    folder = Path(record["folder"])
    record["top"] = move_code.top_of(folder) if record["kind"] == "many" else None
    save(config, record, "leaving")
    if record["top"]:
        move_code.each(move_code.freeze, record["repos"])
        move_code.cover(folder, record["note"], record["top"])


def _start(config: paths.HarnessPaths, record: Record) -> str:
    """Ask T3, while a helper over there already waits for the folder. Returns what T3 said against it, if anything."""
    machine, _ = target(config, record["machine"])
    over, gone = threading.Event(), False
    job = {"do": "arrive", "move": record["move"], "wait": move_t3.START_S}
    with ThreadPoolExecutor(1) as pool:
        helper = (
            pool.submit(
                ask, record["machine"], machine, job, seconds=move_t3.START_S, stop=over
            )
            if record["kind"] == "many"
            else None
        )
        try:
            said = move_t3.start(
                record["thread"], record["environment"], record["project_id"]
            )
            gone = said.get("state") == "departed"
            return ""
        except move_t3.Refused as no:
            return str(no.args[1])
        except move_t3.Changed as error:
            return f"{error}. Nothing was moved. With `--card` a person can move it."
        except move_t3.Lost:
            # The request is out. T3 notes a move within a second or two of taking it on.
            until = time.monotonic() + _NOTICE_S
            while time.monotonic() < until and not _new_state(record):
                time.sleep(LOOK_S)
            gone = _through(record["thread"], _PATIENCE_S)[0] == "departed"
            return "The line to T3 broke off, and T3 has not taken the move on."
        finally:
            # Never stop the helper while it could be at work: only once the thread has stayed, or it has had its time.
            if gone and helper:
                with suppress(No, TimeoutError):
                    helper.result(60)
            over.set()


def _new_state(record: Mapping[str, Any]) -> bool:
    """Whether T3 has noted anything since we asked. An older notice doesn't count."""
    state, going = _state(record["thread"])
    return bool(state) and going.get("handoffId") != record["notice"]


def _through(thread: str, patience: float) -> tuple[str, dict[str, Any]]:
    """T3's state of the thread once it is no longer under way, or after this time."""
    until = time.monotonic() + patience
    while True:
        state, going = _state(thread)
        if state not in ("pending", "departing") or time.monotonic() > until:
            return state, going
        time.sleep(LOOK_S)


def _state(thread: str) -> tuple[str, dict[str, Any]]:
    """What T3 says of the move of a thread. It is the one thing that is asked about a thread once it has gone, and T3 keeps
    it also if somebody deletes the old entry, when it clears the messages, the turns and all else of it."""
    until = time.monotonic() + _STORE_S
    while True:
        try:
            with _store() as db:
                # harness: allow-loop-io one row, and once more only if T3 could not be read
                found = db.execute(_WHERE, (thread,)).fetchone()
        except HarnessError, sqlite3.Error:  # T3 writes, or was just replaced.
            if time.monotonic() > until:
                raise
            time.sleep(LOOK_S)
            continue
        going: dict[str, Any] = json.loads(found[3]) if found and found[3] else {}
        state = str(going.get("state") or "")
        # One that was deleted before it had gone goes nowhere. If T3 was at it just then, it can still say otherwise.
        if found and found[1] and state != "departed":
            return "" if state in ("pending", "departing") else "deleted", {}
        return state, going


def read_back[T](thread: str, read: Callable[[], T]) -> T | None:
    """Read something of a thread that has gone, as long as its old entry is there. None if somebody has deleted that, or if
    T3 can't be read. So no step of a move may depend on it, and whoever gets None says what they don't know.

    T3 marks an entry as deleted before it clears what was said in it. So if there is no mark after the reading, all of it
    was still there. If there is one before it, nothing is read."""

    def there() -> bool:
        with _store() as db:
            row = db.execute(_WHERE, (thread,)).fetchone()
        return bool(row and not row[1])

    until = time.monotonic() + _STORE_S
    while True:
        try:
            # harness: allow-loop-io one row, and once more only if T3 could not be read
            found = read() if there() else None
            return found if there() else None
        except HarnessError, OSError, sqlite3.Error:
            if time.monotonic() > until:
                return None
            time.sleep(LOOK_S)


def decided(thread: str) -> bool:
    """Whether a person has done something with a thread that was ready to go: T3 has let it go, or it is deleted."""
    return _state(thread)[0] in ("departed", "deleted")


def settle(
    config: paths.HarnessPaths,
    record: Record,
    answer: str = "",
    patience: float = _PATIENCE_S,
) -> Record:
    """Ask T3 where the thread is, and bring both sides in line with that. Raises `No` if the thread has stayed."""
    _through(record["thread"], patience)
    with _alone(config, record):
        # Only here nobody else changes anything. It can have gone just before.
        state, going = _state(record["thread"])
        now = record_of(config, record["move"])
        # Somebody else can have done it, or called it off.
        if patience == 0 or now["stage"] == "done" or now.get("off"):
            record |= now
        if state == "departed":
            return _went(config, record, going)
        ours = state == "failed" and going.get("handoffId") != record["notice"]
        if record["stage"] == "card" and ours:
            record["why"] = f"T3 could not move it: {going.get('lastError')}"
        if record["stage"] == "card" and state != "deleted":
            # Until a person clicks, somebody can still type something. The next look tries again.
            _set_words_aside(config, record)
        waits = record["stage"] == "card" and state != "deleted"
        if state in ("pending", "departing") or waits or record["stage"] == "done":
            return record
        why = (
            "It was deleted here before it had gone." if state == "deleted" else answer
        )
        if ours:
            why = str(going.get("lastError") or answer)
            with suppress(move_t3.Changed, move_t3.Refused, move_t3.Lost):
                move_t3.clear(record["thread"], str(going.get("handoffId")))
        if record["stage"] != "stayed":
            # Of one that is over nothing is left. What is set aside for this thread belongs to a later move of it.
            _return(config, record)
            record["why"] = why
            if record["stage"] != "back":
                save(config, record, "stayed")
    if record.get("off"):
        raise CalledOff("The move was called off.")
    raise No(f"The thread stays here, and everything is as before. {why}".strip())


def _return(config: paths.HarnessPaths, record: Record) -> None:
    """Both sides as they were. What can't be reached now is written down, and done by the next look."""
    _thaw(record, release=False)
    _sweep(config, record)
    if record["stage"] in ("sending", "sent", "leaving", "card", "back"):
        save(config, record, "back")
        if not _clear_there(config, record["machine"], record["move"]):
            return
    # Not before the other side has said that the thread is not there.
    _forget_words(config, record)
    save(config, record, "asked")


def _forget_words(config: paths.HarnessPaths, record: Mapping[str, Any]) -> None:
    """The thread stays, or has nothing to take along, so nothing of what was said in it is kept a second time. If that can't
    be done now, it does no harm: the next move of this thread puts it right."""
    with suppress(*_FAILS):
        words.stays(config.state, record["thread"])


def _clear_there(config: paths.HarnessPaths, name: str, move: str) -> bool:
    """Take back what lies on that machine. False if it can't be reached now."""
    try:
        ask(name, target(config, name)[0], {"do": "undo", "move": move})
    except Unreached:
        return False
    return True


def _thaw(
    record: Record, *, release: bool, remember: Callable[[], None] | None = None
) -> list[str]:
    if record.get("kind") == "one" or "checkout" in record:
        return move_code.release(record, remember) if release else []
    if "kind" not in record or not Path(record["folder"]).is_dir():
        return []
    if record.get("top"):
        move_code.uncover(Path(record["folder"]), record["note"], record["top"])
        record["top"] = None
    said = move_code.each(
        lambda row: move_code.thaw(row, release=release), record["repos"]
    )
    return [one for one in said if one]


def address(record: Mapping[str, Any]) -> str:
    """Where a thread lives now: for a person to press, and for an agent to write to."""
    environment = record.get("there_environment") or record["environment"]
    ids = f"environmentId {environment}, threadId {record['there']}"
    return f"{record['link']}\n    {ids}"


def still_out(record: Mapping[str, Any]) -> str:
    """What has not arrived yet, for the end of what a person reads about a move. Empty if nothing is missing."""
    waits = ["its folder"] if record["stage"] != "done" else []
    waits += ["the list of what the owner has said"] if record.get("words") else []
    if not waits:
        return ""
    return (
        f"Do NOT delete the old entry in T3 yet. Not over there yet: {' and '.join(waits)}. The harness goes on with that by "
        "itself, and `harness move` says when everything has arrived."
    )


def _went(
    config: paths.HarnessPaths, record: Record, going: Mapping[str, Any]
) -> Record:
    """T3 says that the thread is there. Complete it there, and let go of it here."""
    if record["stage"] == "done":
        return record
    if going["environmentId"] != record["environment"] and "owes" not in record:
        # A person chose another machine. The one we made ready is cleared, now or by a later look.
        record["owes"], record["machine"] = record["machine"], going["label"]
    record["there"] = going["threadId"]
    record["there_environment"] = going["environmentId"]
    record["link"] = move_t3.link(going["environmentId"], going["threadId"])
    record.setdefault("gone_at", time.time())
    if record.get("lead"):
        record["untold"] = "nobody has tried yet"
    # For whoever clears old folders: the thread is gone, and these commits are the ones that were compared there.
    save(config, record, "gone")
    _look_again(config, record)

    def remember() -> None:
        save(config, record)
        if record_of(config, record["move"]) != record:
            raise No("Could not verify the local record of the release.")

    record["newer"] = _thaw(record, release=True, remember=remember)
    if record.get("kind") == "one":
        # Arrival can fail or be cut off. The next status must show what stayed.
        save(config, record)
    if going["environmentId"] == record["environment"]:
        machine, _ = target(config, record["machine"])
        job = {"do": "arrive", "move": record["move"], "there": record["there"]}
        try:
            told = ask(record["machine"], machine, job | {"wait": 30}, seconds=300)
        except No as no:
            kept = (
                "".join(f"\n{printable(line)}" for line in record["newer"])
                if record.get("kind") == "one"
                else ""
            )
            raise Incomplete(
                f"The thread is on {record['machine']} now: {address(record)}\nBut its folder there is not complete yet: "
                f"{no} Try again with: harness move finish {record['move']}\n{still_out(record)}{kept}",
                record,
            ) from None
        record["arrived"] = {key: told[key] for key in ("folder", "repos", "paths")}
        record["laid"] = told.get("laid", [])
    try:
        radar.release_thread_everywhere(config, record["thread"])
    except (HarnessError, OSError, sqlite3.Error) as error:
        record["left"].append(f"its claims on files here ({type(error).__name__})")
    _bring_words(config, record)
    _pay(config, record)
    save(config, record, "done")
    return record


_FAILS: Final = (No, HarnessError, OSError, sqlite3.Error)


def tell_leads(
    config: paths.HarnessPaths, moved: Iterable[Record], *, shown: bool = False
) -> None:
    """Each lead hears once where its helpers went, all of them together. What fails is tried again by the next look,
    and keeps neither the moves nor another lead from anything.

    `shown`: the command prints the new addresses, so a lead that runs it itself needs no message.
    """
    reader = (move_t3.here(), _reader()) if shown else ()
    with (
        suppress(HarnessError, OSError),
        files.exclusive_lock(_lock(config, "leads", "telling"), timeout_s=60),
    ):
        groups: dict[tuple[str, ...], list[Record]] = {}
        for one in moved:
            with suppress(*_FAILS):
                # Somebody else can have told it since. T3 knows by now where its lead is.
                one["untold"] = record_of(config, one["move"]).get("untold", "")
                if one["untold"]:
                    # harness: allow-loop-io a lead can have moved since, and each helper names its own
                    lead = where_is(one["lead"])
                    key = (lead["environment"], lead["thread"], lead["why"])
                    groups.setdefault(key, []).append(one)
        for (environment, thread, gone), helpers in groups.items():
            why = gone
            if not why and (environment, thread) != reader:
                why = _tell(config, environment, thread, _news(helpers))
            for one in helpers:
                one["untold"] = why
                with suppress(*_FAILS):
                    # harness: allow-loop-io one small record per helper that has just moved
                    _write_down(config, one, "untold")


def _write_down(config: paths.HarnessPaths, record: Record, what: str) -> None:
    """Write one thing down about a move that is over. Another command can have written another one since."""
    with files.exclusive_lock(_lock(config, "records", "note"), timeout_s=30):
        now = record_of(config, record["move"])
        save(config, now | {what: record[what]})


def _news(helpers: Sequence[Record]) -> str:
    head = (
        f"{len(helpers)} of your helpers have moved. They stand by themselves there, with their conversation and their work:"
        if len(helpers) > 1
        else "Your helper has moved. It stands by itself there, with its conversation and its work:"
    )
    rows = [
        f"- “{one['title']}” (here it was {one['thread']}) is on {one['machine']}: {address(one)}"
        for one in helpers
    ]
    end = (
        "This is only for you to know. If you have nothing to do right now, end your turn. If you have just asked a "
        "person something, this is not the answer: ask again."
    )
    return "\n".join([move_there.HARNESS + head, *rows, for_a_lead(helpers), end])


def for_a_lead(helpers: Sequence[Mapping[str, Any]]) -> str:
    """What changes for the lead of helpers that have moved."""
    said = (
        "`task_status` and `task_cancel` do not reach a helper that has moved, and T3 does not tell its lead any more "
        "when it ends a turn. `t3_thread_send` with both numbers does reach it. "
    )
    if older := sorted(
        {one["machine"] for one in helpers if not one["lead"].get("known")}
    ):
        return (
            f"{said}The harness on {', '.join(older)} is older than this one, so nobody has told it there who its lead is. "
            "Write to it first, with your own address, and say that it has to report by itself."
        )
    return f"{said}It knows its lead's address, and writes when it is finished or needs something."


def _tell(config: paths.HarnessPaths, environment: str, thread: str, text: str) -> str:
    """Write to a lead, wherever it is. The answer is why that was not possible."""
    try:
        if environment == move_t3.here():
            move_there.tell({"thread": thread, "text": text})
            return ""
        if not (name := _machine_of(config, environment)):
            return "nobody here knows which machine of host.toml it is on"
        machine, _ = target(config, name)
        ask(name, machine, {"do": "tell", "thread": thread, "text": text})
    except _FAILS as error:
        return reason(error).removesuffix(".")
    return ""


def _machine_of(config: paths.HarnessPaths, environment: str) -> str:
    """The name in host.toml of a machine that T3 knows by its number. A record can hold T3's own name for it instead."""
    known = machines.load(config) if "machines" in host.settings(config) else {}
    for one in reversed(records(config)):
        went = one.get("there_environment") or one.get("environment")
        if environment == went and one["machine"] in known:
            return one["machine"]
    with suppress(No, *neighbours.broken()), neighbours.opened(config.state, 0.5) as db:
        rows = (
            db.execute("SELECT name FROM machines WHERE id = ?", (environment,))
            if db
            else ()
        )
        return next((name for (name,) in rows if name in known), "")
    return ""


def _pay(config: paths.HarnessPaths, record: Record) -> None:
    """Clear the machine that was made ready for nothing."""
    with suppress(No):
        if record.get("owes") and _clear_there(config, record["owes"], record["move"]):
            record["owes"] = ""


def _look_again(config: paths.HarnessPaths, record: Record) -> None:
    """Somebody can have typed something between the last look and the click. This is first of all after the click, because
    the old entry can be deleted at any moment."""

    def look() -> bool:
        words.pack(config.state, record["thread"], here(config), time.time())
        return True

    if "unread" in record:
        return  # An earlier try has looked, and could not finish something else.
    try:
        # Before the reading, which sets the time of the last look.
        said = words.unseen(config.state, record["thread"], record["gone_at"])
        if read_back(record["thread"], look):
            said = ""
    except _FAILS as error:
        said = f"what the owner has typed there last could not be looked at ({reason(error)})"
    record["unread"] = [said] if said else []
    _write_down(config, record, "unread")


def _bring_words(config: paths.HarnessPaths, record: Record) -> None:
    """The list of what the owner has said goes along with its thread. Until it is there it counts as open here, and the
    next look tries again."""
    record["words"] = "nobody has tried yet"
    try:
        now = time.time()
        if said := words.leaving(config.state, record["thread"], now):
            environment = record["there_environment"]
            same = environment == record["environment"]
            name = record["machine"] if same else _machine_of(config, environment)
            if not name:
                raise No("Nobody here knows which machine of host.toml it is on.")
            job = {"do": "words", "move": record["move"], "there": record["there"]}
            ask(name, target(config, name)[0], job | {"words": said})
            there = (environment, record["there"])
            words.went(config.state, record["thread"], *there, now)
        else:
            _forget_words(config, record)
        record["words"] = ""
    except _FAILS as error:
        record["words"] = reason(error)


# --- waiting for a person ------------------------------------------------------------------------------------------------


def card(config: paths.HarnessPaths, record: Record, *, own: bool = False) -> Record:
    """Everything ready over there, and the thread waits for a person's click in T3.

    A thread asks for itself in the middle of its turn, and ends it then. Any other one has to rest already: what it does
    after this moment would not go along.
    """
    with at_it(config, record["thread"]):
        try:
            if not own and (why := _busy(seen(record["thread"]))):
                raise No(
                    f"The thread does not rest: {why}. Ask it to run this command itself."
                )
            return _card(config, record)
        except Exception as error:
            stays(config, record, reason(error))
            raise


def _card(config: paths.HarnessPaths, record: Record) -> Record:
    with _alone(config, record):
        _wanted(config, record)
        have = look(config, record, card=True)
        _try(partial(send, config, record, have), config, record)
        folder = Path(record["folder"])
        record["top"] = move_code.top_of(folder) if record["kind"] == "many" else None
        save(config, record, "card")
        if record["top"]:
            _try(
                lambda: move_code.cover(folder, record["note"], record["top"]),
                config,
                record,
            )
    return record


def back(config: paths.HarnessPaths, move: str) -> Record:
    """The person declined, or it is no longer wanted."""
    while True:
        before = record_of(config, move)
        with _alone(config, before):
            # Whoever held this until now can have made it ready since, or let the thread go.
            record = record_of(config, move)
            if record.get("folder") != before.get("folder"):
                continue  # Now it is known which folder has to be held as well.
            if record["stage"] == "done":
                raise No("The thread is over there. Move it back from there.")
            state, _ = _state(record["thread"])
            if state in ("pending", "departing", "departed"):
                raise No(f"T3 says that the thread is on its way ({state}).")
            record["off"] = True
            if record["stage"] == "stayed":
                # Nothing of it is left. What is set aside for this thread belongs to a later move of it.
                save(config, record)
                return record
            _return(config, record)
            if record["stage"] == "back":
                raise Unreached(
                    f"Here everything is as before. {record['machine']} can't be reached. The next look clears it there."
                )
            save(config, record, "stayed")
            return record


def finish(config: paths.HarnessPaths, move: str) -> Record:
    """Complete one move that a person has named."""
    record = record_of(config, move)
    with at_it(config, record["thread"], 5):
        record = record_of(config, move)
        if record["stage"] == "asked" and files.lock_is_held(_hands(config, move)):
            raise Taken("This thread is already being moved.")
        latest = [r for r in records(config) if r["thread"] == record["thread"]][-1]
        if record["stage"] == "stayed" and latest["move"] != move:
            raise No(
                "This move is over, and the thread stayed here then. A later one counts: "
                f"harness move finish {latest['move']}"
            )
        return settle(config, record)


def bring_to_an_end(
    config: paths.HarnessPaths, threads: Sequence[str] = ()
) -> list[Record]:
    """Every move that was cut off goes forward or back, as T3 says. One that somebody is at is left to them. For the look, so
    it never waits for long."""
    shown: list[Record] = []
    for record in records(config):
        if threads and record["thread"] not in threads:
            continue
        waits = record["stage"] == "done" and (
            record.get("owes") or record.get("words")
        )
        if waits or record["stage"] in ("asked", *move_rest.ON_ITS_WAY):
            with suppress(Taken), at_it(config, record["thread"]):
                # Whoever was at it until now has written down more.
                record = _further(config, record_of(config, record["move"]))
        shown.append(record)
    if untold := [
        one
        for one in shown
        if one["stage"] == "done"
        and one.get("untold") not in (None, "", move_rest.DELETED)
        and time.time() - one.get("gone_at", one["at"]) < move_rest.DAY_S
    ]:
        tell_leads(config, untold)
    return shown


def _further(config: paths.HarnessPaths, record: Record) -> Record:
    # harness: allow-loop-io one small file for each move that is not over
    if record["stage"] == "asked" and not files.lock_is_held(
        _hands(config, record["move"])
    ):
        record["why"] = "It was cut off before anything was sent."
        _sweep(config, record)
        _forget_words(config, record)
        save(config, record, "stayed")
    if record["stage"] == "done" and record.get("owes"):
        _pay(config, record)
        _write_down(config, record, "owes")
    if record["stage"] == "done" and record.get("words"):
        _bring_words(config, record)
        _write_down(config, record, "words")
    if record["stage"] in move_rest.ON_ITS_WAY:
        try:
            return settle(config, record, patience=0)
        except (No, HarnessError, OSError, sqlite3.Error) as error:
            record = read(config.state / "moves" / f"{record['move']}.json")
            record["why"] = reason(error)
    return record


# --- in the background -----------------------------------------------------------------------------------------------------


def hand_over(config: paths.HarnessPaths, record: Record, wait: float) -> None:
    """Go on outside the thread, which can only move once its own turn is over. Whoever calls this is at the move, and lets go
    only when the background is there."""
    with _alone(config, record):
        _wanted(config, record)
        save(config, record, "asked")
    command = [sys.executable, "-m", "harness_cli", "move", "go", record["move"]]
    command += ["--wait", str(int(wait))]
    log = _folder(config) / f"{record['move']}.log"
    seconds = int(wait + _CARRY_S + 2 * move_t3.START_S)
    until = time.monotonic() + _HANDS_S
    if _apart(command, f"harness-move-{record['move']}", seconds, log):
        while time.monotonic() < until:
            if files.lock_is_held(_hands(config, record["move"])):
                return
            time.sleep(0.05)
    raise No(
        "There is no service manager here that could go on once your turn is over. Let another thread, or a person, "
        f"run: harness move thread --thread {record['thread']} --to {record['machine']}"
    )


def _apart(command: Sequence[str], unit: str, seconds: int, log: Path) -> bool:
    """Run this outside of whoever asks: T3 ends everything that a turn has started. False if nobody here can do that."""
    if sys.platform == "darwin":
        with log.open("ab") as out:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
        return True
    passed = [
        f"--setenv={key}={value}"
        for key, value in os.environ.items()
        if key in ("HOME", "PATH", "PYTHONPATH", "T3CODE_HOME", "SSH_AUTH_SOCK")
        or key.startswith("XDG_")
    ]
    service = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        f"--unit={unit}",
        f"--property=RuntimeMaxSec={seconds}",
        # The look that goes on with what is left is started there, and stays.
        "--property=KillMode=process",
        f"--property=StandardOutput=append:{log}",
        f"--property=StandardError=append:{log}",
        *passed,
        "--",
        *command,
    ]
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        done = subprocess.run(
            service, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30
        )
    except OSError, subprocess.SubprocessError:
        return False
    return not done.returncode


def go(config: paths.HarnessPaths, move: str, wait: float, say: Say) -> Record:
    """What the background does. If the thread has to stay, it is told so, as nobody else is listening."""
    with files.exclusive_lock(_hands(config, named(move)), timeout_s=5):
        return _go(config, move, wait, say)


def _go(config: paths.HarnessPaths, move: str, wait: float, say: Say) -> Record:
    record = record_of(config, move)
    try:
        record = leave(config, record, time.monotonic() + wait, say)
        if record.get("untold"):
            tell_leads(config, [record])
        return record
    except CalledOff, Incomplete:
        raise  # Nobody has to be told, or nobody can be: the old address takes no message any more.
    except Exception as error:
        said = f"You asked to go to {record['machine']}. You are still here: {reason(error)}"
        until = time.monotonic() + _CARRY_S
        with suppress(No):
            while move_there.asks(record["thread"]) and time.monotonic() < until:
                time.sleep(LOOK_S)
            move_there.tell(
                {"thread": record["thread"], "text": move_there.HARNESS + said}
            )
        raise
