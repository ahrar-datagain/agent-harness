"""Hold a session's recording route across turns. No browser or network calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

WINDOW = timedelta(minutes=1)
MARKERS = (
    "T3CODE_THREAD_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)
CARD = "I’ll use isolated Chrome on the host. Use the Claude for Chrome extension in your personal browser instead for this session’s recordings? Only Yes within 60 seconds switches browsers."


def timestamp(iso: str) -> datetime:
    value = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("use timestamp with offset")
    return value.astimezone(UTC)


def decide(
    saved: dict[str, Any] | None,
    action: str,
    now: datetime,
    card: str | None = None,
    at: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    """The host verifies the human answer and its timestamp. Never infer consent."""
    host = {"route": "host"}
    if action == "host":
        return host, "use_host"
    if saved is None:
        if action == "status":
            return {"route": "unset"}, "not_asked"
        if action != "begin":
            return host, "use_host"
        return {
            "route": "pending",
            "card": secrets.token_hex(12),
            "reserved": now.isoformat(),
        }, "ask_once"
    route = saved["route"]
    if saved == host:
        return host, "use_host"
    if route == "extension":
        if set(saved) != {"route", "opened", "answered", "card"} or not saved["card"]:
            return host, "use_host"
        opened, answered = timestamp(saved["opened"]), timestamp(saved["answered"])
        if not (opened <= answered <= now and answered - opened <= WINDOW):
            return host, "use_host"
        return saved, "use_extension"
    if (
        route != "pending"
        or not saved["card"]
        or set(saved) - {"route", "card", "reserved", "opened"}
    ):
        raise ValueError("invalid state")
    reserved = timestamp(saved["reserved"])
    opened = timestamp(saved.get("opened", saved["reserved"]))
    if not reserved <= opened <= now or opened - reserved >= WINDOW:
        return host, "use_host"
    if action == "shown" and card == saved["card"] and "opened" not in saved:
        # Use the host's card time. If the host supplies none, keep the earlier reservation.
        stamp = at or reserved
        if reserved <= stamp <= now and stamp - reserved < WINDOW:
            saved = {**saved, "opened": stamp.isoformat()}
            opened = stamp
    if action == "yes" and card == saved["card"] and "opened" in saved:
        received = at or now
        if opened <= received <= now and received - opened <= WINDOW:
            return {
                "route": "extension",
                "opened": saved["opened"],
                "answered": received.isoformat(),
                "card": card,
            }, "use_extension"
    if now - opened >= WINDOW:
        return host, "use_host"
    return saved, "wait"


def choose(
    action: str,
    card: str | None = None,
    at: str | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    fallback = {
        "route": "host",
        "action": "use_host",
        "reason": "session_state_unavailable",
    }
    try:
        import fcntl

        # A T3 model switch must keep using the parent thread's existing file.
        name = next(key for key in MARKERS if key in os.environ)
        identity = os.environ[name].strip()
        if not identity:
            return fallback
        digest = hashlib.sha256((name + "\0" + identity).encode()).hexdigest()
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        if not base.is_absolute():
            return fallback
        # The name from before: what running sessions chose lies there.
        folder = base / "agent-harness" / "video-walkthrough"
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return fallback
            fcntl.flock(fd, fcntl.LOCK_EX)
            now = now or datetime.now(UTC)
            path = folder / (digest + ".json")
            old = None
            try:
                meta = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (
                    not stat.S_ISREG(meta.st_mode)
                    or meta.st_uid != os.geteuid()
                    or meta.st_mode & 0o077
                    or meta.st_nlink != 1
                ):
                    return fallback
                raw = path.read_bytes()
                old = json.loads(raw)
                # Only this helper writes state. Conflicting duplicate keys fail closed.
                if type(old) is not dict or json.dumps(old).encode() != raw:
                    return fallback
                old = cast(dict[str, Any], old)
                if old != {"route": "host"} and not re.fullmatch(
                    "[0-9a-f]{24}", old["card"]
                ):
                    return fallback
            saved, step = decide(old, action, now, card, timestamp(at) if at else None)
            if saved != old and saved["route"] != "unset":
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
                    tmp = Path(out.name)
                    try:
                        out.write(json.dumps(saved).encode())
                        out.flush()
                        os.fsync(out.fileno())
                        os.replace(tmp, path)
                    finally:
                        tmp.unlink(missing_ok=True)
        finally:
            os.close(fd)
        result = {**saved, "action": step}
        if step == "ask_once":
            result["question"] = CARD
        if saved["route"] == "pending":
            deadline = timestamp(saved.get("opened", saved["reserved"])) + WINDOW
            result.update(
                deadline=deadline.isoformat(),
                remaining_ms=max(0, math.ceil((deadline - now).total_seconds() * 1000)),
            )
        return result
    except (
        ImportError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
        OverflowError,
        AttributeError,
        RecursionError,
    ):
        return fallback


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "action", choices=("status", "begin", "shown", "yes", "host", "resume")
    )
    cli.add_argument("--card", help="token for the pending question")
    cli.add_argument(
        "--at", help="verified UTC or offset time of the card or human reply"
    )
    params = cli.parse_args()
    print(json.dumps(choose(params.action, params.card, params.at)))
