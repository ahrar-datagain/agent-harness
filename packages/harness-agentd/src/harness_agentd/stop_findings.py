"""Combine one original turn's findings. Only the lifecycle owner may deliver.

Collect all producers before proposing a request. At delivery recheck cancellation
and atomically consume the key, retaining it through continuations. A continuation
provides no person authority, even when it asks for mandatory wrap-up.
"""

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from harness_core import publication
from harness_core.errors import HarnessError

# Tenant, project, session, run (including subagent), original turn.
type Identity = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class End:
    identity: Identity
    answer: str | None = field(repr=False)
    outcome: str
    idle: bool
    visible: bool
    supported: bool
    active: bool
    used: bool


@dataclass(frozen=True, slots=True)
class Item:
    category: str
    pointer: str
    identity: Identity
    open: bool = True


@dataclass(frozen=True, slots=True)
class Request:
    key: Identity
    message: str
    origin: Literal["continuation"] = "continuation"


@dataclass(frozen=True, slots=True)
class Result:
    findings: tuple[Item, ...]
    requests: tuple[Request, ...] = ()
    gaps: tuple[str, ...] = ()


_WORK = ("wrap_up", "cleanup", "evidence", "disclosure")
_HEX = re.compile("[0-9a-f]{64}")


def _digest(value: str) -> bool:
    return type(value) is str and _HEX.fullmatch(value) is not None


def _identity(key: Identity) -> bool:
    return type(key) is tuple and len(key) == 5 and all(map(_digest, key))


def _history(
    history: tuple[publication.PublicationStamp, ...], ids: frozenset[str]
) -> dict[str, publication.PublicationStamp]:
    """Only recorder-supplied receipts. OM-T compares the actual quoted header."""
    result: dict[str, publication.PublicationStamp] = {}
    if type(history) is not tuple:
        return result
    for stamp in history:
        if type(stamp) is not publication.PublicationStamp:
            return {}
        if stamp.event_id not in ids:
            continue
        receipt = publication.PublicationStamp.from_dict(stamp.to_dict())
        if (
            receipt.event_id in result
            or receipt.clock_status != "ok"
            or receipt.published_at is None
            or receipt.published_at.tz == "unknown"
        ):
            return {}
        result[receipt.event_id] = receipt
    return result


def _work(items: tuple[Item, ...], key: Identity, gaps: set[str]) -> tuple[Item, ...]:
    by_key: dict[tuple[str, str], Item] = {}
    if type(items) is not tuple:
        gaps.add("invalid_findings")
        return ()
    for item in items:
        try:
            if (
                type(item) is not Item
                or type(item.category) is not str
                or item.category not in _WORK
                or not _digest(item.pointer)
                or not _identity(item.identity)
                or item.identity != key
                or type(item.open) is not bool
            ):
                gaps.add("invalid_finding")
                continue
            index = item.category, item.pointer
            prior = by_key.setdefault(index, item)
            if prior.open != item.open:
                gaps.add("conflicting_state")
                if item.open:
                    by_key[index] = item
        except AttributeError:
            gaps.add("invalid_finding")
    pending = tuple(item for item in by_key.values() if item.open)
    return tuple(i for i in pending if i.category == "wrap_up") + tuple(
        i for i in pending if i.category != "wrap_up"
    )


def _message(work: tuple[Item, ...], time_finding: bool) -> str:
    counts = Counter(i.category for i in work)
    parts: list[str] = []
    if counts["wrap_up"]:
        parts.append(f"Wrap up before compaction ({counts['wrap_up']}).")
    remaining = ", ".join(
        f"{kind} ({counts[kind]})" for kind in _WORK[1:] if counts[kind]
    )
    if remaining:
        parts.append(
            f"Address the recorded findings for {remaining} within the existing scope."
        )
    if time_finding:
        parts.append("Omit the time header or unverified quotation.")
    parts.append(
        "Finish with the complete, corrected answer, so the last message stands on its own."
    )
    return " ".join(parts)


def combine_stop_findings(
    turn: End,
    findings: tuple[Item, ...],
    *,
    history: tuple[publication.PublicationStamp, ...] = (),
) -> Result:
    """Preserve independent findings even if text is unavailable or already visible."""
    try:
        if type(turn) is not End:
            return Result((), gaps=("invalid_turn",))
        gaps: set[str] = set()
        warning = None
        if type(turn.answer) is str:
            try:
                verdict = publication.check_author_time(
                    turn.answer, legacy=True, lookup=lambda ids: _history(history, ids)
                )
                if verdict.action != "allow":
                    warning = verdict.reason
            except HarnessError as exc:
                gaps.add(exc.code)
            except Exception:
                gaps.add("unavailable")
        elif turn.answer is None:
            gaps.add("no_last_message")
        else:
            gaps.add("invalid_answer")
        if not _identity(turn.identity):
            return Result((), gaps=("invalid_turn",))
        work = _work(findings, turn.identity, gaps)
        retained = work
        if warning and type(turn.answer) is str:
            pointer = hashlib.sha256(
                turn.answer.encode("utf-8", "surrogatepass")
            ).hexdigest()
            retained += (Item(warning, pointer, turn.identity),)
        flags = (turn.idle, turn.visible, turn.supported, turn.active, turn.used)
        if any(type(f) is not bool for f in flags) or type(turn.outcome) is not str:
            gaps.add("invalid_turn")
            return Result(retained, gaps=tuple(sorted(gaps)))
        if turn.visible:
            gaps.add("already_streamed")
        blocked: set[str] = set()
        if turn.outcome != "normal":
            blocked.add(
                turn.outcome
                if turn.outcome in ("failed", "cancelled", "interrupted")
                else "unsupported"
            )
        if not turn.idle:
            blocked.add("not_idle")
        if not turn.supported:
            blocked.add("unsupported")
        if turn.active:
            blocked.add("continuation_active")
        if turn.used:
            blocked.add("continuation_used")
        requests = ()
        if work and not blocked and "invalid_answer" not in gaps:
            requests = (Request(turn.identity, _message(work, warning is not None)),)
        return Result(retained, requests, tuple(sorted(gaps | blocked)))
    except HarnessError as exc:
        return Result((), gaps=(exc.code,))
    except Exception:
        return Result((), gaps=("unavailable",))
