"""Portable private work summaries, selected evidence and versioned media references."""

import argparse
import hashlib
import json
import os
import re
import signal
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from harness_core import files, paths
from harness_guardd import mcp, ticket_gate
from harness_guardd.records import (
    SLUG,
    Account,
    check,
    checksum,
    decode,
    file_bytes,
    live_receipt,
    prepare,
    publish,
    resume,
)
from harness_tickets.contract import Document, Problem

HINTS = {
    "retry_confirmation": "The earlier operation has no visible destination. Confirm the attempt ended, then retry with the same approval and --retry-absent.",
    "expired": "The private site has expired. Check its current access with the owner.",
    "history_not_selected": "Review the selected history sources and destination, then explicitly include history.",
    "private_data": "Remove sensitive values and review the sources again.",
    "approval_changed": "The reviewed source, content, audience or destination changed. Preview again.",
    "unsafe_source": "Choose a regular UTF-8 file under the specification directory without linked paths.",
    "private_required": "Only private records and live private assets can be used here.",
    "asset_unavailable": "The selected file is missing, inactive or unavailable to this account.",
    "digest_missing": "An external object has no verified SHA-256. Keep it outside the record until verified.",
    "no_ticket_policy": "Provide both --tenant and --mcp-client or use a previously approved workspace profile.",
    "no_session": "Use --tenant and --mcp-client outside an agent session.",
    "feature_unavailable": "This workspace or client has not enabled the required operation.",
    "request_too_large": "The encoded request exceeds the 10 MiB transport. Use an approved storage reference for large files.",
    "workspace_mismatch": "Check the current account and workspace. No automatic switching is performed.",
    "not_live": "Publication is pending, held or needs review. Reconcile the original request before retrying.",
    "digest_mismatch": "The retrieved contents differ from the approved version.",
    "asset_changed": "The asset version, size, access or digest changed. Check the original reference.",
    "version_mismatch": "The pinned site version was unavailable or changed.",
}


def dispatch(
    args: argparse.Namespace, config: paths.HarnessPaths, account: Account
) -> Document:
    if args.action == "status":
        return {
            "workspace_id": account.tenant_id,
            "private_records": account.tools.issuperset(
                {"get_site", "read_site", "list_site_files", "publish"}
            ),
            "storage_files": "storage.files" in account.storage
            and account.tools.issuperset({"get_storage_file", "list_storage_files"}),
            "batch_lookup": "storage.lookup" in account.storage
            and "list_storage_files" in account.tools,
            "storage_ranges_advertised": "storage.ranges" in account.storage,
        }
    if args.action == "files":
        return account.storage_page(args.cursor)
    if args.action == "asset":
        row = account.get(args.id, args.version_id)
        verified = "metadata_only"
        check(not args.source_sha256 or args.compare, "unsafe_source")
        if args.compare:
            expected = checksum(row, args.source_sha256)
            p = args.compare.absolute()
            check(p.resolve() == p and stat.S_ISREG(p.lstat().st_mode), "unsafe_source")
            with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                before = os.fstat(f.fileno())
                check(
                    before.st_size == row["size"]
                    and hashlib.file_digest(f, "sha256").hexdigest() == expected,
                    "digest_mismatch",
                )
                check(
                    os.fstat(f.fileno()).st_mtime_ns == before.st_mtime_ns,
                    "digest_mismatch",
                )
            verified = (
                "local_bytes_match_metadata"
                if row["sha256"]
                else "local_bytes_match_source_only"
            )
        return {"file": row, "verification": verified}
    if args.action == "list":
        account.need("list_sites")
        page = account.rpc.call(
            "list_sites", limit=200, **({"cursor": args.cursor} if args.cursor else {})
        )
        return {
            "records": [
                {"slug": s["slug"], "name": s["name"], "updated_at": s["updated_at"]}
                for s in page["sites"]
                if s.get("live") is True
                and s["visibility"] == "private"
                and re.fullmatch(SLUG, s["slug"])
            ],
            "next": page["next_cursor"],
        }
    if args.action == "resume":
        if args.live_slug:
            selected = live_receipt(account, args.live_slug)
        else:
            doc = decode(file_bytes(args.receipt))
            selected = doc.get("receipt", doc)
        return {"receipt": selected, **resume(account, selected, args.part)}
    bundle = prepare(
        account, args.spec, include_history=args.include_history, config=config
    )
    if args.apply_sha256 is None:
        return {
            "preview": True,
            "workspace_id": account.tenant_id,
            "project": bundle.record["project"],
            "revision": bundle.record["revision"],
            "visibility": "private",
            "parts": list(bundle.record["parts"]),
            "assets": len(bundle.record["assets"]),
            "bytes": len(bundle.payload),
            "approval_sha256": bundle.approval,
        }
    return {
        "receipt": publish(
            account, config, bundle, args.apply_sha256, retry_absent=args.retry_absent
        ),
        "verified": "private_manifest_and_text",
    }


def abort(*args: object) -> None:
    raise TimeoutError


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness records", description=__doc__, allow_abbrev=False
    )
    actions = cli.add_subparsers(dest="action", required=True)
    for name, description in (
        ("status", "Check authenticated workspace and available capabilities."),
        ("list", "List one page of private records."),
        ("files", "List one page of connected files without URLs."),
        ("asset", "Check a live object version, optionally against a local file."),
        ("save", "Preview a private record or publish an approved snapshot."),
        (
            "resume",
            "Read the verified summary or one requested part from a saved receipt.",
        ),
    ):
        sub = actions.add_parser(name, help=description, allow_abbrev=False)
        sub.add_argument(
            "--tenant",
            help="Exact workspace subdomain. Defaults to the approved ticket workspace.",
        )
        sub.add_argument(
            "--mcp-client",
            type=Path,
            help="Existing trusted CLI executable supporting mcp --workspace",
        )
        if name in ("list", "files"):
            sub.add_argument("--cursor")
        if name == "asset":
            sub.add_argument("--id", required=True)
            sub.add_argument("--version-id", required=True)
            sub.add_argument("--compare", type=Path)
            sub.add_argument(
                "--source-sha256",
                help="Independent source SHA-256 for a linked object with no service digest",
            )
        if name == "save":
            sub.add_argument("--spec", type=Path, required=True)
            sub.add_argument("--include-history", action="store_true")
            sub.add_argument("--apply-sha256")
            sub.add_argument(
                "--retry-absent",
                action="store_true",
                help="Retry an ended submission only after confirmed non-creation",
            )
        if name == "resume":
            source = sub.add_mutually_exclusive_group(required=True)
            source.add_argument("--receipt", type=Path)
            source.add_argument(
                "--live-slug",
                help="Explicitly discover and pin the current private version",
            )
            sub.add_argument("--part", default="summary")
    args = cli.parse_args(argv)
    config = paths.resolve()
    previous = signal.signal(signal.SIGALRM, abort)
    # Bound one interactive operation, including pipe backpressure. A server
    # failure during publication leaves the local reservation for recovery.
    signal.alarm(120)
    try:
        policy: Document
        if args.tenant is None and args.mcp_client is None:
            current = mcp.obj(files.read_state(ticket_gate.session(config)))
            policy = ticket_gate.bound(config, current, None)
            check(
                policy["client"] and policy["runtime"] == ticket_gate.runtime_stamp(),
                "feature_unavailable",
            )
        else:
            check(
                args.tenant
                and args.mcp_client
                and re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.tenant),
                "workspace_mismatch",
            )
            policy = {"tenant": args.tenant, **mcp.selected(args.mcp_client)}
        with mcp.process(config, policy) as child:
            rpc = mcp.Client(child, time.monotonic() + 115)
            result = dispatch(args, config, Account.resolve(rpc, policy["tenant"]))
        print(json.dumps(result, allow_nan=False))
        return 0
    except Exception as error:
        code = error.code if isinstance(error, Problem) else "unverified"
        print(
            json.dumps(
                {
                    "code": code,
                    "hint": HINTS.get(
                        code,
                        "Check the source, connection and permissions. If a submission was interrupted, use the same approval for recovery.",
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 3
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
