"""Read the material attached to a ticket, always at the same issue revision."""

import re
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
    if at is None and day is None:
        return {"state": "unscheduled"}
    if at is not None:
        require(isinstance(at, str) and "T" in at)
        instant = datetime.fromisoformat(at)
        require(instant.utcoffset() is not None)
        instant = instant.astimezone(UTC)
        require(day is None or day == instant.date().isoformat())
    elif isinstance(day, str):
        require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day))
        instant = datetime.combine(
            date.fromisoformat(day), time(23, 59, 59, 999000), UTC
        )
    else:
        raise Problem("invalid_response")
    if row["status_category"] == "done":
        state = "closed"
    elif instant < now:
        state = "overdue"
    elif instant.astimezone(now.tzinfo).date() == now.date():
        state = "due_today"
    else:
        state = "upcoming"
    return {
        "state": state,
        "instant": instant.isoformat(),
        "date_only": not at,
        "display": instant.astimezone(now.tzinfo).isoformat(),
    }


def select(row: Document, *keys: str) -> Document:
    return {k: row[k] for k in keys if k in row}


def identifier(value: Any) -> str:
    require(type(value) is str and str(UUID(value)) == value)
    return value


def link(url: str, *, anchor: bool = False) -> str:
    # Only an access-checked HTTPS link is useful here. Never forward a bearer
    # query string or use a link from a ticket as a network request.
    require(type(url) is str and not any(c.isspace() or c in "\\\0" for c in url))
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.username is None
        and not parsed.query
        and (
            not parsed.fragment
            or anchor
            and not re.search(
                "(?i)(?:token|secret|signature|password|credential)=", parsed.fragment
            )
        )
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
        "visibility",
        "contributor",
        "open_url",
    )


def work_item(row: Document, now: datetime | None = None) -> Document:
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
        "blocked_reason",
        "due",
        "note",
        "human_required",
        "proof_required",
        "approved_by",
        "approved_at",
    )
    mode = row.get("owner_mode")
    if "owner_mode" in row:
        require(mode in ("assigned", "inherited", "stale", "unassigned"))
        item["owner_mode"] = mode
    if mode not in ("stale", "unassigned"):
        item.update(select(row, "owner", "owner_name"))
    # Keep evidence labels and permanent links. Agent identity, conversation
    # targets and the originating principal's private source ID stay out.
    if row.get("due"):
        due = row["due"]
        require(type(due) is str)
        item["deadline"] = deadline(
            {
                "due_at" if "T" in due else "due": due,
                "status_category": "done"
                if row["state"] in ("done", "met")
                else "active",
            },
            now or datetime.now(UTC),
        )
    evidence: list[Document] = []
    for value in row.get("evidence", []):
        proof = obj(value)
        evidence.append(
            {**select(proof, "kind", "label"), "url": link(proof["url"], anchor=True)}
        )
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


def current_context(page: Document, summary: Document, version: int) -> Document | None:
    actual = obj(page["summary"])
    # The detail read owns the access fence. Pages may omit the expensive
    # visibility hash but cannot change counts or the handoff revision.
    for field in (
        "issue_version",
        "updated_at",
        "artifact_count",
        "artifacts_visible",
        "visibility_hash",
    ):
        if field != "visibility_hash" or actual.get(field) is not None:
            require(stamp(actual[field]) == stamp(summary[field]))
    if summary["artifact_count"]:
        require(type(summary["visibility_hash"]) is str and summary["visibility_hash"])
    context = page["context"]
    saved = summary["issue_version"]
    if context is None:
        require(saved is None)
        return None
    context = obj(context)
    require(
        type(saved) is int
        and 0 < saved <= version
        and context["issue_version"] == saved
    )
    return select(
        context,
        *CONTEXT_FIELDS,
        "updated_at",
        "issue_version",
        "next_owner_name",
        "contributor",
    )


def feedback(row: Document) -> Document:
    identifier(row["artifact_id"])
    identifier(row["version_id"])
    require(row["kind"] in ("comment", "finding", "instruction"))
    require(type(row["current"]) is bool and type(row["body"]) is str)
    return select(
        row,
        "id",
        "artifact_id",
        "version_id",
        "kind",
        "body",
        "current",
        "created_at",
        "resolved_at",
        "contributor",
    )


def historical(row: Document) -> Document:
    entry = select(
        row,
        "issue_version",
        "updated_at",
        "contributor",
        "added",
        "repinned",
        "removed",
    )
    if row.get("context") is not None:
        entry["context"] = select(
            obj(row["context"]), *CONTEXT_FIELDS, "next_owner_name"
        )
    return entry


def section(
    reader: Reader,
    row: Document,
    kind: str,
    full: bool,
    history: bool = False,
    *,
    now: datetime | None = None,
) -> Iterator[Document]:
    """Advance independent cursors together. Skip a finished stream on further pages."""
    key, version = row["key"], row["version"]
    summary = obj(row["context_summary" if kind == "context" else "work"])
    totals = expected(kind, summary)
    counts: Counter[str] = Counter()
    streams = (
        {"items": "next"}
        if kind == "work"
        else {"artifacts": "next", "feedback": "feedback_next"}
    )
    if kind == "context" and history:
        streams["history"] = "history_next"
    cursors: dict[str, str | None] = dict.fromkeys(streams)
    ids: set[tuple[str, str]] = set()
    seen: set[tuple[str, str]] = set()
    context_hash = None
    while cursors:
        page = reader.page(
            kind,
            key,
            cursors.get("items" if kind == "work" else "artifacts"),
            version=version,
            feedback_cursor=cursors.get("feedback"),
            history_cursor=cursors.get("history"),
        )
        if (
            page["key"] != key
            or type(page["issue_version"]) is not int
            or page["issue_version"] != version
        ):
            raise Problem("changed_during_read")
        if kind == "context":
            context = current_context(page, summary, version)
            if context_hash is None:
                context_hash = stamp(context)
                yield {
                    "context": context,
                    "artifacts_visible": summary["artifacts_visible"],
                    "activity_since_handoff": context is not None
                    and context["issue_version"] < version,
                }
            else:
                require(stamp(context) == context_hash)
        elif "work" in page:
            require(stamp(page["work"]) == stamp(summary))
        following: dict[str, str | None] = {}
        for stream in cursors:
            material = stream in ("items", "artifacts")
            if (
                stream == "feedback"
                and "feedback" not in page
                and "feedback_next" not in page
            ):
                continue
            entries = page[stream]
            require(type(entries) is list)
            for value in cast(list[Any], entries):
                item = obj(value)
                if stream == "history":
                    previous = item["issue_version"]
                    require(type(previous) is int and 0 < previous <= version)
                    item_id = str(previous)
                else:
                    item_id = identifier(item["id"])
                require((stream, item_id) not in ids)
                ids.add((stream, item_id))
                if stream == "history":
                    yield {"previous_change": historical(item)}
                elif stream == "feedback":
                    require(summary["artifacts_visible"] is True)
                    yield {"feedback": feedback(item)}
                else:
                    label = "artifact" if stream == "artifacts" else item["kind"]
                    require(label in totals)
                    counts[label] += 1
                    require(counts[label] <= totals[label])
                    yield {
                        label: artifact(item)
                        if stream == "artifacts"
                        else work_item(item, now)
                    }
            cursor = page[streams[stream]]
            if cursor is None:
                if material:
                    require(all(counts[label] == n for label, n in totals.items()))
                continue
            require(
                type(cursor) is str
                and cursor
                and (stream, cursor) not in seen
                and entries
            )
            seen.add((stream, cursor))
            remaining = sum(totals.values()) - sum(counts.values())
            require(not material or remaining > 0)
            if full or stream == "history":
                following[stream] = cursor
            else:
                yield {"more": stream, **({"remaining": remaining} if material else {})}
        cursors = following


def sections(
    reader: Reader,
    row: Document,
    offered: frozenset[str],
    full: bool,
    history: bool = False,
    *,
    now: datetime | None = None,
) -> Iterator[Document]:
    if offered.intersection({"issues.context", "issues.artifacts"}):
        yield from section(reader, row, "context", full, history)
    else:
        yield {
            "context": None,
            "artifacts_visible": False,
            "reason": "feature_unavailable",
        }
    if "issues.work" in offered:
        yield from section(reader, row, "work", full, now=now)
