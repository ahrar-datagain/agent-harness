import base64
import hashlib
import json
import re
import sqlite3
import unicodedata
import uuid
from typing import Any, cast

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

type Row = dict[str, Any]
LIMIT = 2 * 1024 * 1024
SKEW = 120
IDENTITY = ("requesterId", "machineId", "projectId", "enrollmentEpoch", "assignmentEpoch")
SCOPE = (*IDENTITY, "entryId", "revision", "entryEpoch", "policyEpoch", "purpose", "durationSeconds")
_HEADER = {"v", "protocol", "op", "keyId", "hostId", "requestId", "issuedAt"}
_OPERATIONS = {
    "card": {"inbox": ("after",), "inspect": ("id",), "decide": ("id", "effectId", "decision")},
    "lead": {"request": ("id", *SCOPE), "status": ("id", *IDENTITY), "check": ("id", "effectId", *SCOPE)},
}


class Refused(Exception):
    pass


def require(ok: object, code: str = "invalid") -> None:
    if not ok:
        raise Refused(code)


def number(value: object, *, zero: bool = False) -> None:
    require(type(value) is int and int(not zero) <= value <= 2**53 - 1)


def identifier(value: object) -> None:
    require(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:_-]*", value) and value.casefold() not in ("null", "none", "unknown", "no-project")
    )


def validate_host(value: str) -> None:
    identifier(value)
    require(len(value) <= 128)


def display(value: object) -> None:
    if not isinstance(value, str):
        raise Refused("invalid")
    require(value and value.strip() == value and unicodedata.is_normalized("NFC", value))
    require(all(ch == " " or unicodedata.category(ch)[0] in "LNPSM" for ch in value))
    require(any(ch.isalnum() for ch in value))


def encode(row: Row) -> bytes:
    return json.dumps(row, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def _unique(items: list[tuple[str, Any]]) -> Row:
    row = dict(items)
    require(len(row) == len(items))
    return row


def decode(raw: bytes) -> Row:
    require(type(raw) is bytes and 0 < len(raw) <= LIMIT)
    row: object = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    require(type(row) is dict)
    return cast(Row, row)


def _bytes(value: object) -> bytes:
    if not isinstance(value, str) or not value:
        raise Refused("invalid")
    decoded = base64.b64decode(value, validate=True)
    require(base64.b64encode(decoded).decode() == value)
    return decoded


def _digest(value: object) -> None:
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))


def _uuid(value: object) -> None:
    require(isinstance(value, str) and (parsed := uuid.UUID(value)).int and str(parsed) == value)


def _fields(channel: str, body: Row) -> str:
    op = body.get("op")
    if channel not in _OPERATIONS or not isinstance(op, str) or op not in _OPERATIONS[channel]:
        raise Refused("invalid")
    require(body.keys() == _HEADER.union(_OPERATIONS[channel][op]))
    require(type(body["v"]) is int and body["v"] == 1 and body["protocol"] == "vault-request")
    validate_host(body["hostId"])
    _digest(body["keyId"])
    _uuid(body["requestId"])
    number(body["issuedAt"])
    if op == "inbox":
        after = body["after"]
        require(after is None or isinstance(after, str) and re.fullmatch("[1-9][0-9]{0,18}", after) and int(after) < 2**63)
    else:
        _uuid(body["id"])
    if "effectId" in body:
        _digest(body["effectId"])
    if op == "decide":
        require(body["decision"] in ("approve", "deny"))
        return "action"
    if channel == "card":
        return "read"
    for field in ("machineId", "requesterId", "entryId", "revision", "projectId"):
        if field in body and not (field == "projectId" and body[field] is None):
            identifier(body[field])
    for field in ("enrollmentEpoch", "assignmentEpoch", "entryEpoch", "policyEpoch", "durationSeconds"):
        if field in body:
            number(body[field])
    if "purpose" in body:
        display(body["purpose"])
    return "machine"


def public(der: bytes) -> ec.EllipticCurvePublicKey:
    require(type(der) is bytes)
    key = serialization.load_der_public_key(der)
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise Refused("invalid")
    require(der == key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
    return key


def fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def envelope(raw: bytes) -> tuple[bytes, bytes]:
    try:
        outer = decode(raw)
        require(outer.keys() == {"payload", "signature"})
        return _bytes(outer["payload"]), _bytes(outer["signature"])
    except ValueError, TypeError, RecursionError:
        raise Refused("invalid") from None


def authenticate(db: sqlite3.Connection, channel: str, payload: bytes, signature: bytes) -> Row:
    try:
        body = decode(payload)
        role = _fields(channel, body)
    except ValueError, TypeError, RecursionError:
        raise Refused("invalid") from None
    found = db.execute(
        """SELECT k.der FROM keys k JOIN host h ON h.id = ?
           WHERE k.id = ? AND k.role = ? AND k.revoked = 0""",
        (body["hostId"], body["keyId"], role),
    ).fetchone()
    require(found and fingerprint(found[0]) == body["keyId"], "unauthorized")
    try:
        public(found[0]).verify(signature, payload, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature, ValueError, UnsupportedAlgorithm:
        raise Refused("unauthorized") from None
    return body
