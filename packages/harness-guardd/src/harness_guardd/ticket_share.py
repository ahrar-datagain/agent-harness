"""Read a ticket without selecting it, or send an explicit, versioned handoff."""

import argparse
import json
import re
import signal
import sys
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from harness_core import files, paths
from harness_tickets.cli import ISSUE, PROJECT, Parser, Usage, unique
from harness_tickets.contract import Document, Problem, invalid_number

from . import mcp, ticket_context, ticket_coverage, ticket_inbox, tickets
from . import ticket_gate as gate
from .ticket_reader import HttpReader, Reader, StdioReader, connect, obj, require, stamp


def steps(body: Document) -> Document:
    """Translate only approved steps. Never infer completion, removal or sign-off."""
    require(set(body) == {"items"} and type(body["items"]) is list and body["items"])

    def scoped(value: object) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise Usage
        return stamp(["local-step", value])

    items: list[Document] = []
    seen: set[str] = set()
    parents: dict[str, str] = {}
    for raw in body["items"]:
        part = obj(raw)
        require(
            not part.keys()
            - {
                "ref",
                "parent_ref",
                "revision",
                "title",
                "state",
                "note",
                "blocked_reason",
                "due",
                "position",
                "owner",
            }
        )
        ref = scoped(part.pop("ref"))
        require(ref not in seen)
        seen.add(ref)
        rev = part.pop("revision")
        require(type(rev) is int and 0 < rev <= 2**53 - 1)
        source: Document = {"id": ref, "revision": rev}
        if "parent_ref" in part:
            parents[ref] = source["parent_id"] = scoped(part.pop("parent_ref"))
        require(type(part["title"]) is str and part["title"].strip())
        require(part["state"] in ("open", "in_progress", "blocked", "done"))
        require((part["state"] == "blocked") == ("blocked_reason" in part))
        require(part.get("owner", "me") == "me")
        for field in ("blocked_reason", "note", "due"):
            if field in part and not (field == "due" and part[field] is None):
                require(type(part[field]) is str and part[field].strip())
        if "position" in part:
            require(type(part["position"]) is int and 0 <= part["position"] < 2**31)
        items.append({**part, "kind": "todo", "source": source})
    # Follow each submitted parent edge once. An already stored parent may
    # be outside this partial batch.
    for point in seen:
        path: set[str] = set()
        while point in parents:
            path.add(point)
            point = parents.pop(point)
            require(point not in path)
    return {"items": items}


def bind_steps(body: Document, workspace: str, key: str) -> None:
    """Use the verified immutable workspace ID even if the configured alias changed."""
    for step in body["items"]:
        source = step["source"]
        for field in ("id", "parent_id"):
            if field in source:
                source[field] = stamp(["ticket-step", workspace, key, source[field]])
        step["id"] = str(uuid.uuid5(uuid.NAMESPACE_OID, source["id"]))


def parse_body(request_id: str, *, progress: bool) -> Document:
    """Only the chosen description and exact pointers may leave the machine."""
    try:
        if sys.stdin.isatty():
            raise Usage
        body = obj(
            json.load(
                sys.stdin, object_pairs_hook=unique, parse_constant=invalid_number
            )
        )
        if progress:
            body = steps(body)
        else:
            require(body and not body.keys() - {"context", "artifacts", "feedback"})
        require("feedback" not in body or "artifacts" not in body)
        if "context" in body:
            card = obj(body["context"])
            require(card and not card.keys() - set(ticket_context.CONTEXT_FIELDS))
            for value in card.values():
                require(value is None or type(value) is str and value.strip())
            if card.get("next_owner") not in (None, "me"):
                ticket_context.identifier(card["next_owner"])
        for field in ("artifacts", "feedback"):
            if field not in body:
                continue
            entries = body[field]
            require(type(entries) is list and entries)
            seen: set[str] = set()
            for index, item in enumerate(cast(list[Any], entries)):
                ref = obj(item)
                if "id" not in ref and "remove" not in ref and "action" not in ref:
                    ref["id"] = str(
                        uuid.uuid5(uuid.UUID(request_id), f"{field}/{index}")
                    )
                identifier = ticket_context.identifier(ref["id"])
                require(identifier not in seen)
                seen.add(identifier)
                if field == "feedback":
                    if "action" in ref:
                        require(
                            set(ref) == {"id", "action"}
                            and ref["action"] in ("resolve", "recheck")
                        )
                    else:
                        require(
                            set(ref)
                            == {"id", "artifact_id", "version_id", "kind", "body"}
                        )
                        ticket_context.identifier(ref["artifact_id"])
                        ticket_context.identifier(ref["version_id"])
                        require(ref["kind"] in ("finding", "comment"))
                        require(type(ref["body"]) is str and ref["body"].strip())
                    continue
                if ref.get("remove") is True:
                    require(set(ref) == {"id", "remove"})
                    continue
                require(
                    not ref.keys()
                    - {"id", "site_id", "version_id", "path", "purpose", "work_id"}
                )
                for k in ("site_id", "version_id"):
                    ticket_context.identifier(ref[k])
                if ref.get("work_id") is not None:
                    ticket_context.identifier(ref["work_id"])
                path = ref["path"]
                require(
                    type(path) is str
                    and unquote(path) == path
                    and path.isprintable()
                    and not path.startswith(
                        ("_v/", "_grant/", "_comments/", "_review/")
                    )
                    and not any(c in path for c in ("\\", "?", "#", ":"))
                    and not {"", ".", ".."}.intersection(path.split("/"))
                )
                require(type(ref["purpose"]) is str and ref["purpose"].strip())
        # Keep temporary storage credentials out even when embedded in prose.
        if re.search(
            r"(?i)https?://\S+[?&](?:x-amz-signature|x-goog-signature|signature|sig|access_token|token)=",
            json.dumps(body),
        ):
            raise Problem("private_data")
        return body
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        if isinstance(error, Problem) and error.code == "private_data":
            raise
        raise Usage from None


def connection(
    args: argparse.Namespace, loc: paths.HarnessPaths
) -> tuple[Document, Path | None]:
    """A signed-in reader can inspect a different project without altering the task."""
    explicit = args.tenant is not None
    if args.mcp_client and not explicit:
        raise Usage
    if explicit and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.tenant):
        raise Usage
    if not explicit or args.action in ("handoff", "progress"):
        try:
            slot = gate.session(loc)
        except Problem as exc:
            if exc.code != "no_session":
                raise
            slot = None
        current = obj(files.read_state(slot)) if slot else {}
        try:
            policy = gate.bound(loc, current, None)
        except Problem as exc:
            if current or exc.code != "no_ticket_policy":
                raise
        else:
            if policy["project"] != args.key.partition("-")[0]:
                raise Problem("wrong_project")
            if policy["runtime"] != gate.runtime_stamp():
                raise Problem("policy_changed")
            if explicit and (
                policy["tenant"] != args.tenant
                or args.mcp_client
                and str(args.mcp_client.resolve()) != policy["client"]
            ):
                raise Problem("workspace_mismatch")
            if args.action in ("handoff", "progress") and slot is None:
                raise Problem("no_session")
            return policy, slot
    tenant = args.tenant if explicit else tickets.settings(loc)["workspace"]
    return {
        "tenant": tenant,
        "project": args.key.partition("-")[0],
        **mcp.selected(args.mcp_client),
    }, None


def handoff(
    reader: Reader,
    loc: paths.HarnessPaths,
    policy: Document,
    slot: Path | None,
    key: str,
    version: int,
    request_id: str,
    body: Document,
) -> Document:
    """Only the currently assigned actor may submit. Never refresh an edit receipt."""
    saved = obj(files.read_state(slot)) if slot else {}
    if slot and not (
        saved.get("ready") is True
        and saved.get("origin") == gate.origin(policy)
        and saved.get("policy") == stamp(policy)
        and saved.get("key") == key
        and saved.get("version") == version
    ):
        raise Problem("refresh_required")
    actor, scope, offered, row, tag = gate.snapshot(reader, policy, key)
    if row is None or row["version"] != version:
        raise Problem("version_changed")
    # Unenrolled clients still have to match the verified project, person,
    # agent and a non-terminal category. Only an enrolled workspace has a
    # narrower list of named workflow states.
    gate.allowed(row, key, actor, policy, enrolled=slot is not None)
    if slot and (
        saved.get("scope") != scope
        or saved.get("projection") != stamp(row)
        or saved.get("etag") != tag
    ):
        raise Problem("refresh_required")
    progress = "items" in body
    need = {"issues.work", "issues.work.sync"} if progress else {"issues.context"}
    tool = "update_issue_work" if progress else "update_issue_context"
    if "artifacts" in body or "feedback" in body:
        need.add("issues.artifacts")
    if not need <= offered:
        raise Problem("feature_unavailable")
    identity = reader.who()
    workspace = obj(identity["workspace"])
    if obj(identity["person"])["id"] != actor or policy["tenant"] not in (
        workspace["id"],
        workspace.get("subdomain"),
    ):
        raise Problem("workspace_mismatch")
    if slot and files.read_state(slot) != saved:
        raise Problem("refresh_required")
    if progress:
        bind_steps(body, workspace["id"], key)
    if isinstance(reader, StdioReader):
        if tool not in identity.get("can_call", []):
            raise Problem("feature_unavailable")
        result = reader.call(
            tool,
            key=key,
            agent=tickets.agent_identity({}),
            expected_version=version,
            idempotency_key=request_id,
            **body,
        )
    elif isinstance(reader, HttpReader):
        if not {"if_match", "idempotency", "leak_check", "agent.identity"} <= offered:
            raise Problem("feature_unavailable")
        cfg = tickets.settings(loc)
        header = cfg["agent_header"]
        headers = {
            header: tickets.actor(cfg),
            header[:-6] + "-Workspace-Id": ticket_context.identifier(workspace["id"]),
            "If-Match": f'"v{version}"',
            "Idempotency-Key": request_id,
        }
        result = reader.service.send(
            "/issues/" + key + ("/work" if progress else "/context"),
            method="PATCH",
            body=body,
            headers=headers,
        )
    else:
        raise Problem("feature_unavailable")
    require(
        result["key"] == key
        and type(result["changed"]) is bool
        and type(result["issue_version"]) is int
        and result["issue_version"] == version + int(result["changed"])
    )
    if progress:
        require(result["ids"] == [step["id"] for step in body["items"]])
    return {
        **ticket_context.select(result, "key", "changed", "issue_version"),
        **({"ids": result["ids"]} if progress else {}),
        "request_id": request_id,
        "next": "Read the ticket again before acting. A handoff does not renew edit permission.",
    }


def targets(
    reader: Reader, policy: Document, args: argparse.Namespace, loc: paths.HarnessPaths
) -> Document:
    """Resolve on the service. This command never opens a source or changes its audience."""
    opts: Document = {"limit": args.page_size}
    for k in ("q", "site_id", "cursor"):
        value = getattr(args, k)
        if value is not None:
            if not value.strip():
                raise Usage
            opts[k] = value
    if args.site_id:
        try:
            ticket_context.identifier(args.site_id)
        except ValueError:
            raise Usage from None
    if args.link:
        if args.site_id or args.cursor or args.q or sys.stdin.isatty():
            raise Usage
        try:
            opts["url"] = ticket_context.link(sys.stdin.read().strip())
        except ValueError:
            raise Usage from None
    tickets.check_outgoing(
        loc,
        {} if policy["client"] else tickets.settings(loc),
        ticket_context.select(opts, "url", "q"),
        opts.get("cursor", ""),
    )
    who, _, offered = gate.identity(reader, policy)
    if "issues.artifacts" not in offered:
        raise Problem("feature_unavailable")
    if isinstance(reader, StdioReader) and "find_issue_artifacts" in who.get(
        "can_call", []
    ):
        response = reader.call("find_issue_artifacts", key=args.key, **opts)
    elif isinstance(reader, HttpReader):
        response = reader.service.send(
            "/issues/" + args.key + "/artifact-targets?" + urlencode(opts)
        )
    else:
        raise Problem("feature_unavailable")
    rows = response["targets"]
    cursor = response["next"]
    require(
        type(rows) is list
        and (cursor is None or type(cursor) is str and cursor and cursor != args.cursor)
    )
    result: list[Document] = []
    for raw in cast(list[Any], rows):
        item = obj(raw)
        for field in ("site_id", "version_id"):
            ticket_context.identifier(item[field])
        require(type(item["path"]) is str and item["path"])
        if args.site_id:
            require(item["site_id"] == args.site_id)
        result.append(
            ticket_context.select(
                item,
                "site_id",
                "version_id",
                "path",
                "name",
                "content_type",
                "visibility",
                "source_updated_at",
                "newer_version",
            )
        )
    return {"key": args.key, "targets": result, "next": cursor}


def deadlines(
    reader: Reader, policy: Document, args: argparse.Namespace, now: datetime
) -> None:
    """Keep the deadline cut fixed as the result crosses pages. No per-issue requests."""
    who, _, offered = gate.identity(reader, policy)
    if not {"issues", "tql"} <= offered or (
        "can_call" in who
        and isinstance(reader, StdioReader)
        and "search_issues" not in who["can_call"]
    ):
        raise Problem("feature_unavailable")
    try:
        zone = ZoneInfo(args.zone)
        until = now + timedelta(hours=args.within_hours)
    except ValueError, ZoneInfoNotFoundError, OverflowError:
        raise Usage from None
    boundary = until.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    selection = f'due <= "{boundary}"'
    if args.include_unscheduled:
        selection = f"({selection} OR due IS EMPTY)"
    query = f'project = "{args.key}" AND statusCategory != done AND {selection}'
    if args.mine:
        query += " AND assignee.person = currentUser()"
    query += " ORDER BY due ASC, key ASC"
    seen: set[str] = set()
    cursors: set[str] = set()
    cursor = None
    totals: Counter[str] = Counter()
    while True:
        page = reader.search(query, cursor)
        rows = page["issues"]
        require(type(rows) is list)
        for raw in cast(list[Any], rows):
            row = obj(raw)
            key = row["key"]
            gate.check_key(policy, key)
            require(
                row["project"] == args.key
                and key not in seen
                and row["status_category"] != "done"
            )
            seen.add(key)
            due = ticket_context.deadline(row, now.astimezone(zone))
            if "instant" in due:
                instant = datetime.fromisoformat(due["instant"])
                require(instant <= until)
            else:
                require(args.include_unscheduled)
            totals[due["state"]] += 1
            print(
                json.dumps(
                    {
                        **ticket_context.select(
                            row,
                            "key",
                            "version",
                            "summary",
                            "status",
                            "priority",
                            "due",
                            "due_at",
                        ),
                        "deadline": due,
                    },
                    allow_nan=False,
                )
            )
        cursor = page["next"]
        if cursor is None:
            break
        require(type(cursor) is str and cursor and cursor not in cursors and rows)
        cursors.add(cursor)
    print(
        json.dumps(
            {
                "project": args.key,
                "as_of": now.isoformat(),
                "through": boundary,
                "zone": args.zone,
                "mine": args.mine,
                "include_unscheduled": args.include_unscheduled,
                "total": len(seen),
                "counts": totals,
            }
        )
    )


def command(argv: Sequence[str]) -> int:
    action = argv[0]
    writing = action in ("handoff", "progress")
    cli = Parser(
        prog=f"harness tk {action}",
        allow_abbrev=False,
        description="Share selected context and pinned artifacts from JSON on stdin."
        if writing
        else "Read a ticket without selecting it or granting edit rights. Output is JSON lines.",
    )
    cli.set_defaults(action=action)
    if action == "progress":
        cli.description = "Sync one batch of explicitly selected to-dos from JSON on stdin. No ticket movement or sign-off."
    listing = action == "deadlines"
    inbox = action == "inbox"
    finding = action == "artifacts"
    coverage = action == "coverage"
    investigation = action == "investigation"
    if finding:
        cli.description = "Find an authorized site, exact file or existing link to attach. Does not publish or edit."
    if listing:
        cli.description = (
            "Show unfinished issues due within a time window, including overdue issues."
        )
    project_command = listing or inbox or coverage
    cli.add_argument("key", metavar="PROJECT" if project_command else "ISSUE")
    cli.add_argument(
        "--tenant", help="Exact workspace of an existing trusted connection"
    )
    cli.add_argument(
        "--mcp-client",
        type=Path,
        help="Existing signed-in CLI supporting mcp --workspace",
    )
    if coverage or investigation:
        ticket_coverage.options(cli, investigation)
    elif inbox:
        ticket_inbox.options(cli)
    elif finding:
        cli.add_argument(
            "--query", dest="q", help="Search accessible site or file names"
        )
        cli.add_argument(
            "--link",
            action="store_true",
            help="Resolve an approved permanent HTTPS link from stdin",
        )
        cli.add_argument("--site-id", help="Browse one site's exact file paths")
        cli.add_argument("--cursor", help="Continue a previous result")
        cli.add_argument(
            "--page-size", type=int, default=25, help="1 to 200 targets per page"
        )
    elif listing:
        cli.add_argument(
            "--within-hours",
            type=int,
            default=24,
            help="Hours ahead of now, default 24",
        )
        cli.add_argument(
            "--include-unscheduled",
            action="store_true",
            help="Include open tickets without a date",
        )
        cli.add_argument(
            "--mine",
            action="store_true",
            help="My work, including tickets assigned to my agents",
        )
        cli.add_argument(
            "--zone", default="UTC", help="IANA display time zone (default UTC)"
        )
    elif writing:
        cli.add_argument(
            "--version", required=True, type=int, help="Exact reviewed issue version"
        )
        cli.add_argument(
            "--request-id",
            type=uuid.UUID,
            help="Reuse the same UUID only for an unchanged retry",
        )
    else:
        cli.add_argument(
            "--zone",
            help="IANA display time zone, defaults to the reviewed profile or UTC",
        )
        cli.add_argument(
            "--history",
            action="store_true",
            help="Include prior handoffs separately from current instructions",
        )
        cli.add_argument(
            "--full",
            action="store_true",
            help="Read every work item, artifact, comment and decision",
        )
    prior = signal.signal(signal.SIGALRM, gate.abort)
    signal.alarm(gate.REFRESH_SECONDS)
    try:
        flags = [a.partition("=")[0] for a in argv if a.startswith("--")]
        args = cli.parse_args(argv[1:])
        if (
            len(set(flags)) != len(flags)
            or not re.fullmatch(PROJECT if project_command else ISSUE, args.key)
            or (coverage or investigation)
            and (
                not 1 <= args.page_size <= 200
                or args.cursor is not None
                and not args.cursor.strip()
            )
            or listing
            and args.within_hours < 0
            or finding
            and not 1 <= args.page_size <= 200
            or writing
            and args.version < 1
        ):
            raise Usage
        loc = paths.resolve()
        policy, slot = connection(args, loc)
        if action == "brief" and args.zone is not None:
            try:
                ZoneInfo(args.zone)
            except ValueError, ZoneInfoNotFoundError:
                raise Usage from None
            policy = {**policy, "warning_zone": args.zone}
        request_id = str(args.request_id or uuid.uuid4()) if writing else ""
        body = parse_body(request_id, progress=action == "progress") if writing else {}
        if writing:
            cfg = {} if policy["client"] else tickets.settings(loc)
            tickets.check_outgoing(
                loc, cfg, {"input": body, "agent": tickets.actor(cfg)}
            )
            print("Request ID", request_id, file=sys.stderr, flush=True)
        with connect(loc, policy, time.monotonic() + gate.REFRESH_SECONDS) as reader:
            if coverage:
                print(
                    json.dumps(
                        ticket_coverage.read(reader, policy, args, loc), allow_nan=False
                    )
                )
            elif investigation:
                print(
                    json.dumps(
                        ticket_coverage.investigation(reader, policy, args),
                        allow_nan=False,
                    )
                )
            elif inbox:
                print(
                    json.dumps(ticket_inbox.read(reader, policy, args), allow_nan=False)
                )
            elif finding:
                print(json.dumps(targets(reader, policy, args, loc), allow_nan=False))
            elif listing:
                deadlines(reader, policy, args, datetime.now(UTC))
            elif writing:
                result = handoff(
                    reader, loc, policy, slot, args.key, args.version, request_id, body
                )
                print(json.dumps(result, allow_nan=False))
            else:
                gate.read_issue(
                    reader,
                    policy,
                    args.key,
                    viewing=True,
                    full=args.full,
                    history=args.history,
                )
        return 0
    except Usage:
        print(
            "Invalid ticket arguments or handoff. Check the key, version and selected fields.",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        code = exc.code if isinstance(exc, Problem) else "unverified"
        hint = {
            "ineligible": gate.ELIGIBILITY,
            "refresh_required": "Refresh the assigned ticket in this session and review the current version.",
            "policy_changed": "Review the installed ticket policy and adapter.",
            "version_changed": "Read the new ticket and reconcile before sending a new update.",
            "changed_during_read": "Ticket changed during the read. Discard these results and read again.",
            "unconfigured": "Use an approved ticket profile or supply --tenant and --mcp-client.",
            "wrong_project": "Use an issue or project key in the selected workspace.",
        }.get(code, tickets.HINTS.get(code, "The ticket could not be verified."))
        if code == "feature_unavailable" and inbox:
            hint = "This account or service does not expose that inbox. Use harness tk deadlines PROJECT --include-unscheduled to check the live ticket dates."
        if code == "feature_unavailable" and finding:
            hint = "Search for attachments needs ticket and site access on a service with artifact support. Use harness tk brief ISSUE to inspect existing evidence."
        if code == "feature_unavailable" and investigation:
            hint = "This personal connection does not offer authorized investigation metadata. No enrollment or capture was attempted."
        if code == "team_unavailable":
            hint = (
                "Use an assigned Harness session in the local project or omit --team."
            )
        if writing:
            hint += " Check the remote outcome before retrying. Reuse the same request ID and unchanged input."
        print(json.dumps({"code": code, "hint": hint}), file=sys.stderr)
        return 3
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prior)
