import json
import sqlite3
from typing import NamedTuple

from harness_core.vault_proof import IDENTITY, LIMIT, SCOPE, Row, encode, fingerprint, number, require

_WINDOW = 600
_PAGE = 50
_STATUS = ("id", "effectId", "state", "decision", "decisionExpiresAt", "decidedAt", "grantExpiresAt")
_DISPLAY = (
    "id",
    "entryId",
    "entryLabel",
    "requesterId",
    "leadLabel",
    "machineId",
    "machineLabel",
    "projectId",
    "projectLabel",
    "purpose",
    "durationSeconds",
    "decisionExpiresAt",
    "retainedGrants",
    "scope",
)
_ONE = """
SELECT r.sequence, r.effect, r.decision, r.decided, m.epoch, l.epoch, e.epoch, p.epoch, e.revision,
       min(m.until,l.until,e.until,p.until), p.seconds, k.revoked
FROM requests r
LEFT JOIN leads l ON l.id=r.requester
LEFT JOIN machines m ON m.id=l.machine AND m.epoch=l.enrollment
LEFT JOIN entries e ON e.id=r.entry
LEFT JOIN policies p ON p.requester=r.requester AND p.entry=r.entry AND p.assignment=l.epoch AND p.metadata=e.epoch
LEFT JOIN keys k ON k.id=r.signer AND k.role='action'
"""


class Record(NamedTuple):
    sequence: int
    effect: bytes
    decision: str | None
    decided: int | None
    enrollment: int | None
    assignment: int | None
    entry: int | None
    policy: int | None
    revision: str | None
    until: int | None
    seconds: int | None
    revoked: int | None

    def state(self, effect: Row, expires: int | None, now: int) -> str:
        if self.decision == "deny":
            return "denied"
        if now >= (expires or effect["decisionExpiresAt"]):
            return "expired"
        if expires and self.revoked != 0:
            return "stale"
        if not self.until or now >= self.until or not self.seconds or effect["durationSeconds"] > self.seconds:
            return "stale"
        epochs = self.enrollment, self.assignment, self.entry, self.policy, self.revision
        if epochs != (effect["enrollmentEpoch"], effect["assignmentEpoch"], effect["entryEpoch"], effect["policyEpoch"], effect["revision"]):
            return "stale"
        return "approved" if expires else "pending"

    def card(self, now: int) -> Row:
        effect: Row = json.loads(self.effect)
        expires = self.decided + effect["durationSeconds"] if self.decision == "approve" and self.decided is not None else None
        return {
            **{name: effect[name] for name in _DISPLAY},
            "effectId": fingerprint(self.effect),
            "decision": self.decision,
            "state": self.state(effect, expires, now),
            "decidedAt": self.decided,
            "grantExpiresAt": expires,
        }


def _page_bytes(host: str) -> int:
    return LIMIT - len(encode({"v": 1, "ok": True, "hostId": host, "cards": [], "next": str(2**63 - 1)}))


def _inbox(db: sqlite3.Connection, body: Row, now: int) -> Row:
    before = int(body["after"] or 2**63 - 1)
    rows = db.execute(_ONE + " WHERE r.sequence < ? ORDER BY r.sequence DESC LIMIT ?", (before, _PAGE + 1))
    cards: list[Row] = []
    remaining = _page_bytes(body["hostId"])
    cursor = None
    for row in rows:
        record = Record(*row)
        card = record.card(now)
        remaining -= len(encode(card)) + 1
        if remaining < 0 or len(cards) == _PAGE:
            require(cards, "unavailable")
            return {"cards": cards, "next": cursor}
        cursor = str(record.sequence)
        cards.append(card)
    return {"cards": cards, "next": None}


def _assignment(db: sqlite3.Connection, body: Row, now: int) -> Row:
    row = db.execute(
        """SELECT m.label,l.label,l.project_label FROM leads l JOIN machines m ON m.id=l.machine AND m.epoch=l.enrollment
           WHERE l.id=? AND l.project IS ? AND l.epoch=? AND m.id=? AND m.epoch=? AND m.key_id=? AND min(m.until,l.until)>?""",
        (body["requesterId"], body["projectId"], body["assignmentEpoch"], body["machineId"], body["enrollmentEpoch"], body["keyId"], now),
    ).fetchone()
    require(row, "unauthorized")
    return {"machineLabel": row[0], "leadLabel": row[1], "projectLabel": row[2]}


def _request(db: sqlite3.Connection, body: Row, labels: Row, now: int) -> Record:
    row = db.execute(
        """SELECT e.label,e.grants FROM entries e JOIN policies p ON p.entry=e.id AND p.metadata=e.epoch
           WHERE e.id=? AND e.revision=? AND e.epoch=? AND p.requester=? AND p.assignment=? AND p.epoch=? AND p.seconds>=? AND min(e.until,p.until)>?""",
        (
            body["entryId"],
            body["revision"],
            body["entryEpoch"],
            body["requesterId"],
            body["assignmentEpoch"],
            body["policyEpoch"],
            body["durationSeconds"],
            now,
        ),
    ).fetchone()
    require(row, "unauthorized")
    number(now + _WINDOW + body["durationSeconds"])
    snapshot: Row = {
        **{field: body[field] for field in ("hostId", "id", *SCOPE)},
        **labels,
        "entryLabel": row[0],
        "retainedGrants": json.loads(row[1]),
        "scope": "requester_only",
        "decisionExpiresAt": now + _WINDOW,
    }
    effect = encode(snapshot)
    latest = snapshot["decisionExpiresAt"]
    largest = {name: snapshot[name] for name in _DISPLAY}
    largest.update(effectId=fingerprint(effect), decision="approve", state="approved", decidedAt=latest, grantExpiresAt=latest + body["durationSeconds"])
    require(len(encode(largest)) + 1 <= _page_bytes(body["hostId"]))
    db.execute("INSERT INTO requests(id,requester,entry,effect) VALUES(?,?,?,?)", (body["id"], body["requesterId"], body["entryId"], effect))
    return Record(*db.execute(_ONE + " WHERE r.id=?", (body["id"],)).fetchone())


def _lead(db: sqlite3.Connection, body: Row, now: int) -> Row:
    labels = _assignment(db, body, now)
    row = db.execute(_ONE + " WHERE r.id=?", (body["id"],)).fetchone()
    if row:
        record = Record(*row)
        saved: Row = json.loads(record.effect)
        require(all(body[name] == saved[name] for name in IDENTITY), "unknown")
        if body["op"] != "status":
            require(all(body[name] == saved[name] for name in SCOPE), "conflict")
    else:
        require(body["op"] == "request", "unknown")
        record = _request(db, body, labels, now)
    card = record.card(now)
    status = {name: card[name] for name in _STATUS}
    if body["op"] == "check":
        require(body["effectId"] == card["effectId"], "conflict")
        state = card["state"]
        require(state == "approved", state if state in ("expired", "stale") else "unauthorized")
        status["eligible"] = True
    return status


def _owner(db: sqlite3.Connection, body: Row, now: int) -> Row:
    if body["op"] == "inbox":
        return _inbox(db, body, now)
    row = db.execute(_ONE + " WHERE r.id=?", (body["id"],)).fetchone()
    require(row, "unknown")
    record = Record(*row)
    card = record.card(now)
    if body["op"] == "inspect":
        return {"card": card}
    require(body["effectId"] == card["effectId"], "conflict")
    if record.decision:
        require(record.decision == body["decision"], "conflict")
        return {"card": card}
    require(card["state"] == "pending", card["state"])
    changed = db.execute(
        "UPDATE requests SET decision=?,decided=?,signer=? WHERE id=? AND decision IS NULL",
        (body["decision"], now, body["keyId"], body["id"]),
    )
    require(changed.rowcount == 1, "conflict")
    return {"card": record._replace(decision=body["decision"], decided=now, revoked=0).card(now)}


def process(db: sqlite3.Connection, body: Row, now: int) -> Row:
    if body["op"] in ("request", "status", "check"):
        return _lead(db, body, now)
    return _owner(db, body, now)
