"""Read the material attached to a ticket, always at the same issue revision."""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from harness_tickets.contract import Document, Problem

from .ticket_reader import Reader, obj, require, stamp

CONTEXT_FIELDS = (
    "objective",
    "update",
    "completed",
    "in_progress",
    "blockers",
    "rationale",
    "next_action",
    "next_owner",
)


def deadline(row: Document, now: datetime) -> Document:
    """Use the service's exact instant and UTC end of day for all-day issues."""
    at, day = row.get("due_at"), row.get("due")
    if not at and not day:
        return {"state": "unscheduled"}
    if at:
        instant = datetime.fromisoformat(at)
        require(instant.utcoffset() is not None)
        instant = instant.astimezone(UTC)
    elif isinstance(day, str):
        instant = datetime.combine(
            date.fromisoformat(day), time(23, 59, 59, 999000), UTC
        )
    else:
        raise Problem("invalid_response")
    if row["status_category"] == "done":
        state = "closed"
    elif instant < now:
        state = "overdue"
    elif instant.date() == now.astimezone(UTC).date():
        state = "due_today_utc"
    else:
        state = "upcoming"
    return {"state": state, "instant": instant.isoformat(), "date_only": not at}


def select(row: Document, *keys: str) -> Document:
    return {k: row[k] for k in keys if k in row}


def identifier(value: Any) -> str:
    require(type(value) is str and str(UUID(value)) == value)
    return value


def link(url: str) -> str:
    # Only an access-checked HTTPS link is useful here. Never forward a bearer
    # query string or use a link from a ticket as a network request.
    require(type(url) is str and not any(c.isspace() or c in "\\\0" for c in url))
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.username is None
        and not parsed.query
        and not parsed.fragment
    )
    return url


def artifact(row: Document) -> Document:
    key = identifier(row["id"])
    require(type(row["available"]) is bool)
    if not row["available"]:
        return {"id": key, "available": False}
    identifier(row["site_id"])
    identifier(row["version_id"])
    require(type(row["path"]) is str and row["path"] and type(row["purpose"]) is str)
    link(row["open_url"])
    return select(
        row,
        "id",
        "available",
        "site_id",
        "version_id",
        "path",
        "name",
        "purpose",
        "content_type",
        "added_at",
        "source_updated_at",
        "work_id",
        "newer_version",
        "open_url",
    )


def work_item(row: Document) -> Document:
    kind = row["kind"]
    require(kind in ("todo", "criterion"))
    require(type(row["title"]) is str and row["title"].strip())
    states = (
        ("open", "in_progress", "blocked", "done")
        if kind == "todo"
        else ("open", "met", "failed")
    )
    require(row["state"] in states)
    item = select(
        row,
        "id",
        "kind",
        "title",
        "position",
        "state",
        "owner",
        "owner_name",
        "blocked_reason",
        "due",
        "note",
        "human_required",
        "proof_required",
        "approved_by",
        "approved_at",
    )
    # Keep evidence labels and permanent links. Agent identity, conversation
    # targets and the originating principal's private source ID stay out.
    evidence: list[Document] = []
    for value in row.get("evidence", []):
        proof = obj(value)
        evidence.append({**select(proof, "kind", "label"), "url": link(proof["url"])})
    if evidence:
        item["evidence"] = evidence
    return item


def expected(kind: str, summary: Document) -> dict[str, int]:
    if kind == "context":
        visible = summary["artifacts_visible"]
        count = summary["artifact_count"]
        require(type(visible) is bool)
        if not visible:
            require(count is None or count == 0)
            return {"artifact": 0}
        totals = {"artifact": count}
    else:
        totals = {
            "todo": summary["todo_count"],
            "criterion": summary["criterion_count"],
        }
    require(all(type(n) is int and n >= 0 for n in totals.values()))
    return totals


def section(reader: Reader, row: Document, kind: str, full: bool) -> Iterator[Document]:
    """Stream at most one service page at a time. IDs and cursors detect omissions and repeats."""
    key, version = row["key"], row["version"]
    summary = obj(row["context_summary" if kind == "context" else "work"])
    totals = expected(kind, summary)
    counts: Counter[str] = Counter()
    ids: set[str] = set()
    cursors: set[str] = set()
    cursor = None
    context_hash = None
    while True:
        page = reader.page(kind, key, cursor, version=version)
        if (
            page["key"] != key
            or type(page["issue_version"]) is not int
            or page["issue_version"] != version
        ):
            raise Problem("changed_during_read")
        if kind == "context":
            require(stamp(page["summary"]) == stamp(summary))
            context = page["context"]
            saved = summary["issue_version"]
            if context is not None:
                context = obj(context)
                require(
                    type(saved) is int
                    and 0 < saved <= version
                    and context["issue_version"] == saved
                )
                context = select(
                    context, *CONTEXT_FIELDS, "updated_at", "issue_version"
                )
            else:
                require(saved is None)
            if cursor is None:
                context_hash = stamp(context)
                yield {
                    "context": context,
                    "artifacts_visible": summary["artifacts_visible"],
                    "activity_since_handoff": saved is not None and saved < version,
                }
            else:
                require(stamp(context) == context_hash)
            entries = page["artifacts"]
        else:
            if "work" in page:
                require(stamp(page["work"]) == stamp(summary))
            entries = page["items"]
        require(type(entries) is list)
        for value in cast(list[Any], entries):
            item = obj(value)
            item_id = identifier(item["id"])
            require(item_id not in ids)
            ids.add(item_id)
            label = "artifact" if kind == "context" else item["kind"]
            require(label in totals)
            counts[label] += 1
            require(counts[label] <= totals[label])
            yield {label: artifact(item) if kind == "context" else work_item(item)}
        cursor = page["next"]
        if cursor is None:
            require(all(counts[label] == n for label, n in totals.items()))
            return
        require(
            type(cursor) is str
            and cursor
            and cursor not in cursors
            and entries
            and len(ids) < sum(totals.values())
        )
        if not full:
            yield {"more": kind, "remaining": sum(totals.values()) - len(ids)}
            return
        cursors.add(cursor)


def sections(
    reader: Reader, row: Document, offered: frozenset[str], full: bool
) -> Iterator[Document]:
    if "issues.context" in offered or "issues.artifacts" in offered:
        yield from section(reader, row, "context", full)
    elif not full:
        yield {
            "context": None,
            "artifacts_visible": False,
            "reason": "feature_unavailable",
        }
    if "issues.work" in offered:
        yield from section(reader, row, "work", full)
