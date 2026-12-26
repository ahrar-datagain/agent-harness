"""One request to the ticket service with limits, and the personal key for it.

The key is read only from a regular file owned by this user with mode 0600. It is held in memory, sent in one request header, and
appears in no log line, message, repr, argv or environment."""

import http.client
import os
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harness_core.files import FILE_MODE

CONNECT_S = 15.0
TOTAL_S = 30.0
MAX_DOCUMENT_BYTES = 1024 * 1024
KEY_MAX_BYTES = 4096


class TicketKey:
    """A bearer key. Its value never appears in repr, str or an exception."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def authorization(self) -> str:
        return "Bearer " + self._value

    def __repr__(self) -> str:
        return "TicketKey(<hidden>)"

    __str__ = __repr__

    def __reduce__(self) -> str | tuple[object, ...]:
        raise TypeError("a TicketKey is not serialisable")


def _read(path: Path) -> bytes:
    """Validate the opened file before reading any data, even on a concurrent rename. It is never created or changed. One byte
    more than allowed is read, so that a larger file is seen."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != FILE_MODE
        ):
            raise PermissionError("unsafe ticket key")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(KEY_MAX_BYTES + 1)
    finally:
        os.close(fd)


def read_key(path: Path) -> TicketKey | str:
    """The key, or a value-free problem: ticket_key_missing or ticket_key_unsafe."""
    try:
        raw = _read(path)
    except FileNotFoundError:
        return "ticket_key_missing"
    except OSError:
        return "ticket_key_unsafe"
    if len(raw) > KEY_MAX_BYTES:
        return "ticket_key_unsafe"
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return "ticket_key_unsafe"
    if not 16 <= len(value) <= 1024 or any(not 0x21 <= ord(c) <= 0x7E for c in value):
        return "ticket_key_unsafe"
    return TicketKey(value)


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int | None
    body: bytes
    error: str | None = None
    retry_after: str | None = None
    replayed: bool = False
    etag: str | None = None


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str],
    body: bytes | None = None,
    deadline: float,
    connect_s: float = CONNECT_S,
    total_s: float = TOTAL_S,
    tls: bool = False,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> HttpResult:
    """One HTTP request with a connect limit and a total deadline checked on every read. Errors are reported by type
    name only, so no header value can reach a message."""
    start = time.monotonic()
    end = min(deadline, start + total_s)
    if end - start < 0.5:
        return HttpResult(None, b"", "no_time_left")
    connection = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    conn = connection(host, port, timeout=min(connect_s, end - start))
    try:
        conn.request(method, path, body=body, headers=dict(headers))
        if conn.sock is not None:
            conn.sock.settimeout(max(0.1, end - time.monotonic()))
        response = conn.getresponse()
        # Discarded error details never need the larger budget of a result page.
        limit = (
            min(MAX_DOCUMENT_BYTES, max_bytes) if response.status >= 300 else max_bytes
        )
        parts: list[bytes] = []
        size = 0
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return HttpResult(None, b"", "deadline")
            if conn.sock is not None:
                conn.sock.settimeout(left)
            piece = response.read1(65536)
            if not piece:
                break
            size += len(piece)
            if size > limit:
                return HttpResult(None, b"", "oversize")
            parts.append(piece)
        return HttpResult(
            response.status,
            b"".join(parts),
            retry_after=response.getheader("Retry-After"),
            replayed=response.getheader("Idempotent-Replay") == "true",
            etag=response.getheader("ETag"),
        )
    except Exception as error:  # noqa: BLE001 - reported by type name only
        return HttpResult(None, b"", type(error).__name__)
    finally:
        conn.close()
