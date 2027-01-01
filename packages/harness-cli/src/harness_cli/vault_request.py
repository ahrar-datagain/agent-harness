import os
import pwd
import select
import socket
import sqlite3
import stat
import sys
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from harness_core import vault_request
from harness_core.vault_proof import LIMIT, Refused, Row, decode, encode, require, validate_host

_LEDGER = Path("/var/lib/agent-harness/vault-request/ledger.sqlite3")
_SOCKETS = {channel: Path(f"/run/agent-harness/vault-request/{channel}.sock") for channel in ("card", "lead")}
_TIMEOUT = 15


_HELP = """usage: harness vault-request {lead,card}
Record an owner decision about one entry for one verified lead. Existing grants
stay unchanged. No credential, command execution or proof of use is returned.

Send one UTF-8 JSON object on stdin, then EOF. Limit each direction to 2 MiB.
Only payload and signature are accepted, both standard padded base64.
Sign the exact decoded payload bytes with P-256 ECDSA SHA-256, DER signature.
The JSON payload contains v=1, protocol=vault-request, hostId, keyId, op,
requestId (fresh canonical UUID per send) and issuedAt (Unix seconds within
120 seconds of the host), plus exactly the operation fields below.
keyId is lowercase hex SHA-256 of the public SubjectPublicKeyInfo DER.
Pin hostId with TLS. Match case exactly, [A-Za-z0-9][A-Za-z0-9.:_-]{0,127}.
Never use null, none, unknown or no-project as ID strings in any case.

lead   A protected machine must independently verify a live lead at each call.
       Identity = requesterId, machineId, projectId, enrollmentEpoch, assignmentEpoch.
       Scope = entryId, revision (opaque string), entryEpoch, policyEpoch,
               purpose (safe display text), durationSeconds (positive integer).
       request   id (stable canonical UUID), identity and scope
       status    id and identity
       check     id, identity, scope and effectId
       Only a verified No project assignment uses explicit JSON null for projectId.
       Shell, directory, title, chat and missing project never prove identity.

card   Account Switcher uses dedicated enrolled owner keys.
       inbox     read key, after (null first, then opaque next), up to 50 cards
       inspect   read key, id
       decide    isolated action key, id, effectId, decision (approve or deny)
       Sign only after the owner taps on this exact host and displayed effect.

Exit 0 returns v=1, ok=true, hostId and cards plus next, card, or lead status.
Status includes id, effectId, decision, state, decisionExpiresAt, decidedAt and
grantExpiresAt. Only a fresh successful check adds eligible=true. Cards add
entryId, entryLabel, requesterId, leadLabel, machineId, machineLabel, projectId,
projectLabel, purpose, durationSeconds, retainedGrants and scope=requester_only.
The first choice wins within 600 seconds. Decision and times remain readable
after expiry or revocation. Null means no choice or no applicable time.
State is pending, approved, denied, expired or stale. Duration starts at
approval and is a maximum subject to continued authorization.
Exit 3 returns v=1, ok=false and error (invalid, unauthorized, expired, replay,
unknown, stale, conflict or unavailable). After uncertain delivery sign status
or inspect with a fresh nonce. Repeating the same request or choice with a
fresh nonce preserves the outcome. A different choice conflicts.

Linux service setup is separate. Use root-owned 0660 Unix stream sockets
/run/agent-harness/vault-request/{lead,card}.sock, restricted caller groups,
Accept=yes, StandardInput=socket and a trusted harness vault-request serve
under harness-request. The service uses fd 0 and its existing 0600 ledger
/var/lib/agent-harness/vault-request/ledger.sqlite3 in its own 0700 directory.
Require protected root-owned ancestors. No client can supply a path or enroll.

Only a protected provisioner uses harness_core.vault_request on that store.
initialize pins the host. enroll_owner records distinct read and action public
keys together after the owner verifies both fingerprints. revoke_owner retires
the pair. Supply current machine, lead, entry and policy records with strictly
increasing epochs and Unix expiry (zero withdraws). Bind lead to enrollment_epoch
and policy to assignment_epoch and entry_epoch. Use eligible metadata only,
including all retained grants. Never read values or fall back to Server.look.
Native proof, enrollment, policy feeds and actual enforcement are external.
All existing Vault checks still apply."""


def _protected(directory: Path) -> None:
    for parent in (directory, *directory.parents):
        info = parent.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise PermissionError


def _endpoint(channel: str) -> str:
    path = _SOCKETS[channel]
    _protected(path.parent)
    info = path.lstat()
    if info.st_uid != 0 or info.st_mode != stat.S_IFSOCK | 0o660:
        raise PermissionError
    return str(path)


def _service() -> sqlite3.Connection:
    uid = pwd.getpwnam("harness-request").pw_uid
    if not uid or uid != os.getuid() or uid != os.geteuid():
        raise PermissionError
    _protected(_LEDGER.parent.parent)
    folder = _LEDGER.parent.lstat()
    file = _LEDGER.lstat()
    if folder.st_uid != uid or folder.st_mode != stat.S_IFDIR | 0o700:
        raise PermissionError
    if file.st_uid != uid or file.st_mode != stat.S_IFREG | 0o600 or file.st_nlink != 1:
        raise PermissionError
    return sqlite3.connect(f"{_LEDGER.as_uri()}?mode=rw", uri=True)


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _read(fd: int, deadline: float, limit: int) -> bytes:
    data = bytearray()
    while len(data) <= limit:
        if not select.select([fd], [], [], _remaining(deadline))[0]:
            raise TimeoutError
        chunk = os.read(fd, min(65536, limit + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def serve_one(peer: socket.socket, channel: str, db: sqlite3.Connection) -> None:
    deadline = time.monotonic() + _TIMEOUT
    raw = _read(peer.fileno(), deadline, LIMIT)
    reply = encode(vault_request.handle(db, channel, raw))
    peer.settimeout(_remaining(deadline))
    peer.sendall(len(reply).to_bytes(4) + reply)
    peer.shutdown(socket.SHUT_WR)


def _serve() -> int:
    with socket.socket(fileno=0) as peer:
        if peer.family != socket.AF_UNIX or peer.type != socket.SOCK_STREAM:
            raise PermissionError
        local = peer.getsockname()
        channel = next((name for name, path in _SOCKETS.items() if str(path) == local), "")
        if not channel or _endpoint(channel) != local:
            raise PermissionError
        peer.getpeername()
        with closing(_service()) as db:
            serve_one(peer, channel, db)
    return 0


def exchange(peer: socket.socket, raw: bytes, deadline: float) -> Row:
    peer.settimeout(_remaining(deadline))
    peer.sendall(raw)
    peer.shutdown(socket.SHUT_WR)
    framed = _read(peer.fileno(), deadline, LIMIT + 4)
    if not 4 < len(framed) <= LIMIT + 4 or int.from_bytes(framed[:4]) != len(framed) - 4:
        raise OSError
    try:
        reply = decode(framed[4:])
        require(type(reply.get("v")) is int and reply["v"] == 1 and type(reply.get("ok")) is bool)
        if reply["ok"]:
            validate_host(reply.get("hostId", ""))
            require("card" in reply or "cards" in reply and "next" in reply or "id" in reply and "state" in reply)
        else:
            require(reply.keys() == {"v", "ok", "error"} and isinstance(reply["error"], str))
        return reply
    except Refused, ValueError, RecursionError:
        raise OSError from None


def _client(argv: Sequence[str]) -> Row:
    if len(argv) != 1 or argv[0] not in _SOCKETS:
        return vault_request.failure("invalid")
    deadline = time.monotonic() + _TIMEOUT
    raw = _read(sys.stdin.fileno(), deadline, LIMIT)
    if not raw or len(raw) > LIMIT:
        return vault_request.failure("invalid")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(_remaining(deadline))
        peer.connect(_endpoint(argv[0]))
        return exchange(peer, raw, deadline)


def run(argv: Sequence[str]) -> int:
    if list(argv) in (["--help"], ["-h"]):
        print(_HELP)
        return 0
    service = list(argv) == ["serve"]
    try:
        if service:
            return _serve()
        answer = _client(argv)
    except OSError, KeyError, sqlite3.Error, ValueError, RecursionError:
        if service:
            return 3
        answer = vault_request.failure("unavailable")
    sys.stdout.buffer.write(encode(answer) + b"\n")
    return 0 if answer["ok"] else 3
