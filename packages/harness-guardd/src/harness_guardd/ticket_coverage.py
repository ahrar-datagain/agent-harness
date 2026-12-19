"""Scoped ticket coverage, with an optional local join and no remote mutations."""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

from harness_core import paths
from harness_core.coordination.store import Store, canonical, locate, session
from harness_core.coordination.view import View
from harness_core.errors import HarnessError
from harness_tickets.cli import Parser, Usage
from harness_tickets.contract import Document, Problem

from . import ticket_gate, ticket_inbox
from .ticket_context import identifier, select
from .ticket_reader import Reader, StdioReader, obj, require


def options(cli: Parser, investigation: bool) -> None:
    cli.add_argument(
        "--cursor",
        help="Continue the same view until next is null, including after an empty page.",
    )
    cli.add_argument(
        "--page-size", type=int, default=50, help="1 to 200 rows per request."
    )
    if investigation:
        cli.description = "Read authorized investigation range or event metadata only. Never fetch message text or start capture."
        cli.add_argument(
            "--version", required=True, type=int, help="Reviewed issue version."
        )
        cli.add_argument("--range-id")
        cli.add_argument("--range-version", type=int)
    else:
        cli.description = "Identify missing owners, work, proof, context and deadlines in one live project page."
        cli.add_argument("--mine", action="store_true")
        cli.add_argument(
            "--team",
            action="store_true",
            help="Count visible local project references and revisions. No remote writes.",
        )
        cli.set_defaults(view="recent", kind="issues")


def counts(data: Document, field: str) -> int:
    value = data[field]
    require(type(value) is int and value >= 0)
    return value


def local_matches(
    loc: paths.HarnessPaths, scope: str, issues: dict[str, int], policy: Document
) -> tuple[int, dict[str, Document]]:
    try:
        store = Store(loc, locate(loc, Path.cwd()))
        # A ticket key alone is ambiguous across workspaces. Count a gate
        # only with this project's reviewed tenant and client binding.
        guarded = False
        try:
            enrolled = ticket_gate.locate(loc, store.root)
        except Problem as exc:
            if exc.code != "no_ticket_policy":
                raise
        else:
            guarded = (
                all(
                    enrolled.get(k) == policy.get(k)
                    for k in ("project", "tenant", "client", "client_digest")
                )
                and enrolled["runtime"] == ticket_gate.runtime_stamp()
            )
        with store.open() as db:
            v = View(store, db, session())
            v.allowed()
            # Join the local page in a single transaction *after* the network
            # read. Do not send project identities, task IDs or claims upstream.
            branches: list[str] = []
            if v.meta["workflows"]:
                branches.append("""SELECT j.key issue,l.task,l.revision=j.value matched,1 recorded,0 guarded
                    FROM json_each(:page) j CROSS JOIN ticket_links l INDEXED BY by_issue
                    ON l.scope=:scope AND l.issue=j.key""")
            if guarded:
                branches.append("""SELECT j.key,t.id,0,0,1 FROM json_each(:page) j
                    CROSS JOIN tasks t ON t.ticket=j.key""")
            if not branches:
                return v.meta["updated"], {}
            read = (
                "WITH matched AS ("
                + " UNION ALL ".join(branches)
                + """)
                SELECT m.issue, count(distinct m.task) total,sum(m.matched) matched,
                sum(m.guarded) guarded,sum(m.recorded) recorded FROM matched m JOIN tasks t ON t.id=m.task
                WHERE t.cancelled=0"""
            )
            if not v.wide:
                read += " AND (t.owner=:me OR t.reviewer=:me)"
            rows = db.execute(
                read + " GROUP BY m.issue",
                {"page": canonical(issues), "scope": scope, "me": v.actor},
            )
            return v.meta["updated"], {
                r["issue"]: {
                    "linked": r["total"],
                    "matching_version": r["matched"],
                    "observed_references": r["recorded"],
                    "configured_ticket_checks": r["guarded"],
                }
                for r in rows
            }
    except HarnessError, OSError, sqlite3.Error:
        raise Problem("team_unavailable") from None


def read(
    reader: Reader, policy: Document, args: argparse.Namespace, loc: paths.HarnessPaths
) -> Document:
    page = ticket_inbox.read(reader, policy, args, coverage=True)
    records: list[Document] = []
    versions: dict[str, int] = {}
    gaps: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    for row in page["issues"]:
        number = counts(row, "version")
        require(number > 0 and row["key"] not in versions)
        versions[row["key"]] = number
        work = obj(row["work"])
        amounts = {
            k: counts(work, k)
            for k in (
                "todo_count",
                "todo_done",
                "criterion_count",
                "criterion_met",
                "proof_missing",
                "approval_pending",
                "todo_blocked",
                "failed_count",
            )
        }
        require(
            amounts["todo_done"] <= amounts["todo_count"]
            and amounts["criterion_met"] <= amounts["criterion_count"]
        )
        require(type(work["missing_definition"]) is bool)
        require(type(row["status_category"]) is str and row["status_category"])
        for field in ("overdue", "blocked", "needs_input", "stale"):
            require(type(row[field]) is bool)
        empty = [
            field
            for field in ("owner", "context_updated_at", "next_action")
            if not row.get(field)
        ]
        if (
            not (
                row.get("deadline")
                or row.get("due_at")
                or row.get("date")
                or row.get("due")
            )
            and row["status_category"] != "done"
        ):
            empty.append("deadline")
        if not amounts["todo_count"]:
            empty.append("todos")
        if not amounts["criterion_count"] or work["missing_definition"]:
            empty.append("definition")
        flags = [
            field
            for field in ("overdue", "blocked", "needs_input", "stale")
            if row[field]
        ]
        flags.extend(
            k
            for k in (
                "proof_missing",
                "approval_pending",
                "failed_count",
                "todo_blocked",
            )
            if amounts[k]
        )
        gaps.update(empty + flags)
        totals.update(amounts)
        records.append(
            {
                **select(
                    row,
                    "key",
                    "status_category",
                    "deadline",
                    "due",
                    "due_at",
                    "date",
                    "due_today",
                ),
                "reference": {
                    "scope": page["scope"],
                    "key": row["key"],
                    "version": number,
                },
                "work": amounts,
                "missing": empty,
                "alerts": flags,
            }
        )
    output: Document = {
        "project": args.key,
        "scope": "visible_page",
        "mine": args.mine,
        "issues": records,
        "counts": dict(totals),
        "attention": dict(gaps),
        "next": page["next"],
    }
    if args.team:
        position, links = local_matches(loc, page["scope"], versions, policy)
        output["team_position"] = position
        for item in records:
            local = links.get(
                item["key"],
                {
                    "linked": 0,
                    "matching_version": 0,
                    "observed_references": 0,
                    "configured_ticket_checks": 0,
                },
            )
            item["team"] = local
            if not local["linked"]:
                item["missing"].append("local_reference")
                gaps["local_reference"] += 1
            elif local["observed_references"] != local["matching_version"]:
                item["alerts"].append("reference_changed")
                gaps["reference_changed"] += 1
        output["attention"] = dict(gaps)
    return output


def investigation(
    reader: Reader, policy: Document, args: argparse.Namespace
) -> Document:
    """Only the signed personal client pins workspace identity on every page."""
    if (
        (args.range_id is None) != (args.range_version is None)
        or args.version <= 0
        or (args.range_version is not None and args.range_version <= 0)
    ):
        raise Usage
    params: Document = {
        "key": args.key,
        "issue_version": args.version,
        "limit": args.page_size,
    }
    if args.cursor:
        params["cursor"] = args.cursor
    if args.range_id is not None:
        params.update(
            range_id=identifier(args.range_id),
            range_version=args.range_version,
            metadata_only=True,
        )
    who, _, features = ticket_gate.identity(reader, policy)
    tool = "get_issue_investigation"
    if (
        "issues.investigations" not in features
        or tool not in who.get("can_call", [])
        or not isinstance(reader, StdioReader)
    ):
        raise Problem("feature_unavailable")
    page = reader.call(tool, **params)
    require(page["key"] == args.key and counts(page, "issue_version") == args.version)
    cursor = page["next"]
    require(
        cursor is None
        or type(cursor) is str
        and re.fullmatch(r"[!-~]+", cursor)
        and cursor != args.cursor
    )
    require(type(page["ranges"]) is list and type(page["items"]) is list)
    if args.range_id:
        require(len(page["ranges"]) == 1 and len(page["items"]) <= args.page_size)
    else:
        require(len(page["ranges"]) <= args.page_size and not page["items"])
    ranges: list[Document] = []
    seen: set[str] = set()
    first = 0
    through = None
    for raw in page["ranges"]:
        row = obj(raw)
        rid = identifier(row["id"])
        require(rid not in seen and counts(row, "version") > 0)
        seen.add(rid)
        if args.range_id:
            require(rid == args.range_id and row["version"] == args.range_version)
        source = obj(row["source"])
        first, last = counts(source, "first"), counts(source, "last")
        through = row["checked_through"]
        require(
            first <= last
            and (through is None or type(through) is int and first <= through <= last)
        )
        stored = counts(row, "stored")
        require(counts(row, "omitted") <= stored)
        require(
            stored + counts(row, "gaps")
            == (0 if through is None else through - first + 1)
        )
        require(type(row["paused"]) is bool and row["mode"] in ("snapshot", "follow"))
        ranges.append(
            select(
                row,
                "id",
                "version",
                "paused",
                "mode",
                "checked_through",
                "stored",
                "omitted",
                "gaps",
            )
        )
    events: list[Document] = []
    earlier = -1
    identifiers: set[str] = set()
    omitted = 0
    for raw in page["items"]:
        entry = obj(raw)
        require(
            not entry.keys()
            - {
                "item_id",
                "position",
                "revision",
                "changed_version",
                "actor",
                "kind",
                "state",
                "at",
                "omission",
            }
        )
        position = counts(entry, "position")
        require(
            through is not None and first <= position <= through and position > earlier
        )
        earlier = position
        require(
            type(args.range_version) is int
            and 0 < counts(entry, "changed_version") <= args.range_version
            and counts(entry, "revision") > 0
        )
        iid = entry["item_id"]
        require(
            type(iid) is str
            and re.fullmatch("[a-f0-9]{64}", iid)
            and iid not in identifiers
        )
        identifiers.add(iid)
        require(entry["actor"] in ("user", "assistant", "tool"))
        require(
            entry["kind"]
            in (
                "message",
                "update",
                "hypothesis",
                "support",
                "counter",
                "next_check",
                "plan",
                "action",
                "result",
                "file",
                "decision",
                "handoff",
                "omission",
            )
        )
        require(
            entry["state"]
            in (
                "recorded",
                "proposed",
                "running",
                "executed",
                "verified",
                "failed",
                "omitted",
            )
        )
        require(
            (entry["kind"] == "omission")
            == (entry["state"] == "omitted")
            == ("omission" in entry)
        )
        if "omission" in entry:
            require(
                entry["omission"]
                in ("excluded", "redacted", "unsupported", "unavailable", "withdrawn")
            )
            omitted += 1
        events.append(
            select(
                entry,
                "position",
                "revision",
                "changed_version",
                "actor",
                "kind",
                "state",
                "omission",
            )
        )
    if events:
        require(len(events) <= ranges[0]["stored"] and omitted <= ranges[0]["omitted"])
    return {
        "key": args.key,
        "issue_version": args.version,
        "ranges": ranges,
        "items": events,
        "next": cursor,
    }
