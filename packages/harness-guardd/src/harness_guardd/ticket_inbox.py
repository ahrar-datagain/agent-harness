"""Read the same scoped queues as the dashboard, without marking a visit or responding."""

import argparse
from urllib.parse import urlencode

from harness_tickets.cli import Parser, Usage
from harness_tickets.contract import Document, Problem

from . import ticket_read as gate
from .ticket_context import select
from .ticket_reader import HttpReader, Reader, StdioReader, obj, require

FEEDS = {
    "issues": ("delivery", "list_delivery", "/delivery"),
    "todos": ("delivery", "list_todos", "/delivery/todos"),
    "reminders": ("deadlines", "list_deadline_reminders", "/delivery/reminders"),
    "milestones": ("milestones", "list_milestones", "/milestones"),
}
WORK_VIEWS = (
    "next",
    "active",
    "today",
    "week",
    "overdue",
    "undated",
    "recent",
    "blocked",
    "done",
    "agents",
)
ISSUE_VIEWS = (*WORK_VIEWS, "attention", "input", "failed", "stale")


def options(cli: Parser) -> None:
    cli.description = (
        "Inspect one live page of tickets, to-dos, milestones or my personal reminders."
    )
    cli.add_argument("--kind", choices=tuple(FEEDS), default="issues")
    cli.add_argument(
        "--view",
        choices=ISSUE_VIEWS,
        help="Defaults to attention for issues and next for to-dos",
    )
    cli.add_argument(
        "--mine", action="store_true", help="Include only my assignments and my agents"
    )
    cli.add_argument(
        "--cursor", help="Continue using the same view. A filtered page can be empty."
    )
    cli.add_argument(
        "--page-size", type=int, default=25, help="1 to 200 rows per request"
    )


def read(
    reader: Reader,
    policy: Document,
    args: argparse.Namespace,
    *,
    coverage: bool = False,
) -> Document:
    kind = args.kind
    if (
        not 1 <= args.page_size <= 200
        or args.cursor is not None
        and not args.cursor.strip()
    ):
        raise Usage
    params: Document = {"project": args.key, "limit": args.page_size}
    if args.cursor:
        params["cursor"] = args.cursor
    if kind == "reminders":
        if args.view or args.mine:
            raise Usage
    elif kind == "milestones":
        if args.view:
            raise Usage
        if args.mine:
            params["mine"] = True
    else:
        if kind == "todos" and args.view and args.view not in WORK_VIEWS:
            raise Usage
        params["view"] = args.view or ("attention" if kind == "issues" else "next")
        if args.mine:
            params["mine"] = True
    who, _, features = gate.identity(reader, policy)
    feature, tool, path = FEEDS[kind]
    if feature not in features:
        raise Problem("feature_unavailable")
    if isinstance(reader, StdioReader) and tool in who.get("can_call", []):
        result = reader.call(tool, **params)
    elif isinstance(reader, HttpReader):
        if params.get("mine"):
            params["mine"] = "true"
        result = reader.service.send(path + "?" + urlencode(params))
    else:
        raise Problem("feature_unavailable")
    if kind in ("issues", "todos"):
        require(result["view"] == params["view"])
    require(type(result[kind]) is list and len(result[kind]) <= args.page_size)
    # A stale or reassigned reminder can drop out of a page. Carry even
    # an empty page's continuation instead of treating it as the end.
    cursor = result["next"]
    require(cursor is None or type(cursor) is str and cursor and cursor != args.cursor)
    entries: list[Document] = []
    for raw in result[kind]:
        row = obj(raw)
        require(row["project"] == args.key)
        if kind == "milestones":
            require(type(row["id"]) is str and row["id"])
            entries.append(
                select(
                    row,
                    "id",
                    "project",
                    "version",
                    "title",
                    "name",
                    "status",
                    "state",
                    "start",
                    "target",
                    "due",
                    "due_at",
                    "starts_on",
                    "ends_on",
                    "completed_at",
                    "issue_count",
                    "done_count",
                    "progress",
                    "blocked",
                    "overdue",
                    "updated_at",
                )
            )
            continue
        if kind == "reminders" and row["kind"] == "milestone":
            require(row["key"] is None)
        else:
            gate.check_key(policy, row["key"])
        item = select(row, "key", "id", "project", "title", "updated_at", "due_at")
        if kind == "reminders":
            item.update(
                select(row, "reason", "kind", "source_id", "scheduled_at", "created_at")
            )
        else:
            item.update(
                select(
                    row,
                    "version",
                    "type",
                    "owner",
                    "status",
                    "state",
                    "status_category",
                    "completion_outcome",
                    "due",
                    "date",
                    "deadline",
                    "overdue",
                    "due_today",
                    "context_preview",
                    "context_updated_at",
                    "next_action",
                    "work",
                    "blocked",
                    "needs_input",
                    "stale",
                    "issue_version",
                    "issue_summary",
                    "blocked_reason",
                )
            )
            if row.get("agent"):
                item["agent"] = select(obj(row["agent"]), "name", "provider", "model")
        entries.append(item)
    return {
        "project": args.key,
        "view": params.get("view"),
        "mine": args.mine or kind == "reminders",
        kind: entries,
        "next": cursor,
        **(
            {"scope": ticket_scope(who["workspace"]["id"], args.key)}
            if coverage
            else {}
        ),
    }


def ticket_scope(workspace: str, project: str) -> str:
    from .ticket_reader import stamp

    return stamp(["coordination-reference", workspace, project])
