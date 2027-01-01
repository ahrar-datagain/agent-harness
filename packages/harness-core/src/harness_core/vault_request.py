import json
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager

from harness_core import vault_cards
from harness_core.vault_proof import (
    LIMIT,
    SKEW,
    Refused,
    Row,
    authenticate,
    display,
    encode,
    envelope,
    fingerprint,
    identifier,
    number,
    public,
    require,
    validate_host,
)

_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE host(id TEXT PRIMARY KEY, last_seen INTEGER NOT NULL);
CREATE TABLE keys(id TEXT PRIMARY KEY, role TEXT NOT NULL, binding TEXT NOT NULL, der BLOB NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE INDEX bindings ON keys(binding);
CREATE TABLE machines(id TEXT PRIMARY KEY, label TEXT NOT NULL, key_id TEXT NOT NULL, epoch INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE leads(id TEXT PRIMARY KEY, label TEXT NOT NULL, machine TEXT NOT NULL, enrollment INTEGER NOT NULL,
                   project TEXT, project_label TEXT, epoch INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE entries(id TEXT PRIMARY KEY, label TEXT NOT NULL, revision TEXT NOT NULL, grants TEXT NOT NULL, epoch INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE policies(requester TEXT NOT NULL, entry TEXT NOT NULL, assignment INTEGER NOT NULL, metadata INTEGER NOT NULL,
                      seconds INTEGER NOT NULL, epoch INTEGER NOT NULL, until INTEGER NOT NULL, PRIMARY KEY(requester, entry));
CREATE TABLE nonces(id TEXT PRIMARY KEY, until INTEGER NOT NULL);
CREATE INDEX expiring ON nonces(until);
CREATE TABLE requests(sequence INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, requester TEXT NOT NULL, entry TEXT NOT NULL, effect BLOB NOT NULL,
                      decision TEXT CHECK(decision IN ('approve', 'deny')), decided INTEGER, signer TEXT);
"""


def initialize(db: sqlite3.Connection, host_id: str) -> None:
    validate_host(host_id)
    require(not db.in_transaction and db.autocommit == sqlite3.LEGACY_TRANSACTION_CONTROL)
    with db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO host(id,last_seen) VALUES(?,0)", (host_id,))


@contextmanager
def _write(db: sqlite3.Connection) -> Generator[None]:
    require(not db.in_transaction and db.autocommit == sqlite3.LEGACY_TRANSACTION_CONTROL, "unavailable")
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def _key(db: sqlite3.Connection, der: bytes, role: str, binding: str) -> None:
    public(der)
    db.execute("INSERT INTO keys(id,role,binding,der) VALUES(?,?,?,?)", (fingerprint(der), role, binding, der))


def enroll_owner(db: sqlite3.Connection, read_der: bytes, action_der: bytes) -> None:
    with _write(db):
        pair = fingerprint(read_der)
        _key(db, read_der, "read", pair)
        _key(db, action_der, "action", pair)


def revoke_owner(db: sqlite3.Connection, key_id: str) -> None:
    with _write(db):
        changed = db.execute(
            """UPDATE keys SET revoked=1 WHERE role IN ('read','action')
               AND binding=(SELECT binding FROM keys WHERE id=? AND role IN ('read','action'))""",
            (key_id,),
        )
        require(changed.rowcount == 2, "unknown")


def _lease(epoch: int, until: int) -> None:
    number(epoch)
    number(until, zero=True)


def machine(db: sqlite3.Connection, machine_id: str, label: str, public_der: bytes, epoch: int, until: int) -> None:
    identifier(machine_id)
    display(label)
    _lease(epoch, until)
    with _write(db):
        key = fingerprint(public_der)
        current = db.execute("SELECT key_id FROM machines WHERE id=?", (machine_id,)).fetchone()
        if not current or current[0] != key:
            _key(db, public_der, "machine", machine_id)
            if current:
                db.execute("UPDATE keys SET revoked=1 WHERE id=?", current)
        changed = db.execute(
            """INSERT INTO machines(id,label,key_id,epoch,until) VALUES(?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET label=excluded.label,key_id=excluded.key_id,epoch=excluded.epoch,until=excluded.until
               WHERE machines.epoch < excluded.epoch""",
            (machine_id, label, key, epoch, until),
        )
        require(changed.rowcount, "stale")


def lead(
    db: sqlite3.Connection,
    requester_id: str,
    label: str,
    machine_id: str,
    project_id: str | None,
    project_label: str | None,
    epoch: int,
    until: int,
    *,
    enrollment_epoch: int,
) -> None:
    identifier(requester_id)
    number(enrollment_epoch)
    identifier(machine_id)
    display(label)
    _lease(epoch, until)
    if project_id is None:
        require(project_label is None)
    else:
        identifier(project_id)
        if project_label is None:
            raise Refused("invalid")
        display(project_label)
        require(" ".join(project_label.casefold().split()) != "no project")
    with _write(db):
        changed = db.execute(
            """INSERT INTO leads(id,label,machine,enrollment,project,project_label,epoch,until)
               SELECT ?,?,id,epoch,?,?,?,? FROM machines WHERE id=? AND epoch=?
               ON CONFLICT(id) DO UPDATE SET label=excluded.label,machine=excluded.machine,enrollment=excluded.enrollment,
                 project=excluded.project,project_label=excluded.project_label,epoch=excluded.epoch,until=excluded.until
               WHERE leads.epoch < excluded.epoch""",
            (requester_id, label, project_id, project_label, epoch, until, machine_id, enrollment_epoch),
        )
        require(changed.rowcount, "stale")


def entry(db: sqlite3.Connection, entry_id: str, label: str, revision: str, retained_grants: list[str], epoch: int, until: int) -> None:
    identifier(entry_id)
    identifier(revision)
    display(label)
    _lease(epoch, until)
    require(type(retained_grants) is list)
    for grant in retained_grants:
        display(grant)
    grants = json.dumps(retained_grants, ensure_ascii=False, separators=(",", ":"))
    require(len(grants.encode()) <= LIMIT)
    with _write(db):
        changed = db.execute(
            """INSERT INTO entries(id,label,revision,grants,epoch,until) VALUES(?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET label=excluded.label,revision=excluded.revision,grants=excluded.grants,epoch=excluded.epoch,until=excluded.until
               WHERE entries.epoch < excluded.epoch""",
            (entry_id, label, revision, grants, epoch, until),
        )
        require(changed.rowcount, "stale")


def policy(
    db: sqlite3.Connection, requester_id: str, entry_id: str, max_seconds: int, epoch: int, until: int, *, assignment_epoch: int, entry_epoch: int
) -> None:
    identifier(requester_id)
    identifier(entry_id)
    number(max_seconds)
    number(assignment_epoch)
    number(entry_epoch)
    _lease(epoch, until)
    with _write(db):
        changed = db.execute(
            """INSERT INTO policies(requester,entry,assignment,metadata,seconds,epoch,until)
               SELECT l.id,e.id,l.epoch,e.epoch,?,?,? FROM leads l, entries e WHERE l.id=? AND e.id=? AND l.epoch=? AND e.epoch=?
               ON CONFLICT(requester,entry) DO UPDATE SET assignment=excluded.assignment,metadata=excluded.metadata,
                 seconds=excluded.seconds,epoch=excluded.epoch,until=excluded.until
               WHERE policies.epoch < excluded.epoch""",
            (max_seconds, epoch, until, requester_id, entry_id, assignment_epoch, entry_epoch),
        )
        require(changed.rowcount, "stale")


def _reserve(db: sqlite3.Connection, body: Row, now: int) -> None:
    require(abs(now - body["issuedAt"]) <= SKEW, "expired")
    require(db.execute("UPDATE host SET last_seen=? WHERE last_seen<=?", (now, now)).rowcount == 1, "unavailable")
    db.execute("DELETE FROM nonces WHERE id IN (SELECT id FROM nonces WHERE until < ? ORDER BY until LIMIT 64)", (now,))
    fresh = db.execute("INSERT INTO nonces(id,until) VALUES(?,?) ON CONFLICT DO NOTHING", (body["requestId"], body["issuedAt"] + SKEW))
    require(fresh.rowcount, "replay")


def failure(code: str) -> Row:
    return {"v": 1, "ok": False, "error": code}


def handle(db: sqlite3.Connection, channel: str, raw: bytes) -> Row:
    try:
        payload, signature = envelope(raw)
        with _write(db):
            body = authenticate(db, channel, payload, signature)
            now = int(time.time())
            _reserve(db, body, now)
            try:
                result = vault_cards.process(db, body, now)
            except Refused as exc:
                return failure(str(exc))
            answer = {"v": 1, "ok": True, "hostId": body["hostId"], **result}
            require(len(encode(answer)) <= LIMIT, "unavailable")
            return answer
    except Refused as exc:
        return failure(str(exc))
    except sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError:
        return failure("unavailable")
