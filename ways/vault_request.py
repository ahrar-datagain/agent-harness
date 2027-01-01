import base64
import hashlib
import json
import socket
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from invented import HOME, harness, note

from harness_cli.vault_request import exchange, serve_one
from harness_core import vault_request

ABOUT = "An enrolled lead with no project asks for one entry. The owner approves, then reads the decision again. A new revision ends eligibility."


def public(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def run() -> None:
    harness("request", "vault-request", "--help", at=HOME)
    with TemporaryDirectory(dir=HOME) as where, ThreadPoolExecutor(1) as service:
        ledger = Path(where) / "requests.sqlite"
        host = "example-host"
        machine, read, action = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
        until = int(time.time()) + 3600
        with closing(sqlite3.connect(ledger)) as db:
            vault_request.initialize(db, host)
            vault_request.enroll_owner(db, public(read), public(action))
            vault_request.machine(db, "desk", "Desk", public(machine), 1, until)
            vault_request.lead(db, "lead", "Release lead", "desk", None, None, 1, until, enrollment_epoch=1)
            vault_request.entry(db, "catalogue", "Sample catalogue", "first", ["Stock project"], 1, until)
            vault_request.policy(db, "lead", "catalogue", 600, 1, until, assignment_epoch=1, entry_epoch=1)

        def receive(peer: socket.socket, channel: str) -> None:
            with peer, closing(sqlite3.connect(ledger)) as db:
                serve_one(peer, channel, db)

        def send(key: ec.EllipticCurvePrivateKey, op: str, **fields: Any) -> dict[str, Any]:
            payload = json.dumps(
                {
                    "protocol": "vault-request",
                    "v": 1,
                    "op": op,
                    "hostId": host,
                    "keyId": hashlib.sha256(public(key)).hexdigest(),
                    "requestId": str(uuid.uuid4()),
                    "issuedAt": int(time.time()),
                    **fields,
                }
            ).encode()
            signature = key.sign(payload, ec.ECDSA(hashes.SHA256()))
            raw = json.dumps({"payload": base64.b64encode(payload).decode(), "signature": base64.b64encode(signature).decode()}).encode()
            client, peer = socket.socketpair()
            with client:
                handled = service.submit(receive, peer, "lead" if key is machine else "card")
                result = exchange(client, raw, time.monotonic() + 15)
                handled.result(timeout=15)
            shown = result["cards"][0] if "cards" in result else result.get("card", result)
            note("request", f"{op} {shown.get('error', shown.get('state'))}, decision {shown.get('decision')}, eligible {shown.get('eligible')}")
            return result

        identity = dict(id=str(uuid.uuid4()), requesterId="lead", machineId="desk", projectId=None, enrollmentEpoch=1, assignmentEpoch=1)
        scope = dict(**identity, entryId="catalogue", revision="first", entryEpoch=1, policyEpoch=1, durationSeconds=300, purpose="Check stock")
        send(machine, "request", **scope)
        send(machine, "status", **identity)
        card = send(read, "inbox", after=None)["cards"][0]
        choice = dict(id=card["id"], effectId=card["effectId"], decision="approve")
        send(action, "decide", **choice)
        send(action, "decide", **choice)
        send(read, "inspect", id=card["id"])
        send(machine, "check", **scope, effectId=card["effectId"])
        with closing(sqlite3.connect(ledger)) as db:
            vault_request.entry(db, "catalogue", "Sample catalogue", "second", ["Stock project"], 2, until)
        send(read, "inspect", id=card["id"])
        send(machine, "check", **scope, effectId=card["effectId"])


if __name__ == "__main__":
    run()
