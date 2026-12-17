"""Read a ticket without selecting it, or send an explicit, versioned handoff."""

import argparse
import json
import re
import signal
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote

from harness_core import files, paths
from harness_tickets.cli import ISSUE, Parser, Usage, unique
from harness_tickets.contract import Document, Problem, invalid_number

from . import mcp, ticket_context, tickets
from . import ticket_gate as gate
from .ticket_reader import HttpReader, Reader, StdioReader, connect, obj, require, stamp


def parse_body() -> Document:
    """Only the chosen description and exact pointers may leave the machine."""
    try:
        if sys.stdin.isatty():
            raise Usage
        body = obj(
            json.load(
                sys.stdin, object_pairs_hook=unique, parse_constant=invalid_number
            )
        )
        require(body and not body.keys() - {"context", "artifacts"})
        if "context" in body:
            card = obj(body["context"])
            require(card and not card.keys() - set(ticket_context.CONTEXT_FIELDS))
            for value in card.values():
                require(type(value) is str and value.strip())
            if card.get("next_owner", "me") != "me":
                ticket_context.identifier(card["next_owner"])
        if "artifacts" in body:
            entries = body["artifacts"]
            require(type(entries) is list and entries)
            seen: set[str] = set()
            for item in cast(list[Any], entries):
                ref = obj(item)
                identifier = ticket_context.identifier(ref["id"])
                require(identifier not in seen)
                seen.add(identifier)
                if ref.get("remove") is True:
                    require(set(ref) == {"id", "remove"})
                    continue
                require(
                    not ref.keys()
                    - {"id", "site_id", "version_id", "path", "purpose", "work_id"}
                )
                for k in ("site_id", "version_id"):
                    ticket_context.identifier(ref[k])
                if "work_id" in ref:
                    ticket_context.identifier(ref["work_id"])
                path = ref["path"]
                require(
                    type(path) is str
                    and unquote(path) == path
                    and path.isprintable()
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
    if not explicit or args.action == "handoff":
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
            gate.check_key(policy, args.key)
            if policy["runtime"] != gate.runtime_stamp():
                raise Problem("policy_changed")
            if explicit and (
                policy["tenant"] != args.tenant
                or args.mcp_client
                and str(args.mcp_client.resolve()) != policy["client"]
            ):
                raise Problem("workspace_mismatch")
            if args.action == "handoff" and slot is None:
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
    gate.allowed(row, key, actor, policy if slot else {"statuses": [row["status"]]})
    if slot and (
        saved.get("scope") != scope
        or saved.get("projection") != stamp(row)
        or saved.get("etag") != tag
    ):
        raise Problem("refresh_required")
    need = {"issues.context"}
    if "artifacts" in body:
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
    if isinstance(reader, StdioReader):
        if "update_issue_context" not in identity.get("can_call", []):
            raise Problem("feature_unavailable")
        result = reader.call(
            "update_issue_context",
            key=key,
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
            "/issues/" + key + "/context", method="PATCH", body=body, headers=headers
        )
    else:
        raise Problem("feature_unavailable")
    require(
        result["key"] == key
        and type(result["changed"]) is bool
        and type(result["issue_version"]) is int
        and result["issue_version"] == version + int(result["changed"])
    )
    return {
        **ticket_context.select(result, "key", "changed", "issue_version"),
        "request_id": request_id,
        "next": "Read the ticket again before acting. A handoff does not renew edit permission.",
    }


def command(argv: Sequence[str]) -> int:
    action = argv[0]
    writing = action == "handoff"
    cli = Parser(
        prog=f"harness tk {action}",
        allow_abbrev=False,
        description="Share selected context and pinned artifacts from JSON on stdin."
        if writing
        else "Read a ticket without selecting it or granting edit rights. Output is JSON lines.",
    )
    cli.set_defaults(action=action)
    cli.add_argument("key", metavar="ISSUE")
    cli.add_argument(
        "--tenant", help="Exact workspace of an existing trusted connection"
    )
    cli.add_argument(
        "--mcp-client",
        type=Path,
        help="Existing signed-in CLI supporting mcp --workspace",
    )
    if writing:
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
            or not re.fullmatch(ISSUE, args.key)
            or writing
            and args.version < 1
        ):
            raise Usage
        loc = paths.resolve()
        policy, slot = connection(args, loc)
        body = parse_body() if writing else {}
        request_id = str(args.request_id or uuid.uuid4()) if writing else ""
        if writing:
            cfg = {} if policy["client"] else tickets.settings(loc)
            tickets.check_outgoing(
                loc, cfg, {"input": body, "agent": tickets.actor(cfg)}
            )
            print("Request ID", request_id, file=sys.stderr, flush=True)
        with connect(loc, policy, time.monotonic() + gate.REFRESH_SECONDS) as reader:
            if writing:
                result = handoff(
                    reader, loc, policy, slot, args.key, args.version, request_id, body
                )
                print(json.dumps(result, allow_nan=False))
            else:
                gate.read_issue(reader, policy, args.key, viewing=True, full=args.full)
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
        }.get(code, tickets.HINTS.get(code, "The ticket could not be verified."))
        if writing:
            hint += " Check the remote outcome before retrying. Reuse the same request ID and unchanged input."
        print(json.dumps({"code": code, "hint": hint}), file=sys.stderr)
        return 3
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prior)
