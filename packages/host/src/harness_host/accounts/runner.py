"""The read-only dry run: each check reads, plans and appends one JSON line; nothing is ever acted on.

A check reads, per provider, only the sources the policy configures: T3's provider snapshot (the account in use) and
one usage document (from a loopback URL or a command). It never switches an account, nudges a thread, refreshes a
sign-in, moves a sign-in or writes to any tool's state. Its only write is its own log line. The log is also its
state: a restart reads the log's tail back.
"""

import json
import os
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import BinaryIO

from harness_core.errors import HarnessError
from harness_core.files import (
    ensure_private_dir,
    exclusive_lock,
    open_private_append,
    write_all,
)
from harness_host.accounts._jsonish import arr, num, obj, text
from harness_host.accounts.inputs import open_input
from harness_host.accounts.planner import (
    CHECK_BUDGET_S,
    OUTSIDE,
    Alert,
    InUse,
    Plan,
    allowance_s,
    plan,
)
from harness_host.accounts.policy import (
    Policy,
    PolicyKeeper,
    ProviderPolicy,
    resolve_untils,
)
from harness_host.accounts.proc import HttpResult, ProcResult, http_request, run
from harness_host.accounts.projection import project
from harness_host.accounts.readings import HISTORY, Reading, ReadingBook, Status
from harness_host.accounts.sources.t3cache import T3Snapshot, read_snapshot
from harness_host.accounts.sources.usage_cache import fetch_usage_doc
from harness_host.accounts.sources.usage_command import run_usage_command
from harness_host.accounts.sources.usage_doc import (
    MAX_DOCUMENT_BYTES,
    DocAccount,
    DocProblem,
    UsageDoc,
)

LOG_SCHEMA = "agent-harness/accounts-dryrun/1"
TAIL_BYTES = 256 * 1024  # page size, independent of the number of accounts in a record
# Bound recovery against a damaged or foreign log. Two 1,000-account checks
# measured 1,695,285 bytes. Allow four 1 MiB usage documents per check
# (4.9x measured), pooled across HISTORY for larger or split records.
MAX_HISTORY_BYTES = HISTORY * 4 * MAX_DOCUMENT_BYTES
WAIT_SLICE_S = 30.0  # a wait is cut into slices, so a wall clock that jumps (suspend, NTP) is noticed


class HistoryTooLarge(OSError):
    def __init__(self) -> None:
        super().__init__(
            "accounts_history_too_large: check the log or select a new log"
        )


def _wait(stop: threading.Event, seconds: float) -> object:
    return stop.wait(seconds)


@dataclass
class Env:
    t3_home: Path
    clock: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    runner: Callable[..., ProcResult] = run
    http: Callable[..., HttpResult] = http_request
    budget_s: float = float(CHECK_BUDGET_S)
    wait: Callable[[threading.Event, float], object] = _wait
    calls: dict[str, int] = field(default_factory=lambda: {})

    def count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1


@dataclass
class State:
    book: ReadingBook = field(default_factory=ReadingBook)
    alerts_active: dict[str, dict[str, object]] = field(default_factory=lambda: {})
    pins: dict[str, float] = field(default_factory=lambda: {})
    checks: int = 0


def _no(
    p: str, account: str, now: float, cause: str, detail: str | None = None
) -> Reading:
    """A reading that was not taken: the source was not asked, or could not be."""
    return Reading(
        p,
        account,
        Status.NO_READING,
        now,
        "runner",
        cause=cause,
        detail=detail,
        asked=False,
    )


def in_use_from_t3(
    p: ProviderPolicy, snap: T3Snapshot, now: float, allowance: float
) -> tuple[InUse, str | None]:
    """(the account in use, its identity in memory). The identity never leaves this module."""
    if snap.problem is not None:
        return InUse(None, False, "t3", snap.problem), None
    if not snap.signed_in:
        return InUse(None, True, "t3", "no_sign_in"), None
    if snap.identity is None:
        return InUse(None, False, "t3", "t3_no_identity"), None
    if snap.checked_at is None or now - snap.checked_at > allowance:
        return InUse(None, False, "t3", "t3_identity_stale"), snap.identity
    labels = {a.account.casefold(): a.account for a in p.accounts}
    return InUse(labels.get(snap.identity, OUTSIDE), True, "t3"), snap.identity


def in_use_reading_from_t3(
    p: str, label: str, snap: T3Snapshot, now: float, allowance: float
) -> Reading:
    fresh = (
        snap.usage_checked_at is not None and now - snap.usage_checked_at <= allowance
    )
    if snap.windows and fresh and snap.usage_checked_at is not None:
        return Reading(p, label, Status.OK, snap.usage_checked_at, "t3", snap.windows)
    cause = "t3_no_windows" if not snap.windows else "t3_usage_stale"
    return Reading(p, label, Status.IN_USE_UNREADABLE, now, "t3", cause=cause)


def doc_reading(p: str, label: str, item: DocAccount, *, in_use: bool) -> Reading:
    """One account of a usage document as a reading."""
    if item.status is Status.IN_USE_UNREADABLE and not in_use:
        return Reading(
            p,
            label,
            Status.NO_READING,
            item.read_at,
            "usage",
            cause=item.cause,
            asked=False,
        )
    if item.status is Status.OK:
        return Reading(
            p,
            label,
            Status.OK,
            item.read_at,
            "usage",
            item.windows,
            item.limit_reached,
            item.cause,
        )
    return Reading(
        p,
        label,
        item.status,
        item.read_at,
        "usage",
        cause=item.cause,
        retry_after_s=item.retry_after_s,
        asked=item.asked,
    )


def assemble(
    p: ProviderPolicy,
    snap: T3Snapshot | None,
    doc: UsageDoc | DocProblem | None,
    now: float,
    allowance: float,
) -> tuple[list[Reading], InUse]:
    """The readings of one provider's policy accounts, and the account in use, from what its sources gave."""
    src = p.sources
    labels = {a.account.casefold(): a.account for a in p.accounts}
    entries = (
        {a.identity: a for a in doc.accounts} if isinstance(doc, UsageDoc) else None
    )
    doc_current = (
        next((a for a in doc.accounts if a.in_use), None)
        if isinstance(doc, UsageDoc)
        else None
    )
    identity: str | None = None
    if src is None or src.in_use is None:
        in_use = InUse(None, False, "none", "no_in_use_source")
    elif src.in_use == "t3":
        in_use, identity = in_use_from_t3(
            p, snap or T3Snapshot(p.name, problem="t3_cache_missing"), now, allowance
        )
        if in_use.certain and identity is not None and entries is not None:
            listed = entries.get(identity)
            other = doc_current is not None and doc_current.identity != identity
            if (listed is not None and not listed.in_use) or other:
                # T3 and the usage tool name different accounts in use: a switch in flight, or one of them behind.
                in_use = InUse(None, False, "t3", "t3_and_usage_disagree")
    elif not isinstance(doc, UsageDoc):
        in_use = InUse(
            None, False, "usage", doc.code if doc is not None else "no_usage_source"
        )
    elif doc_current is None:
        in_use = InUse(None, True, "usage", "no_sign_in")
    else:
        identity = doc_current.identity
        in_use = InUse(labels.get(identity, OUTSIDE), True, "usage")
        if (
            snap is not None
            and snap.problem is None
            and snap.signed_in
            and snap.identity not in (None, identity)
        ):
            in_use = InUse(None, False, "usage", "t3_and_usage_disagree")
    readings: list[Reading] = []
    if in_use.certain and in_use.account is not None:
        entry = (
            entries.get(identity)
            if entries is not None and identity is not None
            else None
        )
        if entry is not None:
            readings.append(doc_reading(p.name, in_use.account, entry, in_use=True))
        elif snap is not None and src is not None and src.in_use == "t3":
            readings.append(
                in_use_reading_from_t3(p.name, in_use.account, snap, now, allowance)
            )
        else:
            readings.append(
                Reading(
                    p.name,
                    in_use.account,
                    Status.IN_USE_UNREADABLE,
                    now,
                    "runner",
                    cause="no_in_use_reading",
                )
            )
    has_usage = src is not None and (
        src.usage_url is not None or bool(src.usage_command)
    )
    for a in p.accounts:
        if a.account == in_use.account:
            continue
        ident = a.account.casefold()
        if not in_use.certain and identity is not None and ident == identity:
            readings.append(_no(p.name, a.account, now, "in_use_uncertain"))
        elif not has_usage:
            readings.append(_no(p.name, a.account, now, "no_source_configured"))
        elif entries is None:
            readings.append(
                _no(
                    p.name,
                    a.account,
                    now,
                    "source_failed",
                    doc.code if isinstance(doc, DocProblem) else None,
                )
            )
        elif (entry := entries.get(ident)) is None:
            readings.append(_no(p.name, a.account, now, "unknown_to_tools"))
        elif entry.in_use and not in_use.certain:
            readings.append(_no(p.name, a.account, now, "in_use_uncertain"))
        else:
            readings.append(doc_reading(p.name, a.account, entry, in_use=False))
    return readings, in_use


@dataclass(frozen=True, slots=True)
class Collected:
    readings: list[Reading]
    in_use: dict[str, InUse]
    notes: dict[str, dict[str, object]]


def collect(policy: Policy, env: Env, now: float, deadline: float) -> Collected:
    """One read of every configured source: at most one T3 snapshot and one usage document per provider."""
    allowance = allowance_s(policy)
    readings: list[Reading] = []
    in_use: dict[str, InUse] = {}
    notes: dict[str, dict[str, object]] = {}
    for p in policy.providers:
        src = p.sources
        note: dict[str, object] = {"sources": "none" if src is None else "configured"}
        notes[p.name] = note
        if env.monotonic() >= deadline - 1:
            readings.extend(
                _no(p.name, a.account, now, "check_budget") for a in p.accounts
            )
            in_use[p.name] = InUse(None, False, "runner", "check_budget")
            continue
        snap: T3Snapshot | None = None
        if src is not None and src.in_use is not None:
            env.count("t3_snapshot_read")
            snap = read_snapshot(p.name, env.t3_home)
            note["t3"] = {
                "problem": snap.problem,
                "shape": snap.shape,
                "version": snap.version,
                "windows": len(snap.windows),
                "usage_age_s": None
                if snap.usage_checked_at is None
                else max(0, round(now - snap.usage_checked_at)),
                "clock_skew": any(
                    t is not None and t > now
                    for t in (snap.checked_at, snap.usage_checked_at)
                ),
            }
        doc: UsageDoc | DocProblem | None = None
        if src is not None and src.usage_url is not None:
            env.count("usage_url")
            doc = fetch_usage_doc(
                src.usage_url, src.usage_key_file, deadline=deadline, http=env.http
            )
        elif src is not None and src.usage_command:
            env.count("usage_command")
            doc = run_usage_command(
                src.usage_command,
                deadline=deadline,
                now_monotonic=env.monotonic,
                runner=env.runner,
            )
        if isinstance(doc, DocProblem):
            note["usage"] = doc.code
            if doc.shape is not None:
                note["usage_shape"] = doc.shape
        elif doc is not None:
            note["usage"] = f"ok: {len(doc.accounts)} accounts"
        r, iu = assemble(p, snap, doc, now, allowance)
        readings.extend(r)
        in_use[p.name] = iu
    return Collected(readings, in_use, notes)


def runner_alerts(c: Collected) -> list[Alert]:
    """Source problems, one alert per provider and cause."""
    out: list[Alert] = []
    for provider, note in c.notes.items():
        if note.get("sources") == "none":
            out.append(Alert(provider, None, "no_source_configured"))
        usage = note.get("usage")
        if isinstance(usage, str) and not usage.startswith("ok"):
            out.append(Alert(provider, None, usage))
    return out


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def check(
    keeper: PolicyKeeper, env: Env, state: State
) -> tuple[dict[str, object], State, Plan | None]:
    """One check: read, plan, and the log record. Nothing else is written or done."""
    now = env.clock()
    start = env.monotonic()
    deadline = start + env.budget_s
    env.calls.clear()
    reload = keeper.reload()
    record: dict[str, object] = {
        "schema": LOG_SCHEMA,
        "dry_run": True,
        "at": _iso(now),
        "at_epoch": now,
        "check": state.checks + 1,
        "policy": {
            "status": reload.status,
            "sha256": reload.sha256,
            "valid_sha256": None if reload.policy is None else reload.policy.sha256,
            "problems": [pr.render() for pr in reload.problems],
        },
    }
    extra: list[Alert] = []
    if reload.status == "invalid" and reload.sha256:
        extra.append(Alert("policy", None, f"policy_invalid:{reload.sha256[:12]}"))
    if reload.status == "missing":
        extra.append(Alert("policy", None, "policy_missing"))
    if reload.policy is None:
        record["error"] = "no_valid_policy"
        alerts = {a.key: a.to_json() for a in extra}
        record.update(_alert_fields(state.alerts_active, alerts))
        return record, State(state.book, alerts, state.pins, state.checks + 1), None
    policy, pins = resolve_untils(reload.policy, state.pins, now)
    collected = collect(policy, env, now, deadline)
    book = state.book.add(collected.readings)
    result = plan(policy, book, collected.in_use, now)
    steps, complete = project(policy, book, collected.in_use, now)
    current = {
        a.key: a.to_json() for a in (*result.alerts, *runner_alerts(collected), *extra)
    }
    elapsed = env.monotonic() - start
    record.update(
        {
            "readings": [r.to_json() for r in collected.readings],
            "in_use": {
                k: {
                    "account": v.account,
                    "certain": v.certain,
                    "source": v.source,
                    "cause": v.cause,
                }
                for k, v in collected.in_use.items()
            },
            "views": [v.to_json() for v in result.views],
            "decisions": [d.to_json() for d in result.decisions],
            "would": [_would(d.to_json()) for d in result.decisions],
            "next_wake": _iso(result.next_wake),
            "next_wake_epoch": result.next_wake,
            "wake_reason": result.wake_reason,
            "next_event_epoch": result.next_event,
            "projection": {"steps": [s.to_json() for s in steps], "complete": complete},
            "pins": pins,
            "last_ok": [r.to_json() for r in book.last_ok.values()],
            "notes": collected.notes,
            "calls": dict(env.calls),
            "outside_calls_by_runner": 0,
            "check_ms": round(elapsed * 1000),
            "budget_exceeded": elapsed > env.budget_s,
        }
    )
    record.update(_alert_fields(state.alerts_active, current))
    return record, State(book, current, pins, state.checks + 1), result


def _alert_fields(
    active: Mapping[str, object], current: Mapping[str, dict[str, object]]
) -> dict[str, object]:
    return {
        "alerts_new": [v for k, v in current.items() if k not in active],
        "alerts_cleared": sorted(k for k in active if k not in current),
        "alerts_active": dict(current),
    }


def _would(d: Mapping[str, object]) -> str:
    action, provider, account = d.get("action"), d.get("provider"), d.get("account")
    if action == "switch":
        return f"WOULD switch {provider} from {d.get('from')} to {account} ({d.get('reason')})"
    if action == "park":
        return f"WOULD park {provider} on {account} until {_iso(num(d.get('park_until')))} ({d.get('reason')})"
    if action == "resume":
        return f"WOULD resume {provider} on {account} ({d.get('reason')})"
    if action == "alert":
        return f"WOULD only alert for {provider} ({d.get('reason')})"
    if action == "report":
        return f"{provider}: report only"
    return f"WOULD stay on {account} for {provider} ({d.get('reason')})"


def _tail_lines(stream: BinaryIO) -> Generator[bytes]:
    """Newest complete lines first, in fixed-size reads. Never buffer a torn suffix."""
    pos = stream.seek(0, os.SEEK_END)
    parts: deque[bytes] | None = None
    remaining = MAX_HISTORY_BYTES
    while pos:
        if not remaining:
            raise HistoryTooLarge
        size = min(pos, TAIL_BYTES, remaining)
        if remaining > MAX_HISTORY_BYTES // 5 >= remaining - size:
            print(
                f"accounts_history_near_limit bytes_read={MAX_HISTORY_BYTES - remaining + size}",
                file=sys.stderr,
            )
        remaining -= size
        pos -= size
        stream.seek(pos)
        block = stream.read(size)
        if len(block) != size:
            raise OSError("log changed during read")
        right = size
        while True:
            i = block.rfind(b"\n", 0, right)
            if parts is not None:
                parts.appendleft(block[i + 1 : right])
                if i >= 0 or pos == 0:
                    yield b"".join(parts)
            if i < 0:
                break
            parts = deque()
            right = i


def log_records(log_path: Path) -> list[dict[str, object]]:
    """Page back to the last HISTORY complete checks, even when one spans several pages."""
    records: list[dict[str, object]] = []
    try:
        with open_input(log_path) as stream:
            for line in _tail_lines(stream):
                try:
                    record = obj(json.loads(line))
                except ValueError, RecursionError:
                    continue
                if record is not None and record.get("schema") == LOG_SCHEMA:
                    records.append(record)
                    if len(records) == HISTORY:
                        break
    except FileNotFoundError:
        return []
    records.reverse()
    return records


def restore(log_path: Path) -> State:
    """Recover recent readings, last known windows, alerts and pins."""
    return state_from_records(log_records(log_path))


def state_from_records(records: list[dict[str, object]]) -> State:
    if not records:
        return State()
    book = ReadingBook()
    for rec in records[-HISTORY:]:
        book = book.add(
            r
            for r in (Reading.from_json(x) for x in arr(rec.get("readings")) or [])
            if r is not None
        )
    newest = records[-1]
    last_ok = {
        (r.provider, r.account): r
        for r in (Reading.from_json(x) for x in arr(newest.get("last_ok")) or [])
        if r is not None and r.status is Status.OK
    }
    merged = dict(last_ok)
    merged.update(book.last_ok)
    book = ReadingBook(book.history, merged)
    alerts: dict[str, dict[str, object]] = {}
    for k, v in (obj(newest.get("alerts_active")) or {}).items():
        o = obj(v)
        if o is not None:
            alerts[k] = o
    pins = {
        k: n
        for k, v in (obj(newest.get("pins")) or {}).items()
        if (n := num(v)) is not None
    }
    checks = num(newest.get("check"))
    return State(book, alerts, pins, int(checks or 0))


@contextmanager
def _signals(stop: threading.Event) -> Generator[None]:
    def handler(signum: int, frame: FrameType | None) -> None:
        stop.set()

    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old_term = signal.signal(signal.SIGTERM, handler)
    old_int = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


def next_wake(start: float, check_s: int, now: float, event: float | None) -> float:
    """The next tick of the check grid after `now`, or the plan's earlier event. The grid never drifts and a late
    check never causes a burst of catch-up checks."""
    k = int((now - start) // check_s) + 1
    tick = start + k * check_s
    return min(tick, event) if event is not None and event > now else tick


def _append_record(log_path: Path, record: dict[str, object]) -> None:
    line = (json.dumps(record, sort_keys=True) + "\n").encode()
    fd = open_private_append(log_path)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            # Isolate a torn final record in the same append as the new one.
            line = b"\n" + line
        # The runner holds its exclusive log lock across all short writes.
        write_all(fd, line)
    finally:
        os.close(fd)


def run_dry(
    policy_path: Path,
    log_path: Path,
    env: Env,
    *,
    max_checks: int | None = None,
    stop: threading.Event | None = None,
    on_record: Callable[[dict[str, object]], None] | None = None,
) -> int:
    """Run checks until stopped (or `max_checks`). Returns an exit code."""
    stop = stop or threading.Event()
    try:
        ensure_private_dir(log_path.parent)
        with (
            exclusive_lock(log_path.with_name(log_path.name + ".lock"), timeout_s=0),
            _signals(stop),
        ):
            state = restore(log_path)
            keeper = PolicyKeeper(policy_path)
            start = env.clock()
            done = 0
            while not stop.is_set():
                record, state, result = check(keeper, env, state)
                _append_record(log_path, record)
                if on_record is not None:
                    on_record(record)
                done += 1
                if keeper.policy is None and done == 1:
                    return 2
                if max_checks is not None and done >= max_checks:
                    break
                check_s = keeper.policy.check_s if keeper.policy is not None else 300
                wake = next_wake(
                    start,
                    check_s,
                    env.clock(),
                    None if result is None else result.next_event,
                )
                while not stop.is_set():
                    left = wake - env.clock()
                    if left <= 0:
                        break
                    env.wait(stop, min(left, WAIT_SLICE_S))
    except HistoryTooLarge as exc:
        print(exc, file=sys.stderr)
        return 2
    except (HarnessError, OSError) as exc:
        if isinstance(exc, HarnessError) and exc.code in (
            "state_lock_busy",
            "state_lock_reentrant",
        ):
            return 75
        print("accounts: cannot access private runner state", file=sys.stderr)
        return 2
    return 0


def describe(record: Mapping[str, object]) -> str:
    """A short line for a person: what the check would do."""
    would = arr(record.get("would")) or []
    return "; ".join(t for t in (text(w) for w in would) if t) or str(
        record.get("error") or "nothing planned"
    )
