"""Bounded observation counters shared by command completions and the existing hooks."""

from __future__ import annotations

import time
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, cast

from harness_core import files, paths, radar
from harness_core.errors import HarnessError

ADVICE = (
    "Long thread. At this boundary run `harness work handoff --check`. "
    "If safe, prepare `harness work handoff --lead`."
)
_COUNTS = (
    "observed_events",
    "observed_edits",
    "observed_commands",
    "commits",
    "boundary_events",
    "compactions_seen",
)
type Row = dict[str, Any]


@dataclass(frozen=True)
class HandoffPolicy:
    observed_events: int = 200
    boundary_events: int = 6
    age_minutes: int = 240
    interval_minutes: int = 120

    def due(self, counts: Row, ts: int) -> bool:
        return bool(counts) and (
            counts["observed_events"] >= self.observed_events
            or counts["boundary_events"] >= self.boundary_events
            or ts - counts["first_seen"] >= self.age_minutes * 60
        )


def validate_handoff(raw: Mapping[str, Any]) -> HandoffPolicy:
    keys = {f.name for f in fields(HandoffPolicy)}
    for key, value in raw.items():
        if key not in keys or type(value) is not int or value <= 0:
            raise HarnessError(
                "workspace_policy_invalid", detail={"key": f"handoff.{key}"}
            )
    return HandoffPolicy(**raw)


def read_slot(slot: Path) -> Row:
    data = files.read_state(slot)
    if not isinstance(data, dict):
        raise HarnessError("handoff_slot_invalid")
    return cast(Row, data)


def _counts(slot: Row, ts: int) -> Row:
    raw = slot.get("handoff", {})
    if not isinstance(raw, dict):
        raise HarnessError("handoff_slot_invalid")
    data = cast(Row, raw)
    data.setdefault("first_seen", ts)
    for k in (*_COUNTS, "first_seen", "last_advice_at", "last_observed_at"):
        value = data.setdefault(k, 0)
        if type(value) is not int or value < 0:
            raise HarnessError("handoff_slot_invalid")
    return data


def _merge(data: Row, native: Row, ts: int) -> None:
    """Fold observations made before a native session first exposed its T3 identity."""
    if "handoff" not in native:
        return
    other = _counts(native, ts)
    counts = _counts(data, ts)
    for key in _COUNTS:
        counts[key] += other[key]
    counts["first_seen"] = min(counts["first_seen"], other["first_seen"])
    if other["last_observed_at"] > counts["last_observed_at"]:
        counts["last_observed_at"] = other["last_observed_at"]
    if other["last_advice_at"] > counts["last_advice_at"]:
        counts.update(last_advice_at=other["last_advice_at"], echo=other.get("echo"))
    data["handoff"] = counts


def stripe(slot: Path) -> Path:
    # Bounded permanent lock files even with many short-lived native sessions.
    return slot.parent / (".slot-" + slot.stem[:2] + ".lock")


def _slots(
    config: paths.HarnessPaths, actor: radar.Actor
) -> tuple[Path, tuple[Path, ...]]:
    from harness_core import watchdog

    primary = watchdog.thread_slot(config, actor.thread_id)
    if actor.steerable:
        return primary, tuple(
            watchdog.thread_slot(config, t)
            for t in sorted(radar.actor_ids(actor) - {actor.thread_id})
        )
    bound = read_slot(primary).get("handoff_thread")
    if bound:
        if not isinstance(bound, str):
            raise HarnessError("handoff_slot_invalid")
        return watchdog.thread_slot(config, bound), (primary,)
    return primary, ()


@contextmanager
def locked_slot(
    config: paths.HarnessPaths, actor: radar.Actor, ts: int
) -> Generator[tuple[Path, Row]]:
    """One serialized update per event. Native hooks follow one alias at most."""
    from harness_core import watchdog

    # At most the T3 ID and two provider IDs. A native event racing a first
    # binding must use the destination selected under the same ordered locks.
    for _ in range(2):
        target, others = _slots(config, actor)
        files.ensure_private_dir(target.parent, base=config.state)
        with ExitStack() as stack:
            for path in sorted({stripe(p) for p in (target, *others)}):
                stack.enter_context(files.exclusive_lock(path, timeout_s=0.25))
            data = read_slot(target)
            if not actor.steerable:
                if others:
                    mapped = read_slot(others[0]).get("handoff_thread")
                    if not mapped or watchdog.thread_slot(config, mapped) != target:
                        continue
                elif data.get("handoff_thread"):
                    continue
            changed: dict[Path, Row] = {}
            if actor.steerable:
                for other in others:
                    alias = read_slot(other)
                    if (
                        # harness: allow-raw-thread-equality The redirect stores the exact writer's slot key.
                        alias.get("handoff_thread") != actor.thread_id
                        or "handoff" in alias
                    ):
                        _merge(data, alias, ts)
                        alias.pop("handoff", None)
                        alias["handoff_thread"] = actor.thread_id
                        changed[other] = alias
            yield target, data
            for other, alias in changed.items():
                watchdog.write_slot(other, alias)
            return
    raise HarnessError("handoff_identity_changed")


def status(
    config: paths.HarnessPaths,
    thread_id: str,
    *,
    now: int | None = None,
) -> Row:
    ts = int(time.time()) if now is None else now
    actor = radar.current_actor()
    # harness: allow-raw-thread-equality Read the slot keyed by the requested writer ID.
    if thread_id != actor.thread_id:
        actor = radar.Actor(thread_id, "agent", False)
    target, others = _slots(config, actor)
    data = read_slot(target)
    if actor.steerable:
        for native in others:
            _merge(data, read_slot(native), ts)
    if "handoff" not in data:
        return {"available": False}
    counters = _counts(data, ts)
    return {
        **{
            k: v
            for k, v in counters.items()
            if k
            in (
                *_COUNTS,
                "first_seen",
                "last_observed_at",
                "last_advice_at",
                "last_boundary",
            )
        },
        "available": True,
    }


def observe(
    data: Row,
    *,
    kind: str,
    ts: int,
    workspace_id: str,
    boundary: str = "",
    policy: HandoffPolicy | None = None,
) -> str:
    """The firing and its optional echo share a last_advice_at watermark."""
    counts = data["handoff"] = _counts(data, ts)
    counts["last_observed_at"] = ts
    if kind == "compaction":
        counts["compactions_seen"] += 1
    elif kind != "start":
        field = {
            "edit": "observed_edits",
            "command": "observed_commands",
            "commit": "commits",
        }[kind]
        counts[field] += 1
        counts["observed_events"] += 1
    if kind in ("edit", "start") and counts.get("echo") == workspace_id:
        counts.pop("echo")
        return ADVICE
    if not boundary:
        return ""
    assert policy is not None
    counts["boundary_events"] += 1
    counts["last_boundary"] = boundary
    last = counts["last_advice_at"]
    if policy.due(counts, ts) and (
        not last or ts - last >= policy.interval_minutes * 60
    ):
        counts.update(last_advice_at=ts, echo=workspace_id)
        return ADVICE
    return ""
