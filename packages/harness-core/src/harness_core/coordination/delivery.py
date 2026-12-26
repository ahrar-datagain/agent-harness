"""Forward a private wake-up hint via the existing pinned T3 delivery client.

No conversation text or task data crosses the boundary. Relays reserve a stable
batch before transport. An interrupted or uncertain submission awaits the
recipient's durable catch-up, never another launch or a blind repeat.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from harness_core import files, inbox, paths
from harness_core.errors import HarnessError
from harness_core.move_there import t3_program
from harness_core.processes import alive, finish_group

from .store import (
    Doc,
    Store,
    actor_for_thread,
    canonical,
    clean,
    digest,
    opaque,
    positive,
    require,
    unique,
)
from .updates import format_deltas, member, prepare_outbox, reminder_only
from .view import View

NOTICE = "A shared Harness input changed. Read harness team inbox --ack through the last page, then harness team brief. Recheck affected work before acting. A notice grants no authority."
type Transport = Callable[[Doc], Doc]
_VERSION_RE = re.compile(rb"^t3 v([0-9]+)\.([0-9]+)\.[0-9]+(?:[-+][A-Za-z0-9._-]+)?$")


def compatible_version(installed: bytes | str, expected: str) -> bool:
    """Allow compatible T3 patch releases (same major.minor) without breaking delivery/routing."""
    raw = installed.encode() if isinstance(installed, str) else installed
    m_inst = _VERSION_RE.fullmatch(raw.strip())
    m_exp = _VERSION_RE.fullmatch(f"t3 v{expected.strip()}".encode())
    if not m_inst or not m_exp:
        return raw.strip() == f"t3 v{expected}".encode()
    return m_inst.groups() == m_exp.groups()


def invoke_client(
    command: list[str],
    payload: bytes = b"",
    *,
    stream: bool = False,
    timeout: float = 30,
) -> bytes:
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd="/",
        env={
            k: os.environ[k]
            for k in (
                "PATH",
                "HOME",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
                "XDG_DATA_HOME",
                "XDG_RUNTIME_DIR",
                "T3CODE_HOME",
                "T3CODE_ENVIRONMENT_ID",
            )
            if k in os.environ
        },
    ) as child:
        try:
            output, _ = child.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if not stream:
                raise
            # Only newline-terminated, individually validated receipts count.
            return exc.output or b""
        finally:
            finish_group(child)
        if stream and output:
            return output
        require(child.returncode == 0, "transport")
        return output.strip()


def _owns(place: Path) -> bool:
    """Whether a T3 holds the store in this folder. It keeps this lock as long as it runs, and a client that gets it may
    change the store (`serverOwnership.ts`). It is only looked at, as T3's own `isServerOwnershipHeld` does."""
    lock = (place / "server-owner.sqlite").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(lock, uri=True, timeout=0)) as db:
            db.execute("SELECT 1 FROM sqlite_schema").fetchone()
    except sqlite3.OperationalError as exc:
        return exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
    return False


def t3_runs() -> bool:
    """Whether the T3 of this home runs and can be reached. A T3 that was killed leaves its address behind, and another
    program can have its port or its process number by now."""
    try:
        place = paths.t3_home().expanduser() / "userdata"
        said: Doc = json.loads((place / "server-runtime.json").read_bytes())
        at = urlsplit(str(said["origin"]))
        port = at.port or {"http": 80, "https": 443}[at.scheme]
        # The process first: a look at the lock must not meet a T3 that is just starting.
        if not (at.hostname and alive(said["pid"]) and _owns(place)):
            return False
        with socket.create_connection((at.hostname, port), timeout=5):
            return True
    except (
        HarnessError,
        OSError,
        ValueError,
        LookupError,
        TypeError,
        OverflowError,
        sqlite3.Error,
    ):
        return False


def ask_t3(client: Path, payload: bytes, *, stream: bool = False) -> bytes:
    """The one way to start a client, and only while T3 runs.

    A client opens T3's store before it looks for T3. When no T3 holds the store, the client brings it to its own
    version. The T3 that is installed may be older, and would then refuse its own store.
    """
    require(t3_runs(), "transport")
    return invoke_client(["node", "--no-warnings", str(client)], payload, stream=stream)


def receipts(output: bytes, notices: list[Doc]) -> Doc:
    """Keep earlier receipts when a later destination stalls. Never infer success."""
    items: list[Doc] = [
        {"threadId": n["threadId"], "delivery": "uncertain"} for n in notices
    ]
    seen: set[int] = set()
    for line in output.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            continue
        row: Doc = json.loads(line, object_pairs_hook=unique)
        require(type(row) is dict, "receipt")
        if "items" in row:
            # An older approved client may still return one ordered page.
            require(not seen and line == output, "receipt")
            return row
        index = row["index"]
        item: Doc = row["item"]
        require(
            type(index) is int and 0 <= index < len(items) and index not in seen,
            "receipt",
        )
        require(
            type(item) is dict and item.get("threadId") == notices[index]["threadId"],
            "receipt",
        )
        items[index] = item
        seen.add(index)
    return {"items": items}


def team_binding(store: Store) -> Path:
    """Keep the original workspace inbox client and its approval independent."""
    return (
        store.config.config
        / "delivery"
        / "teams"
        / (inbox.identity(store.root) + ".json")
    )


def client(store: Store, project: str) -> Transport:
    config = store.config
    binding = files.read_state(team_binding(store))
    if not isinstance(binding, dict):
        raise HarnessError("team_binding")
    require(
        binding.get("protocol") == "team-v1"
        and binding.get("workspace") == str(store.root)
        and binding.get("projectId") == project,
        "binding",
    )
    bundle = opaque(binding.get("digest"))
    version = clean(binding.get("version"))
    target = config.data / "t3-client" / bundle / "deliver.mjs"
    require(hashlib.sha256(inbox.read_source(target)).hexdigest() == bundle, "bundle")
    require(
        compatible_version(invoke_client([t3_program(), "--version"]), version),
        "version",
    )

    def send(data: Doc) -> Doc:
        stream = data.get("inspect") is False
        raw = ask_t3(
            target, canonical({**data, "stream": stream}).encode(), stream=stream
        )
        if stream:
            return receipts(raw, data["notices"])
        reply: Doc = json.loads(raw, object_pairs_hook=unique)
        require(type(reply) is dict, "transport")
        return reply

    return send


def _ready(
    store: Store,
    who: str,
    limit: int,
    operator: bool,
    *,
    respect_backoff: bool = False,
) -> tuple[str, list[Doc], int]:
    with store.open(write=True) as db:
        v = View(store, db, who, operator=operator)
        v.allowed()
        require(v.meta["delivery"] and v.meta["host_project"], "delivery_disabled")
        pos = prepare_outbox(v, limit)
        backoff_clause = (
            "AND (b.status='ready' OR b.next_retry_at<=?)" if respect_backoff else ""
        )
        params: tuple[object, ...] = (
            (v.effective_now, limit) if respect_backoff else (limit,)
        )
        items = [
            dict(row)
            for row in db.execute(
                f"""SELECT b.actor,b.upto,b.retry,r.thread,coalesce(s.announced,0) AS announced
            FROM outbox b INDEXED BY ready_notices
            JOIN routes r ON r.actor=b.actor
            LEFT JOIN sessions s ON s.actor=b.actor
            WHERE b.status IN ('ready','deferred')
            {backoff_clause}
            AND {member("b")}
            ORDER BY b.status DESC,b.retry,b.upto,b.actor LIMIT ?""",
                params,
            )
        ]
        host_project = v.meta["host_project"]
    return host_project, items, pos


def _drop_inactive_reminders(db: sqlite3.Connection, replies: list[Doc]) -> int:
    """Stop polling finished participants. Their local hint cursor is separate.

    Match only this exact deferral. A newer event or a new unfinished
    assignment during inspection or send must keep its place in the queue.
    """
    if not replies:
        return 0
    return db.execute(
        f"""DELETE FROM outbox WHERE status='deferred' AND upto=through
            AND (actor,batch) IN (SELECT value->>'actor',value->>'batch' FROM json_each(?))
            AND {reminder_only("outbox.actor")}""",
        (canonical(replies),),
    ).rowcount


def _reserve(store: Store, project: str, entries: list[Doc]) -> tuple[list[Doc], int]:
    """Reserve one page after the preflight. A new revocation wins the race."""
    with store.open(write=True) as db:
        state = db.execute(
            "SELECT delivery,host_project,last_clock FROM project"
        ).fetchone()
        if not state["delivery"] or state["host_project"] != project:
            return [], 0
        now = max(store.now(), state["last_clock"])
        wanted = canonical(entries)
        # Recheck both membership and the exact outstanding position. A
        # transport response cannot create a new destination or a grant.
        rows = db.execute(
            f"""WITH
          candidates AS MATERIALIZED (
             SELECT j.value->>'actor' actor,j.value->>'thread' thread,
                 j.value->>'upto' upto,j.value->>'batch' batch,j.value->>'active' active,
                 coalesce(CAST(j.value->>'retry' AS INTEGER),0) old_retry FROM json_each(?) j
          ), eligible AS (
             SELECT c.* FROM candidates c JOIN routes r ON r.actor=c.actor AND r.thread=c.thread
             WHERE {member("c")}
          ), turn AS MATERIALIZED (
            SELECT coalesce(max(retry),0)+1 AS n FROM outbox WHERE status='deferred'
          )
          UPDATE outbox SET status=CASE WHEN e.active THEN 'uncertain' ELSE 'deferred' END,
            retry=(SELECT n FROM turn),
            next_retry_at=CASE WHEN e.active THEN 0 ELSE ? + min(300, 5 * (1 << min(e.old_retry, 6))) END,
            receipt=NULL, through=e.upto,batch=e.batch
          FROM eligible e WHERE outbox.actor=e.actor AND outbox.upto=e.upto
            AND outbox.status IN ('ready','deferred')
          RETURNING actor,status""",
            (wanted, now),
        )
        saved = {r["actor"]: r["status"] for r in rows}
        active = [r for r in entries if saved.get(r["actor"]) == "uncertain"]
        inactive = [r for r in entries if saved.get(r["actor"]) == "deferred"]
        return active, len(inactive) - _drop_inactive_reminders(db, inactive)


def _page(
    send: Transport, project: str, entries: list[Doc], *, inspect: bool
) -> list[Doc]:
    notices = [
        {
            "threadId": e["thread"],
            **(
                {}
                if inspect
                else {
                    "batch": e["batch"],
                    **({"text": e["text"]} if e.get("text") else {}),
                }
            ),
        }
        for e in entries
    ]
    payload: Doc = {"projectId": project, "inspect": inspect, "notices": notices}
    if not inspect:
        payload["text"] = NOTICE
    try:
        replies: list[Doc] = send(payload)["items"]
        require(type(replies) is list and len(replies) == len(entries), "transport")
        require(
            all(
                type(reply) is dict and reply.get("threadId") == row["thread"]
                for row, reply in zip(entries, replies, strict=True)
            ),
            "receipt",
        )
        return replies
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        HarnessError,
        subprocess.SubprocessError,
    ):
        if inspect:
            raise HarnessError("team_transport") from None
        return [{} for _ in entries]


def _backlog(store: Store, summary: Doc) -> Doc:
    """A drained page does not mean that all newer events were delivered."""
    with store.open() as db:
        row = db.execute(
            f"""SELECT updated, cursor,
             EXISTS(SELECT 1 FROM outbox q WHERE q.status='ready' AND {member("q")}) AS ready,
             EXISTS(SELECT 1 FROM outbox q WHERE q.status IN ('deferred','uncertain','queued')
                                           AND {member("q")}) AS pending
             FROM project CROSS JOIN relay"""
        ).fetchone()
        summary["position"] = row["updated"]
        summary["more"] = row["cursor"] < row["updated"] or bool(row["ready"])
        summary["pending"] = bool(row["pending"])
        return summary


def relay(
    store: Store,
    who: str,
    *,
    limit: int = 50,
    operator: bool = False,
    transport: Transport | None = None,
    respect_backoff: bool = False,
) -> Doc:
    project, items, pos = _ready(
        store, who, positive(limit), operator, respect_backoff=respect_backoff
    )
    summary: Doc = {
        "through": pos,
        "steered": 0,
        "queued": 0,
        "uncertain": 0,
        "deferred": 0,
        "superseded": 0,
    }
    if not items:
        return _backlog(store, summary)
    send = transport or client(store, project)
    for entry in items:
        require(actor_for_thread(entry["thread"]) == entry["actor"], "identity")
        entry["batch"] = digest([project, entry["actor"], entry["upto"]])
    seen = _page(send, project, items, inspect=True)
    for entry, record in zip(items, seen, strict=True):
        entry["active"] = (
            record.get("verified") is True and record.get("status") == "running"
        )
    # Render after the host check, with current roles and outside writer
    # admission. Unrelated events do not invalidate another actor's delta.
    active = [entry for entry in items if entry["active"]]
    if active:
        with store.open() as db:
            deltas = format_deltas(
                View(store, db, who, operator=operator),
                [(e["actor"], e["announced"], e["upto"]) for e in active],
            )
        for entry in active:
            entry["text"] = deltas.get(entry["actor"]) or NOTICE
    ready, count = _reserve(store, project, items)
    summary["deferred"] = count
    summary["superseded"] = len(items) - len(ready) - count
    if not ready:
        return _backlog(store, summary)
    delivered = _page(send, project, ready, inspect=False)
    confirmed: list[Doc] = []
    for entry, reply in zip(ready, delivered, strict=True):
        try:
            require(reply["delivery"] in ("queued", "steered", "deferred"), "receipt")
            receipt = (
                None
                if reply["delivery"] == "deferred"
                else digest([clean(reply["runId"]), clean(reply["messageId"])])
            )
        except KeyError, TypeError, ValueError, HarnessError:
            summary["uncertain"] += 1
            continue
        confirmed.append(
            {
                "status": reply["delivery"],
                "receipt": receipt,
                "actor": entry["actor"],
                "batch": entry["batch"],
            }
        )
        summary[reply["delivery"]] += 1
    if confirmed:
        with store.open(write=True) as db:
            db.execute(
                """UPDATE outbox SET
                status=CASE WHEN upto>through AND j.value->>'status' IN ('steered','deferred')
                        THEN 'ready' ELSE j.value->>'status' END,
                receipt=j.value->>'receipt'
                FROM json_each(?) j WHERE actor=j.value->>'actor' AND batch=j.value->>'batch'
                AND status='uncertain'""",
                (canonical(confirmed),),
            )
            dropped = _drop_inactive_reminders(
                db, [r for r in confirmed if r["status"] == "deferred"]
            )
            summary["deferred"] -= dropped
            summary["superseded"] += dropped
    return _backlog(store, summary)
