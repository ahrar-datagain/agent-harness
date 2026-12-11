"""T3's provider snapshot cache: `<t3 home>/caches/<driver>.json`, one file per provider instance T3 runs.

T3 writes it from its own live session with the provider, so reading it adds no call and cannot refresh a sign-in.
It is T3's internal cache, not an interface, so every field is checked; an unknown shape is `t3_cache_shape`, with
the shape (keys and types, never values) kept for the log. The account's email stays in memory only.
"""

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from harness_host.accounts._jsonish import arr, num, obj, text
from harness_host.accounts.readings import Window

DRIVER_FILES = {
    "claude": "claudeAgent.json",
    "codex": "codex.json",
    "antigravity": "antigravity.json",
}
# A provider snapshot is a few hundred KB at most (model lists); a larger file is not T3's cache.
MAX_BYTES = 8 * 1024 * 1024
GENERAL_IDS = frozenset({"five_hour", "seven_day", "primary", "secondary"})


@dataclass(frozen=True, slots=True)
class T3Snapshot:
    provider: str
    identity: str | None = field(default=None, repr=False)  # an email: never logged
    signed_in: bool = False
    checked_at: float | None = None
    usage_checked_at: float | None = None
    windows: tuple[Window, ...] = ()
    version: str | None = None
    instance_id: str | None = None
    problem: str | None = None
    shape: str | None = None


def t3_home(env: dict[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    base = environ.get("T3CODE_HOME")
    return Path(base) if base else Path.home() / ".t3"


def parse_time(value: object) -> float | None:
    s = text(value)
    if s is None:
        n = num(value)
        return n if n is not None and n > 0 else None
    try:
        moment = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.timestamp()


def window_kind(seconds: float | None) -> str:
    if seconds is None:
        return "other"
    if seconds >= 6 * 86400:
        return "weekly"
    if 4 * 3600 <= seconds <= 6 * 3600:
        return "five_hour"
    return "other"


def shape_of(value: object, depth: int = 0) -> object:
    """Keys and types only, for logging a shape the parser does not know."""
    if depth > 3:
        return "…"
    o = obj(value)
    if o is not None:
        return {k: shape_of(v, depth + 1) for k, v in list(o.items())[:30]}
    a = arr(value)
    if a is not None:
        return [shape_of(a[0], depth + 1)] if a else []
    return type(value).__name__


def parse_snapshot(provider: str, data: object) -> T3Snapshot:
    o = obj(data)
    auth = obj(o.get("auth")) if o is not None else None
    if o is None or auth is None or text(auth.get("status")) is None:
        return T3Snapshot(
            provider, problem="t3_cache_shape", shape=json.dumps(shape_of(data))[:4000]
        )
    usage = obj(o.get("usageLimits"))
    windows: list[Window] = []
    usage_checked = None
    if usage is not None:
        usage_checked = parse_time(usage.get("checkedAt"))
        for item in arr(usage.get("windows")) or []:
            w = obj(item)
            used = num(w.get("usedPercent")) if w is not None else None
            if w is None or used is None:
                return T3Snapshot(
                    provider,
                    problem="t3_cache_shape",
                    shape=json.dumps(shape_of(data))[:4000],
                )
            minutes = num(w.get("windowDurationMins"))
            wid = text(w.get("id")) or ""
            windows.append(
                Window(
                    window_kind(None if minutes is None else minutes * 60),
                    used,
                    parse_time(w.get("resetsAt")),
                    None if wid in GENERAL_IDS else (wid or "unnamed"),
                )
            )
    identity = text(auth.get("email"))
    return T3Snapshot(
        provider,
        identity.strip().casefold() if identity else None,
        text(auth.get("status")) == "authenticated",
        parse_time(o.get("checkedAt")),
        usage_checked,
        tuple(windows),
        text(o.get("version")),
        text(o.get("instanceId")),
    )


def read_snapshot(provider: str, home: Path) -> T3Snapshot:
    """The snapshot of one provider's default instance, or a snapshot that names its problem."""
    name = DRIVER_FILES.get(provider)
    if name is None:
        return T3Snapshot(provider, problem="t3_cache_missing")
    path = home / "caches" / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            raw = os.read(fd, MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return T3Snapshot(provider, problem="t3_cache_missing")
    if len(raw) > MAX_BYTES:
        return T3Snapshot(provider, problem="t3_cache_shape", shape="oversize")
    try:
        data: object = json.loads(raw)
    except ValueError:
        # T3 may be rewriting it right now; the next check reads it again.
        return T3Snapshot(provider, problem="t3_cache_shape", shape="not_json")
    return parse_snapshot(provider, data)
