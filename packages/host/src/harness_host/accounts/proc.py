"""Outside calls with limits: subprocesses in their own session, killed whole at their limit, and HTTP to a loopback
service with a connect limit and a total deadline."""

import http.client
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from harness_host.accounts.sources.usage_doc import MAX_DOCUMENT_BYTES

CONNECT_S = 15.0
TOTAL_S = 30.0


@dataclass(frozen=True, slots=True)
class ProcResult:
    returncode: int | None
    stdout: bytes
    timed_out: bool = False
    error: str | None = None


def run(
    argv: Sequence[str], *, timeout_s: float, env: Mapping[str, str] | None = None
) -> ProcResult:
    """Run a command in its own session with no input; at the limit its whole process group is killed."""
    if timeout_s <= 0:
        return ProcResult(None, b"", True, "no_time_left")
    deadline = time.monotonic() + timeout_s
    try:
        child = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=dict(env) if env is not None else None,
        )
        try:
            return _read_command(child, deadline)
        finally:
            if child.returncode is None:
                # A detached descendant may hold the write end. Close the pipe
                # in _read_command and never wait for EOF after killing the group.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        return ProcResult(None, b"", True, "reap_timeout")
    except OSError as error:
        return ProcResult(None, b"", error=type(error).__name__)


def _read_command(child: subprocess.Popen[bytes], deadline: float) -> ProcResult:
    assert child.stdout is not None
    data = bytearray()
    try:
        with child.stdout, selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    return ProcResult(None, b"", True, "timed_out")
                chunk = os.read(
                    child.stdout.fileno(),
                    min(65536, MAX_DOCUMENT_BYTES + 1 - len(data)),
                )
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_DOCUMENT_BYTES:
                    return ProcResult(None, b"", error="oversize")
        code = child.wait(timeout=max(0, deadline - time.monotonic()))
        return ProcResult(code, bytes(data))
    except subprocess.TimeoutExpired:
        return ProcResult(None, b"", True, "timed_out")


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
