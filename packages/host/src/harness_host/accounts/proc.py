"""Outside calls with limits: subprocesses in their own session, killed whole at their limit, and HTTP to a loopback
service with a connect limit and a total deadline."""

import http.client
import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

CONNECT_S = 15.0
TOTAL_S = 30.0
MAX_BODY = (
    1024 * 1024
)  # a usage source answers a few KB; a larger answer is refused, never cut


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
    except OSError as error:
        return ProcResult(None, b"", False, type(error).__name__)
    try:
        out, _ = child.communicate(timeout=timeout_s)
        return ProcResult(child.returncode, out)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.communicate()
        return ProcResult(None, b"", True, "timed_out")


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int | None
    body: bytes
    error: str | None = None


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
) -> HttpResult:
    """One HTTP request with a connect limit and a total deadline checked on every read. Errors are reported by type
    name only, so no header value can reach a message."""
    start = time.monotonic()
    end = min(deadline, start + total_s)
    if end - start < 0.5:
        return HttpResult(None, b"", "no_time_left")
    conn = http.client.HTTPConnection(host, port, timeout=min(connect_s, end - start))
    try:
        conn.request(method, path, body=body, headers=dict(headers))
        if conn.sock is not None:
            conn.sock.settimeout(max(0.1, end - time.monotonic()))
        response = conn.getresponse()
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
            if size > MAX_BODY:
                return HttpResult(None, b"", "oversize")
            parts.append(piece)
        return HttpResult(response.status, b"".join(parts))
    except Exception as error:  # noqa: BLE001 - reported by type name only
        return HttpResult(None, b"", type(error).__name__)
    finally:
        conn.close()
