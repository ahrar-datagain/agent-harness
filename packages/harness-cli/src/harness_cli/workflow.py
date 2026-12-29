"""The commands `work`, `lock`, `migration`, `consult` and `ui`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, cast

from harness_core import (
    colophon_tickets,
    consult,
    context_pack,
    desk,
    leak,
    locks,
    migration_giver,
    migration_map,
    migration_view,
    needs,
    parity,
    paths,
    radar,
    receipts,
    screen,
    ui_proof,
    walks,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.stopping import listening

from . import pieces as pieces_cli
from . import place as place_cli
from . import private_list
from . import radar as radar_cli


def _resolve_ws(explicit: Path | None, config: paths.HarnessPaths) -> Path:
    if explicit is not None:
        return explicit.resolve()
    return radar.resolve_workspace()


def _split_csv(values: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or ():
        for part in raw.split(","):
            item = part.strip()
            if item:
                out.append(item)
    return out


def run_lock(argv: Sequence[str]) -> int:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace", dest="sub_workspace", type=Path, default=None
    )
    sub_common.add_argument(
        "--json", dest="sub_json", action="store_true", default=False
    )

    cli = argparse.ArgumentParser(
        prog="harness lock",
        description="Atomic cross-worktree singleton resource locks (e.g. qa-deploy, schema-gen).",
    )
    cli.add_argument("--workspace", type=Path, default=None)
    cli.add_argument("--json", action="store_true", default=False)
    sub = cli.add_subparsers(dest="action")

    sub.add_parser(
        "status",
        aliases=("list",),
        parents=[sub_common],
        help="List active resource locks.",
    )

    acq = sub.add_parser(
        "acquire", parents=[sub_common], help="Atomically acquire or renew a lock."
    )
    acq.add_argument("name", help="Lock name (e.g. qa-deploy).")
    acq.add_argument(
        "--ttl", default="20m", help="Lease duration (e.g. 20m, 1h, 300s)."
    )
    acq.add_argument("--note", default="", help="Optional short reason.")

    rel = sub.add_parser("release", parents=[sub_common], help="Release a held lock.")
    rel.add_argument("name", help="Lock name.")
    rel.add_argument(
        "--force",
        action="store_true",
        help="Force-release a peer's lock (lead override).",
    )

    sub.add_parser("prune", parents=[sub_common], help="Prune expired locks.")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    named = getattr(opts, "sub_workspace", None) or opts.workspace
    ws = _resolve_ws(named, config)
    before = None if named else radar.workspace_before()
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "acquire":
        ttl_s = locks.parse_ttl_seconds(opts.ttl)
        res = locks.acquire_lock(
            config,
            ws,
            actor,
            opts.name,
            ttl_seconds=ttl_s,
            note=opts.note,
            before=before,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            lk = res["lock"]
            verb = "Renewed" if res["renewed"] else "Acquired"
            print(
                f"{verb} lock '{lk['name']}' for {lk['owner_thread']} ({lk['remaining_s'] // 60}m TTL)."
            )
        else:
            h = res["holder"]
            print(
                f"LOCK BUSY: '{opts.name}' held by {h['owner_thread']} ({h['provider']}, "
                f"{res['remaining_s'] // 60}m left) — steer owner before proceeding."
            )
        return 0 if res["ok"] else 3

    if action == "release":
        res = locks.release_lock(
            config, ws, actor, opts.name, force=opts.force, before=before
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            msg = (
                f"Released lock '{opts.name}'."
                if res["released"]
                else f"Lock '{opts.name}' was not held."
            )
            print(msg)
        else:
            h = res["holder"]
            print(
                f"Refused: lock '{opts.name}' is held by {h['owner_thread']} (use --force as lead)."
            )
        return 0 if res["ok"] else 3

    if action == "prune":
        removed = locks.prune_expired_locks(config, ws)
        if as_json:
            print(json.dumps({"workspace": str(ws), "pruned": removed}))
        else:
            print(f"Pruned {removed} expired lock(s).")
        return 0

    radar.require_around(config, ws)
    active = locks.list_locks(config, ws, strict=True, before=before)
    if as_json:
        print(json.dumps({"workspace": str(ws), "locks": active}, indent=2))
    elif not active:
        print(f"locks ({ws.name}): none active")
    else:
        print(f"locks ({ws.name}): {len(active)} active")
        for lk in active:
            note = f" — {lk['note']}" if lk["note"] else ""
            print(
                f"  * {lk['name']}: {lk['owner_thread']} ({lk['provider']}, {lk['remaining_s'] // 60}m left){note}"
            )
    return 0


def run_migration(argv: Sequence[str]) -> int:
    """If one repository can't be read, that is a failure only for whoever has asked for that one alone."""
    if [*argv] == ["answer"]:
        return migration_giver.serve()
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace", dest="sub_workspace", type=Path, default=None
    )
    sub_common.add_argument(
        "--json", dest="sub_json", action="store_true", default=False
    )
    sub_common.add_argument(
        "--repo", dest="sub_repo", default="", help="Sub-repository name or path."
    )

    cli = argparse.ArgumentParser(
        prog="harness migration",
        description="Atomic cross-worktree Alembic migration revision allocator and slot ledger.",
    )
    cli.add_argument("--workspace", type=Path, default=None)
    cli.add_argument("--json", action="store_true", default=False)
    cli.add_argument("--repo", default="", help="Sub-repository name or path.")
    sub = cli.add_subparsers(dest="action")

    status = sub.add_parser(
        "status",
        aliases=("list",),
        parents=[sub_common],
        help="Show before yours, yours, after yours, the next free number and what does not fit.",
    )
    status.add_argument(
        "--all",
        action="store_true",
        help="Show every migration of every branch and worktree, not only what concerns you.",
    )
    nxt = sub.add_parser(
        "next",
        parents=[sub_common],
        help="Atomically allocate the next monotonic revision.",
    )
    nxt.add_argument(
        "--base",
        dest="base_ref",
        default="",
        help="Base ref (defaults to your own last migration, then the line furthest ahead).",
    )
    nxt.add_argument(
        "--slug", default="", help="Short descriptive slug for filename hint."
    )
    nxt.add_argument(
        "--chain-reserved",
        action="store_true",
        help="Chain onto the latest active reservation instead of base head.",
    )

    what = (
        "Write down what a person has given out. A list: `1242 = WHOM` lines on stdin."
    )
    give = sub.add_parser("give", parents=[sub_common], help=what, description=what)
    give.add_argument("numbers", nargs="*", help="Like 1242 or 1234-1240.")
    give.add_argument("--for", dest="whom", default="", help="Thread, ticket or words.")
    give.add_argument("--by", default="", help="Who gave them, if not this thread.")
    give.add_argument("--rest", action="store_true", help="Leave out what others have.")
    for one in (nxt, give):
        one.add_argument("--dir", dest="versions_dir", default="alembic/versions")
    for name, what in (
        ("release", "Give a number back that is reserved or given out."),
        ("mark-landed", "Mark a reserved number as landed."),
    ):
        one = sub.add_parser(name, parents=[sub_common], help=what)
        one.add_argument("revision", help="Its number.")
        one.add_argument("--force", action="store_true", help="Lead override.")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    named = getattr(opts, "sub_workspace", None) or opts.workspace
    ws = _resolve_ws(named, config)
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    repo_rel = getattr(opts, "sub_repo", "") or opts.repo
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "next":
        res = locks.allocate_migration(
            config,
            ws,
            actor,
            repo_rel=repo_rel,
            versions_dir=opts.versions_dir,
            base_ref=opts.base_ref,
            slug=opts.slug,
            chain_reserved=opts.chain_reserved,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif not res["ok"]:
            print(f"Nothing reserved in {res['repo']}: {res['next']}.")
        else:
            print(
                f"Allocated migration {res['revision']} (down_revision={res['down_revision'] or 'None'}, "
                f"base={res['base_ref']}) -> {res['repo']}/{res['versions_dir']}/{res['filename']}"
            )
            others = cast(list[dict[str, Any]], res["other_active_reservations"])
            if others:
                print(
                    f"Note: {len(others)} other active reservation(s) exist; "
                    "the lead brings them into one line when they land."
                )
        return 0 if res["ok"] else 3

    if action == "give":
        if bool(opts.numbers) != bool(opts.whom.strip()):
            give.error("name numbers and --for, or give a list on standard input")
        page = [f"{number} = {opts.whom}" for number in opts.numbers] or sys.stdin
        res = locks.give_migrations(
            config,
            ws,
            actor,
            page,
            by=opts.by,
            rest=opts.rest,
            repo_rel=repo_rel,
            versions_dir=opts.versions_dir,
        )
        end = f"next free {res['next']}" if res["ok"] else res["why"]
        said = [f"{len(res['given'])} numbers given out in {res['repo']}: {end}."]
        for what, key in ("On a branch or line, so done", "done"), ("Left out", "left"):
            texts = [f"  {text}" for text in res[key].values()]
            said += [f"{what} ({len(texts)}):", *texts] if texts else []
        print(json.dumps(res, indent=2) if as_json else "\n".join(said))
        return 0 if res["ok"] else 3

    if action in ("release", "mark-landed"):
        target_status = "landed" if action == "mark-landed" else "released"
        res = locks.close_migration_slot(
            config,
            ws,
            actor,
            opts.revision,
            repo_rel=repo_rel,
            status=target_status,
            force=opts.force,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            print(
                f"Migration slot {opts.revision}: {target_status} ({res['updated']} updated)."
            )
        elif "why" in res:
            print(f"Nothing changed: {res['why']}.")
        else:
            print(
                f"Refused: slot {opts.revision} is owned by {res['owner_thread']} (use --force as lead)."
            )
        return 0 if res["ok"] else 3

    why = ""
    if migration_giver.giver(config):
        repos = migration_giver.mains(config, ws, repo_rel, shown=True)
        why = migration_giver.refresh(config, repos)
    items = locks.list_migrations(config, ws, repo_rel=repo_rel)
    maps, broken = migration_map.each(config, ws, only=repo_rel)
    unread = [
        {"repo": repo.name, "why": parity.said_of(repo, exc)}
        for repo, exc in broken.items()
    ]
    code = 1 if unread and repo_rel else 0
    if as_json:
        said = {"workspace": str(ws), "migrations": items, "maps": maps}
        print(json.dumps({**said, "unread": unread}, indent=2))
        return code
    here = Path(named or Path.cwd())
    if why:
        print(f"{why}.")
    for m in maps:
        place = migration_view.place_of(m, str(here.resolve()))
        whole = getattr(opts, "all", False)
        print(migration_view.render(m, place, radar.actor_ids(actor), whole))
    for one in unread:
        print(f"NOT READ: {one['repo']}, {one['why']}.")
    if not maps and not code:
        print(f"migrations ({ws.name}): {needs.lacks('harness migration', ws)}")
    return code


def _ticket_answer(
    exc: colophon_tickets.TicketCallError, ruleset: leak.Ruleset | None
) -> str:
    """Colophon's own reason for a refused call, screened with the workspace's rules. Empty when it gave none."""
    if not exc.uncut:
        return ""
    if ruleset is None:
        return colophon_tickets.WITHHELD
    return colophon_tickets.ticket_reason(exc.uncut, ruleset)


def _ticket_call[T](
    action: str, as_json: bool, ruleset: leak.Ruleset | None, call: Callable[[], T]
) -> T:
    """Run a work action; when Colophon refuses a call in it, print Colophon's reason before the error leaves.

    The reason is screened here with the workspace's rules, all of the answer and before its cut: the call
    that failed may have held no rules. ``ruleset`` has no default, so every use says what it holds. An
    action that loaded none gets the reason withheld; it is never shown under weaker rules.
    The error still propagates, so the value-free line on stderr and the exit status stay as they were.
    """
    try:
        return call()
    except colophon_tickets.TicketCallError as exc:
        reason = _ticket_answer(exc, ruleset)
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "action": action,
                        "code": exc.code,
                        "reason": reason,
                        "hints": list(exc.hints),
                    },
                    indent=2,
                )
            )
        else:
            print(f"work {action}: FAILED ({exc.code})")
            print(f"  reason: {reason or '(Colophon gave none)'}")
            for hint in exc.hints:
                print(f"    {hint}")
        raise


def _print_ticket_warnings(res: dict[str, Any]) -> None:
    """One line per ticket read that failed without stopping the command, with Colophon's reason."""
    for warn in cast(list[dict[str, str]], res.get("ticket_warnings") or []):
        scope = " ".join(
            f"{name}={value}"
            for name, value in warn.items()
            if name not in ("call", "code", "reason")
        )
        print(
            f"  ~ {warn['call']}{' ' + scope if scope else ''}: {warn['code']}"
            f" — {warn['reason'] or '(Colophon gave no reason)'}"
        )


def _refusal_object(code: str, hint: str) -> str:
    return json.dumps({"ok": False, "code": code, "hint": hint}, indent=2)


@private_list.with_report
def run_work(scan: private_list.WorkspaceScan, argv: Sequence[str]) -> int:
    parsed: dict[str, Any] = {}
    try:
        return _run_work(scan, argv, parsed)
    except HarnessError as exc:
        told = exc.code == "work_item_not_found" and _kept_around(parsed.get("workspace"))  # fmt: skip
        if told:
            print(_refusal_object(exc.code, told) if parsed.get("json") else told)
        raise


def _kept_around(ws: Path | None) -> str:
    """That open items about this workspace are kept for the folder around it, and how to see them."""
    config = paths.resolve()
    folder, items = work.items_around(config, ws) if ws else (ws, [])
    if not folder or not items:
        return ""
    names = ", ".join(row["id"] for row in items[:5])
    more = f" and {len(items) - 5} more" if len(items) > 5 else ""
    run = radar_cli.typed_here("harness work status", folder, config)
    return f"Kept for {folder}: {names}{more}. `{run}` shows them."


def _ticket_to_show(
    config: paths.HarnessPaths, ws: Path, actor: radar.Actor, opts: argparse.Namespace
) -> str:
    """The number of the ticket that `work show` or a `work context` with nothing but its number asks for."""
    key = colophon_tickets.ISSUE_KEY_RE
    if opts.action == "context":
        alone = cast(list[str], opts.targets)
        asks_more = opts.route or opts.work_id or opts.remote_specs or opts.full
        if len(alone) != 1 or asks_more or (ws / alone[0]).exists():
            return ""
        return alone[0].upper() if key.fullmatch(alone[0].upper()) else ""
    if opts.action != "show":
        return ""
    if key.fullmatch(opts.target.strip().upper()):
        return opts.target.strip().upper()
    item = work.read_item(config, ws, actor, opts.target.strip())
    if not item["colophon_key"]:
        raise HarnessError("work_item_has_no_ticket", detail={"work_id": item["id"]})
    return str(item["colophon_key"])


def _run_work(
    scan: private_list.WorkspaceScan, argv: Sequence[str], parsed: dict[str, Any]
) -> int:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace", dest="sub_workspace", type=Path, default=None
    )
    sub_common.add_argument(
        "--json", dest="sub_json", action="store_true", default=False
    )
    sub_common.add_argument("--project", dest="sub_project", default="")

    cli = argparse.ArgumentParser(
        prog="harness work",
        usage="""harness work show ABC-12                      a ticket, or what any other number is that you have in hand
       harness work place "WHAT IT IS" --files PATH ...    before a thread is opened: who has it already, and which machine has room
       harness work add FILE                         put what was found into the ticket where it belongs
       harness work [-h] [--workspace WORKSPACE] [--project PROJECT] [--json] COMMAND ...""",
        description="Tickets in Colophon: look, find, add what was found, and see who already holds something.",
    )
    cli.add_argument("--workspace", type=Path, default=None)
    cli.add_argument("--json", action="store_true", default=False)
    cli.add_argument("--project", default="")
    sub = cli.add_subparsers(dest="action")

    place_cli.arguments(
        sub.add_parser(
            "place",
            parents=[sub_common],
            help="Before a thread is opened: who already holds it, and which machine has room.",
            description=place_cli.ABOUT,
        )
    )
    pieces_cli.arguments(sub, sub_common)
    st_p = sub.add_parser(
        "status",
        aliases=("list",),
        parents=[sub_common],
        help="Whether Colophon answers, and the open tickets of the project.",
    )
    st_p.add_argument(
        "--local-only",
        action="store_true",
        help="Skip fetching remote Colophon issues.",
    )
    st_p.add_argument("--limit", type=int, default=25)

    show_p = sub.add_parser(
        "show",
        parents=[sub_common],
        help="Print a ticket as `colophon issue view` does.",
    )
    show_p.add_argument(
        "target",
        metavar="TICKET",
        help="Its number, such as EX-12, or that of an old work item.",
    )

    ctx_p = sub.add_parser(
        "context",
        parents=[sub_common],
        help="What belongs to a change: its routes, schemas, callers, tests and what is not proven yet. With only a ticket number: that ticket.",
    )
    ctx_p.add_argument(
        "targets", nargs="*", help="Files of the change, or a ticket number alone."
    )
    ctx_p.add_argument(
        "--route", default="", help="Filter routes/schemas by substring."
    )
    ctx_p.add_argument("--work", dest="work_id", default="", help="Explicit work ID.")
    ctx_p.add_argument(
        "--remote-specs",
        action="store_true",
        help="Also query remote Colophon specs (disabled by default for speed/offline safety).",
    )
    ctx_p.add_argument(
        "--full",
        action="store_true",
        help="Emit extended text budget instead of compact ~2k-token summary.",
    )

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    named = getattr(opts, "sub_workspace", None) or opts.workspace
    ws = _resolve_ws(named, config)
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    if opts.action == "place":
        return place_cli.run(opts, ws, as_json, named)
    project_key = str(getattr(opts, "sub_project", "") or opts.project or "")
    if opts.action == "add":
        return pieces_cli.run(opts, ws, project_key, scan.ruleset(ws), as_json)
    actor = radar.current_actor()
    action = opts.action or "status"
    parsed.update(action=action, json=as_json, workspace=ws)
    try:
        ticket = _ticket_to_show(config, ws, actor, opts)
    except HarnessError as exc:
        name = str(getattr(opts, "target", "") or "")
        if exc.code != "work_item_not_found" or action != "show" or not name.strip():
            raise
        from harness_core import in_hand

        found, rows = in_hand.instead(config.state, [name], Path.cwd(), time.time())
        if not found and _kept_around(ws):
            raise
        if as_json:
            its = {"ok": True, "is": rows}
            print(json.dumps(its) if found else _refusal_object(exc.code, "\n".join(rows)))  # fmt: skip
        else:
            print("\n".join(rows))
        return 0 if found else 2
    if ticket:
        text = _ticket_call(
            action,
            as_json,
            scan.ruleset(ws),
            partial(colophon_tickets.issue_text, ticket, as_json=as_json),
        )
        print(text.rstrip("\n"))
        return 0
    ruleset = None if action == "context" else scan.ruleset(ws)

    if action == "context":
        ctx = context_pack.build_work_context(
            config,
            ws,
            actor,
            raw_targets=opts.targets,
            route_filter=opts.route,
            work_id=opts.work_id,
            include_remote_specs=opts.remote_specs,
            full=opts.full,
        )
        ctx = radar_cli.typed_here(ctx, ws, config)
        if as_json:
            print(json.dumps(ctx, indent=2))
        else:
            print(
                context_pack.format_work_context_text(
                    ctx, max_chars=24_000 if opts.full else 9000
                )
            )
        return 0

    with workspace_policy.only_shows():
        res = work.status_work(
            config,
            ws,
            actor,
            project_key=project_key,
            include_remote=not getattr(opts, "local_only", False),
            limit=getattr(opts, "limit", 25),
            ruleset=ruleset,
        )
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        col = res["colophon"]
        conn_s = (
            f"connected ({col['workspace_subdomain'] or 'signed-in'})"
            if col["authenticated"] and col["tickets_enabled"]
            else f"offline ({col['reason'] or 'not signed in'})"
        )
        proj_s = (
            f"{res['project_key']} ({res['project_source']})"
            if res["project_key"]
            else "unconfigured"
        )
        print(f"Work ({ws.name}): Colophon {conn_s} | project={proj_s}")
        local_items = cast(list[dict[str, Any]], res["local_items"])
        if local_items:
            print(f"  Old work items, never closed ({len(local_items)}):")
            for it in local_items[:10]:
                sync_s = "" if it["synced"] else " [its ticket was never told]"
                rcpt_s = (
                    f" rcpt={it['last_receipt_id']}" if it["last_receipt_id"] else ""
                )
                print(
                    f"    * {it['id']} [{it['status']}]{sync_s}{rcpt_s} ({it['branch'] or it['checkout']}) — {it['title']}"
                )
            if any("kept_for" in it for it in local_items):
                print(f"  {_kept_around(ws)}")
        for closed in res["closed_unverified"]:
            print(
                f"  {closed['id']} [closed_unverified] {closed['updated_at']} — {closed['reason']}"
            )
        remote = cast(list[dict[str, Any]], res["remote_open_issues"])
        if remote:
            print(f"  Colophon open issues ({len(remote)}):")
            for iss in remote[:10]:
                prio = f" [{iss['priority']}]" if iss["priority"] else ""
                print(f"    - {iss['key']} [{iss['status']}]{prio} — {iss['summary']}")
        elif any(
            warn["call"] == "issue_list"
            for warn in cast(list[dict[str, str]], res.get("ticket_warnings") or [])
        ):
            print("  Colophon open issues: not read")
        elif res["project_key"] and col["authenticated"]:
            print("  Colophon open issues: none")
        _print_ticket_warnings(res)
    return 0


@private_list.with_report
def run_consult(scan: private_list.WorkspaceScan, argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness consult",
        description="Pick an opposite-provider reviewer target (`delegate_task` JSON) and emit an architecture-grounded, context-rich review or second-opinion brief.",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Optional target paths (default: this thread's active Radar claims).",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument(
        "--from",
        dest="since",
        default="",
        metavar="COMMIT",
        help="Show everything that was changed after this commit (default: since the branch began, and on main only what is not committed).",
    )
    cli.add_argument(
        "--mode",
        choices=("review", "second-opinion"),
        default="review",
        help="Consult mode (default: review).",
    )
    cli.add_argument(
        "--topic", default="", help="Short focus question or stuck symptom."
    )
    cli.add_argument(
        "--context",
        default="",
        help="Additional goal, ticket, or architectural context to include in the reviewer brief.",
    )
    cli.add_argument(
        "--context-file",
        type=Path,
        default=None,
        help="Optional markdown/text file with goal/spec/architecture context to include.",
    )
    cli.add_argument(
        "--author-provider",
        default="",
        help="Override detected author provider (antigravity, codex, claudeAgent).",
    )
    cli.add_argument(
        "--author-model",
        default="",
        help="Optional author model ID (used for family provenance checks on multi-model hosts).",
    )
    cli.add_argument(
        "--prefer-provider",
        default="",
        help="Prefer a specific opposite provider when allowed by workspace policy.",
    )
    cli.add_argument(
        "--visual",
        action="store_true",
        help="Force-attach the latest Visual Proof Receipt screenshots for multimodal visual design review.",
    )
    cli.add_argument(
        "--visual-receipt",
        default="",
        help="Specific Visual Proof Receipt ID (vis-...) to attach to the multimodal review brief.",
    )
    cli.add_argument(
        "--screenshots",
        action="append",
        help="Additional PNG screenshot path(s) to include in the multimodal review brief (repeatable or comma-separated).",
    )
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    names = radar_cli.names_typed(ws, opts.paths, opts.workspace)
    actor = radar.current_actor()

    workspace_policy.validate(ws)
    workspace_policy.settled(ws)
    extra_context_parts: list[str] = []
    if opts.context.strip():
        extra_context_parts.append(opts.context.strip())
    if opts.context_file is not None:
        if not opts.context_file.is_file():
            print(f"Context file not found: {opts.context_file}")
            return 2
        extra_context_parts.append(
            opts.context_file.read_text(encoding="utf-8", errors="replace").strip()
        )
    extra_context = "\n\n".join(p for p in extra_context_parts if p)

    ruleset = scan.for_agents(ws)
    try:
        packet = consult.build_consult_packet(
            config,
            ws,
            actor,
            topic=opts.topic,
            context=extra_context,
            raw_paths=names,
            mode=opts.mode,
            author_provider=opts.author_provider,
            author_model=opts.author_model,
            prefer_provider=opts.prefer_provider,
            visual_receipt_id=opts.visual_receipt,
            include_visual=True,
            force_visual=opts.visual,
            screenshot_paths=_split_csv(opts.screenshots),
            ruleset=ruleset,
            since=opts.since,
        )
    except HarnessError as exc:
        if isinstance(exc, consult.ReviewerUnavailable):
            if opts.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": exc.code,
                            "hint": exc.hint,
                        }
                    )
                )
            else:
                print(f"{exc}. {exc.hint}")
            return 1
        if exc.code == "change_since_unknown":
            said = f"No commit here is called {screen.name(opts.since)}. `git log` names those that are here."
            told = {"ok": False, "code": exc.code, "hint": said}
            print(json.dumps(told) if opts.json else said)
            return 1
        if isinstance(exc, work.LocalRefusal):
            told = {"ok": False, "code": exc.code, "hint": exc.said}
            print(json.dumps(told) if opts.json else exc.said)
            return 1
        raise
    if opts.json:
        print(json.dumps(packet, indent=2))
    else:
        sel = packet["selection"]
        ctx = cast(dict[str, Any], packet.get("context") or {})
        print(
            f"Consult ({ws.name}, {packet['mode']}): "
            f"author={sel['author_provider']} -> reviewer={sel['reviewer_provider']} "
            f"({sel['reviewer_model']}, policy={sel['policy_source']})"
        )
        print(f"  Author model {sel['author_model']} ({sel['author_model_source']})")
        if resolution := sel.get("resolution"):
            print(
                f"  {resolution['providerInstanceId']}/{resolution['line']} via {resolution['matched_via']} · catalog age {resolution['age_seconds']}s"
            )
        if packet.get("dispatch_id"):
            print(f"  Dispatch ID: {packet['dispatch_id']}")
        if sel.get("warning"):
            print(f"  [warning] {sel['warning']}")
        if packet["high_risk_paths"]:
            print(f"  High-risk paths: {', '.join(packet['high_risk_paths'][:6])}")
        docs_list = cast(list[str], ctx.get("architecture_docs", []))
        if docs_list:
            print(f"  Architecture docs ({len(docs_list)}): {', '.join(docs_list[:5])}")
        callers = cast(list[str], ctx.get("callers", []))
        tests_list = cast(list[str], ctx.get("mapped_tests", []))
        if callers or tests_list:
            print(
                f"  Codebase context: {len(callers)} caller file(s), {len(tests_list)} mapped test(s)"
            )
        vp = cast(dict[str, Any], packet.get("visual_proof") or {})
        vp_shots = cast(list[dict[str, Any]], vp.get("screenshots", []))
        if vp.get("visual_id") or vp_shots:
            print(
                f"  Visual proof: receipt={vp.get('visual_id') or 'attached'}, "
                f"{len(vp_shots)} screenshot(s) attached for multimodal review"
            )
        elif vp.get("affected_routes"):
            aff = [
                str(r["route"])
                for r in cast(list[dict[str, Any]], vp["affected_routes"])
                if not r.get("dynamic")
            ]
            if aff:
                print(
                    f"  [visual] Affected bare default route(s) without fresh visual proof: {', '.join(aff[:5])}"
                )
        print("  delegate_task target:")
        for ln in json.dumps(sel["target"], indent=2).splitlines():
            print(f"    {ln}")
        if packet["targets"]:
            print(
                f"  Included {len(packet['targets'])} target path(s) + full read-only codebase access ({ctx.get('workspace_root', ws)})."
            )
    return 0 if packet["ok"] else 3


def run_ui(argv: Sequence[str]) -> int:
    """Which pages a change touches, pictures handed in for a reader, and finished walks on Colophon."""
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace",
        dest="sub_workspace",
        type=Path,
        default=None,
        help="Workspace root.",
    )
    sub_common.add_argument(
        "--repo",
        dest="sub_repo",
        default="",
        help="Sub-repository name or relative path.",
    )
    sub_common.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=False,
        help="Print JSON output.",
    )

    cli = argparse.ArgumentParser(
        prog="harness ui",
        description="Which pages a change touches, pictures handed in for a reader, and finished walks on Colophon.",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument("--repo", default="", help="Sub-repository name or relative path.")
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    sub = cli.add_subparsers(dest="action")

    rt_p = sub.add_parser(
        "routes",
        parents=[sub_common],
        help="Map modified frontend files to affected bare default UI routes and default-view query-param traps.",
    )
    rt_p.add_argument(
        "paths", nargs="*", help="Changed frontend files (defaults to dirty UI files)."
    )
    rt_p.add_argument("--ref", default="", help="Optional git ref/SHA to analyze.")
    rt_p.add_argument(
        "--specs",
        action="store_true",
        help="Also discover matching Colophon design spec sites for affected routes.",
    )

    att_p = sub.add_parser(
        "attach",
        parents=[sub_common],
        help="Hand in PNG screenshots of the changed pages, for the reader and the landing check.",
    )
    att_p.add_argument(
        "paths", nargs="*", help="Optional changed UI file paths for tree-SHA binding."
    )
    att_p.add_argument(
        "--route",
        required=True,
        action="append",
        help="Default route without a query (e.g. /registry). Once for each --image, in the same order.",
    )
    att_p.add_argument(
        "--image",
        required=True,
        action="append",
        type=Path,
        help="PNG of that route. All pictures of one change go into one call: only the newest call counts.",
    )
    att_p.add_argument(
        "--before",
        action="append",
        default=[],
        metavar="PNG",
        help="What that page looked like before the change. Once for each --image, in the same order. For a page that didn't exist: --before nothing.",
    )
    att_p.add_argument(
        "--spec-image",
        type=Path,
        default=None,
        help="Optional design spec PNG screenshot.",
    )
    att_p.add_argument(
        "--compare-image",
        type=Path,
        default=None,
        help="Optional side-by-side comparison PNG.",
    )
    att_p.add_argument("--base-url", default="", help="Optional app base URL.")
    att_p.add_argument("--spec-url", default="", help="Optional design spec URL.")
    att_p.add_argument(
        "--viewport",
        default="",
        help="Optional expected viewport WIDTHxHEIGHT (defaults to the PNG's actual dimensions).",
    )

    pub_p = sub.add_parser(
        "publish",
        parents=[sub_common],
        allow_abbrev=False,
        help="Put a finished walk on Colophon, read every file back and say which may be deleted here.",
    )
    pub_p.add_argument(
        "folder", type=Path, nargs="?", help="The walk: an index.html and files."
    )
    pub_p.add_argument(
        "--subject", default="", help="Its address for good, without a date."
    )
    pub_p.add_argument(
        "--due",
        action="store_true",
        help="Alone: name what is older than 14 days and has a newer walk, of every subject. Only reads.",
    )
    pub_p.add_argument(
        "--check", action="store_true", help="Show what would go out. Send nothing."
    )
    pub_p.add_argument(
        "--shows",
        action="append",
        default=[],
        metavar="KEY:OUTCOME",
        help="Pin this version to an outcome on the ticket. Give at least eight letters of its ID. Repeat for each outcome.",
    )
    pub_p.add_argument(
        "--ran",
        action="append",
        default=[],
        metavar="COMMIT",
        help="The commit that ran, as written on the page. Repeat for each build.",
    )
    pub_p.add_argument(
        "--anyone-with-the-link-can-open-it",
        dest="everyone",
        action="store_true",
        help="For stakeholders. Needs the next two, and an address of its own.",
    )
    pub_p.add_argument(
        "--pictures-show-data-of",
        default="",
        metavar="WHOM",
        help="Whose data the pictures and recordings show.",
    )
    pub_p.add_argument(
        "--every-picture-looked-at-by",
        default="",
        metavar="WHOM",
        help="Who looked at every picture and every recording.",
    )

    st_p = sub.add_parser(
        "status",
        parents=[sub_common],
        help="Show the latest visual proof of the workspace or a tree, or what became of a published walk.",
    )
    st_p.add_argument("--tree-sha", default="", help="Specific git tree SHA.")
    st_p.add_argument(
        "--receipt",
        default="",
        help="Specific receipt ID (vis-... or walk-...).",
    )
    rec_p = sub.add_parser(
        "record",
        parents=[sub_common],
        help="Record a multimodal visual review verdict (`pass` | `fail`) on a Visual Proof Receipt.",
    )
    rec_p.add_argument("--receipt", required=True, help="Visual receipt ID (vis-...).")
    rec_p.add_argument("--verdict", required=True, choices=("pass", "fail"))
    rec_p.add_argument(
        "--reviewer",
        required=True,
        help="Reviewer provider (codex, claudeAgent, antigravity).",
    )
    rec_p.add_argument("--model", default="", help="Optional reviewer model name.")
    rec_p.add_argument(
        "--author-provider", default="", help="Optional author provider override."
    )
    rec_p.add_argument("--reviewer-thread", default="")
    rec_p.add_argument(
        "--reviewer-run-id",
        default="",
        help="Required with --dispatch-id: the ID of your own run (self-declared), not a thread ID.",
    )
    rec_p.add_argument("--dispatch-id", default="")
    rec_p.add_argument("--require-independent", action="store_true")
    rec_p.add_argument("--summary", default="", help="Concise visual review summary.")

    opts = cli.parse_args(list(argv))
    if opts.action == "publish":
        given = [opts.folder, opts.subject, opts.check, opts.everyone]
        given += [opts.shows, opts.ran]
        given += [opts.pictures_show_data_of, opts.every_picture_looked_at_by]
        if opts.due and any(given):
            pub_p.error(
                "--due stands alone. It looks at every subject of this project."
            )
        if not opts.due and not (opts.folder and opts.subject):
            pub_p.error("a walk needs FOLDER and --subject NAME")
        os.environ.pop("COLOPHON_TOKEN", None)
    config = paths.resolve()
    named = getattr(opts, "sub_workspace", None) or opts.workspace
    ws = _resolve_ws(named, config)
    workspace_policy.validate(ws)
    repo_rel = str(getattr(opts, "sub_repo", "") or opts.repo or "")
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "routes":
        with workspace_policy.only_shows():
            impact = ui_proof.analyze_ui_impact(
                ws,
                radar_cli.names_typed(ws, opts.paths, named),
                repo_filter=repo_rel,
                ref=opts.ref,
            )
        specs_list: list[dict[str, Any]] = []
        if opts.specs:
            sp_res = ui_proof.discover_design_specs(
                ws,
                routes_list=cast(list[str], impact.get("default_capture_routes", [])),
            )
            specs_list = cast(list[dict[str, Any]], sp_res.get("specs", []))
            impact["specs"] = specs_list
        if as_json:
            print(json.dumps(impact, indent=2))
        else:
            print(ui_proof.format_ui_routes_text(impact, specs=specs_list))
        return 0

    if action == "attach":
        author = consult.detect_author_provider()
        if len(opts.route) != len(opts.image):
            cli.error("Name one --route for each --image, in the same order.")
        if opts.before and len(opts.before) != len(opts.image):
            cli.error(
                "Name one --before for each --image, in the same order. For a page that didn't exist: --before nothing."
            )
        res = ui_proof.attach_visual_proof(
            config,
            ws,
            actor,
            pictures=list(zip(opts.route, opts.image, strict=True)),
            before=[
                None if desk.NOTHING.fullmatch(old) else Path(old)
                for old in opts.before
            ],
            spec_image_path=opts.spec_image,
            compare_image_path=opts.compare_image,
            base_url=opts.base_url,
            spec_url=opts.spec_url,
            viewport=opts.viewport,
            repo_filter=repo_rel,
            raw_paths=radar_cli.names_typed(ws, opts.paths, named),
            author_provider=author,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(ui_proof.format_visual_receipt_text(res["receipt"]))
        return 0

    if action == "record":
        author = (
            consult.normalize_provider(opts.author_provider)
            if opts.author_provider.strip()
            else ""
        )
        reviewer = consult.normalize_provider(opts.reviewer)
        updated = receipts.record_visual_review(
            config,
            ws,
            visual_id=opts.receipt,
            verdict=opts.verdict,
            reviewer_provider=reviewer,
            reviewer_model=opts.model,
            author_provider=author,
            reviewer_thread=opts.reviewer_thread or actor.thread_id,
            reviewer_run_id=opts.reviewer_run_id,
            caller_thread=actor.thread_id,
            caller_provider=actor.provider,
            dispatch_id=opts.dispatch_id,
            require_independent=opts.require_independent,
            summary=opts.summary,
        )
        if as_json:
            print(json.dumps(updated, indent=2))
        else:
            print(ui_proof.format_visual_receipt_text(updated))
        return 0 if opts.verdict == "pass" else 3

    if action == "publish":
        say = list[str]().append if as_json else partial(print, flush=True)
        with listening() as stopping:
            if opts.due:
                done = walks.due(config, ws, say, stopping)
            else:
                asked = (opts.folder, opts.subject, opts.check, opts.everyone)
                done = walks.publish(
                    walks.Call(
                        *(config, ws, *asked),
                        whose=opts.pictures_show_data_of,
                        who=opts.every_picture_looked_at_by,
                        shows=tuple(opts.shows),
                        ran=tuple(opts.ran),
                        say=say,
                        stopping=stopping,
                    )
                )
            if as_json:
                print(json.dumps(done, indent=2), flush=True)
        return 0 if done["state"] in ("proven", "checked", "looked") else 3

    rcpt_arg = str(getattr(opts, "receipt", "") or "")
    if rcpt_arg.startswith("walk-"):
        walk = receipts.latest_walk(config, ws, rcpt_arg.removeprefix("walk-"))
        if as_json:
            print(json.dumps({"workspace": str(ws), "receipt": walk}, indent=2))
        elif walk is None:
            print("No such walk was published from this project.")
        else:
            print("\n".join(walk.get("lines", ["NOT FINISHED. Run it again."])))
        return 0
    rec = receipts.latest_visual_receipt(
        config,
        ws,
        repo=repo_rel,
        tree_sha=getattr(opts, "tree_sha", ""),
        visual_id=rcpt_arg,
    )
    if as_json:
        print(json.dumps({"workspace": str(ws), "receipt": rec}, indent=2))
    else:
        print(ui_proof.format_visual_receipt_text(rec, repo=repo_rel))
    return 0
