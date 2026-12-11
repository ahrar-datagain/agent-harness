"""A usage document over HTTP: one GET of a configured loopback URL, with an optional bearer key.

The key is read from the configured file only if it is a regular file owned by this user with mode 0600 (opened
without following links). It is held in memory, sent in one request header, and appears in no log line, message, repr,
argv or environment.
"""

import os
import stat
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from harness_host.accounts.proc import HttpResult, http_request
from harness_host.accounts.sources.usage_doc import (
    DocProblem,
    UsageDoc,
    parse_usage_doc,
)

KEY_MAX_BYTES = 4096


class UsageKey:
    """A bearer key. Its value never appears in repr, str or an exception."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def authorization(self) -> str:
        return "Bearer " + self._value

    def __repr__(self) -> str:
        return "UsageKey(<hidden>)"

    __str__ = __repr__

    def __reduce__(self) -> str | tuple[object, ...]:
        raise TypeError("a UsageKey is not serialisable")


def read_key(path: Path) -> UsageKey | str:
    """The key, or a value-free problem: usage_key_missing or usage_key_unsafe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "usage_key_missing"
    except OSError:
        return "usage_key_unsafe"  # a link (ELOOP), no permission, or not a file we may open
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            return "usage_key_unsafe"
        raw = os.read(fd, KEY_MAX_BYTES + 1)
    except OSError:
        return "usage_key_unsafe"
    finally:
        os.close(fd)
    if len(raw) > KEY_MAX_BYTES:
        return "usage_key_unsafe"
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return "usage_key_unsafe"
    if not 16 <= len(value) <= 1024 or any(not 0x21 <= ord(c) <= 0x7E for c in value):
        return "usage_key_unsafe"
    return UsageKey(value)


def fetch_usage_doc(
    url: str,
    key_file: str | None,
    *,
    deadline: float,
    http: Callable[..., HttpResult] = http_request,
) -> UsageDoc | DocProblem:
    """One GET of the document. The URL was checked to be loopback when the policy was loaded."""
    headers: dict[str, str] = {"Accept": "application/json"}
    if key_file is not None:
        key = read_key(Path(key_file))
        if isinstance(key, str):
            return DocProblem(key)
        headers["Authorization"] = key.authorization()
    parts = urllib.parse.urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    result = http(
        parts.hostname or "127.0.0.1",
        parts.port or 80,
        "GET",
        target,
        headers=headers,
        deadline=deadline,
    )
    if result.status is None:
        return DocProblem("usage_source_unreachable")
    if result.status in (401, 403):
        return DocProblem("usage_key_rejected")
    if result.status != 200:
        return DocProblem(f"usage_source_http_{result.status}")
    return parse_usage_doc(result.body)
