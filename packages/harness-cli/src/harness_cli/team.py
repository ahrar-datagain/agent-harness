"""Harness project coordination. Shared work survives provider and lead changes."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import files, paths, terminal
from harness_core.coordination import (
    attention,
    commands,
    delivery,
    engine,
    focus,
    intake,
    threads,
    updates,
)
from harness_core.coordination.store import (
    Doc,
    Store,
    actor_for_thread,
    canonical,
    digest,
    key,
    locate,
    require,
    session,
    unique,
)
from harness_core.coordination.view import GraphError, View
from harness_core.errors import HarnessError

_CLEAR_CLAIMS = (
    "After coordinating with the owner, the lead can revise the task and clear all its "
    "claims with harness team correct TASK --generation G --version V --reason REASON --claims"
)
HELP = {
    "label": "Give a session a short display name without changing its permissions.",
    "topic": "Publish a versioned decision, observation, proposal or interface.",
    "plan": "Protect the goal, source, acceptance test and independent assessment.",
    "protect": "Adopt an existing task into an evidence workflow at its current version.",
    "reference": "Link a reviewed local ticket reference from tk coverage. Does not grant edit permission.",
    "work": "Create a basic task without protected acceptance. Use plan for project outcomes.",
    "challenge": "Keep a contrary observation open until answered and resolved.",
    "examine": "Record a first view to examine objections before submission. Further review counts as informed.",
    "answer": "Answer a numbered challenge with evidence, without dismissing it.",
    "resolve": "Accept the exact reply as the challenger or interactive operator.",
    "return": "Hand unfinished work back with evidence, a reason and the next check.",
    "renew": "Open the next due cleanup review. Never touches the filesystem being reviewed.",
    "correct": "Correct an existing task or its dependency list.",
    "assign": "Bind a worker and independent reviewer.",
    "pause": "Pause this task and invalidate dependent results.",
    "resume": "Resume a paused task after checking its scope.",
    "cancel": "Cancel and release its claims, preserving evidence.",
    "apply": "Record how the current inputs changed the chosen work.",
    "dispute": "Hold work and challenge an assumption with a reason.",
    "investigate": "Share the observation, counterexample and reversal condition.",
    "progress": "Leave a concise update for the next participant.",
    "measure": "Record observed start and end events, including misses, for the current goal.",
    "submit": "Submit a result and evidence for this exact input version.",
    "assess": "Record the independent first assessment before opening author notes.",
    "review": "Pass or return this exact submission for changes.",
    "prepare": "Propose a specific external action. Never executes it.",
    "approve": "Lead or operator approval for an exact proposed action.",
    "withdraw": "Withdraw an action before its first attempt.",
    "release": "Release a completed task's resource claims.",
    "begin": "Reserve once before issuing an approved action.",
    "finish": "Reconcile an existing attempt using its destination receipt.",
    "dispatch": "Reserve one child and return a host delegation request.",
    "bind": "Confirm a reserved launch with its receipt and actual worker.",
    "handover": "Begin transfer to the named successor.",
    "accept": "Accept leadership at the inspected position.",
    "settings": "Change project policy as the active lead or operator.",
    "extend": "Extend the review window as the active lead (same generation) or operator.",
}
SUGGESTIONS = {
    "incomplete": "Release requires completed work. " + _CLEAR_CLAIMS,
    "graph_cycle": "Prerequisites form a cycle. Ask the lead to check the affected tasks.",
    "graph_missing": "A prerequisite or task event is missing. Ask the lead to check the affected tasks.",
    "model_refused": "No version of this thread's model line can be used here now. harness roster resolve INSTANCE/LINE says why and what settles it. An exact model in the project's settings is taken as written.",
    "already_assigned": "Use harness team refresh to discover your current work. A separate assignment must not replace an active scope.",
    "not_assigned": "Use team refresh to find your roles. In your own user-started T3 thread, use team take to claim separate work. Never ask the user to relay a task ID.",
    "claim_conflict": "Another task holds this resource. Unrelated work can continue. "
    + _CLEAR_CLAIMS,
    "transport": "The local T3 client could not confirm the project, running role or assignment. Check the matching client version and the original start before retrying.",
    "thread_role": "Use TASK@VERSION for an unassigned worker, TASK@VERSION:reviewer for an independent reviewer, or TASK@VERSION:replace after a verified handback.",
    "role_changed": "The task has a different owner or reviewer. Recheck the assignment and reconcile its existing start.",
    "reviewer_pending": "The submission can be recorded. Wait for the new review assignment before evaluating it.",
    "project_threads": "Project threads need an approved T3 project binding and active routing permission. Check the operator's routing choice.",
    "thread_origin": "The original T3 sender, project, thread or assignment does not match. Keep the reservation pending for the lead.",
    "thread_page": f"Use a nonempty page of at most {threads.HOST_PAGE} project threads per native request. Use a distinct request per page.",
    "single_target": "For a single thread configure a complete provider and model choice or inherit both.",
    "split_first": "A lead already owns active work. Route this outcome to a separate owner or give --retain-reason stating why it depends on lead authority.",
    "linked_plan": "Use a protected plan with a parent. Give each writer disjoint claims. Use diagnosis for read-only work.",
    "launch": "Check the original project action and team roster. A changed or pending reservation cannot be launched again.",
    "budget": "Reconcile pending project launches or reduce this batch to the available allowance.",
    "identity": "Use the enrolled T3 thread's own session for this operation.",
    "upgrade": "The workspace has an older preview schema. The lead can run harness team upgrade.",
    "metric_boundary": "Use the original start and end events with timestamp sources. Do not substitute a faster interval.",
    "timestamp": "Use ISO timestamps with offsets, and keep each stage inside the measured interval.",
    "measure_first": "Use team measure to save the current release timing and submit its position as --measurement.",
    "measurement_changed": "The observed environment or revision differs from this submission.",
    "account_first": "Inspect the transfer. Give --cut, --note with your next checks and --counterexample with an assumption to challenge.",
    "interface_mismatch": "Check every interface field against the producer. Supply the agreed --interfaces map or dispute the mismatch.",
    "integration": "Supply --integration with a version and combined-test receipt for each interface.",
    "constraint": "Identify what would break with --evidence and give the test that could change the constraint with --reconsider.",
    "investigate": "Refresh this task, record the producer, consumer and test with team investigate, then apply.",
    "read_only": "This assignment allows investigation reports only. Edits and external actions are disabled.",
    "protected": "Preserve the original goal. Challenge the assumption, open a linked outcome or ask the operator to correct the requirement.",
    "challenged": "Read the open questions. Supply evidence with team answer. The challenger resolves an exact reply.",
    "evidence_diff": "Give --stance retain or revise and --evidence naming the decisive observation.",
    "exposure": "Declare --exposure fresh or informed and cite the evidence you personally checked.",
    "informed": "An informed critique can request changes. Bind a fresh reviewer for independent acceptance.",
    "cycle": "Read the current due date and last_pass. Use renew when due.",
    "missed_target": "Record the measured miss with progress or return. The target still applies.",
    "proof_fields": "Read harness team requirements WORKFLOW for the required structured evidence.",
    "returned": "Check the handoff and select a responsible owner before resuming.",
    "ticket_refresh": "Run harness tk refresh ISSUE in the assigned session, then harness team refresh TASK.",
    "no_session": "Use your agent session or a normal terminal with --operator.",
    "not_initialized": "Run harness team init from the project root first.",
    "refresh": "Run harness team refresh TASK and read the changed inputs.",
    "read": "Run harness team apply after reviewing the current task.",
    "generation": "Read harness team brief for the current lead generation.",
    "stale": "Review harness team refresh TASK before continuing.",
    "handover": "An explicit handover is in progress (unattended transfer_due does not freeze work). Run harness team check-in if incumbent, or harness team inspect/accept if standby. Never ask the user to run --operator extend.",
    "reconcile": "Inspect pending effects and verify their outcome at the destination.",
    "reviewer_changed": "Read the current reviewer in the task brief. Use --previous-reviewer with that identity when changing only the evaluator.",
    "changed": "Read the latest view before updating. A successor must inspect it again.",
    "operator": "Only explicit operator-reserved changes require an interactive terminal. Active leads handle settings, standby, check-in, handover, and approvals directly; never ask the user to run --operator extend.",
    "uncertain": "Check the original request in the project history before retrying.",
}


def _ticket_pin(
    s: Store, task: str, who: str, *, select: bool = False
) -> tuple[str | None, str | None]:
    """Fetch outside the work transaction. A different receipt requires another read."""
    from harness_guardd import ticket_read

    with s.open() as db:
        row = View(s, db, who).one(task)
        ticket = row["ticket"]
        saved = db.execute(
            "SELECT ticket_receipt FROM seen WHERE task=? AND actor=?", (task, who)
        ).fetchone()
        if row["owner"] != who or not ticket:
            return None, None
    try:
        policy = ticket_read.locate(s.config, s.root)
        slot = ticket_read.session(s.config, None)
        current = files.read_state(slot)
        if not isinstance(current, dict) or current.get("key") != ticket:
            raise ValueError
        pin = digest(
            [
                current.get(k)
                for k in (
                    "key",
                    "version",
                    "scope",
                    "projection",
                    "etag",
                    "origin",
                    "policy",
                )
            ]
        )
        if not select and (not saved or saved[0] != pin):
            raise ValueError
        if (
            ticket_read.authorize(
                policy, s.config, slot, time.monotonic() + ticket_read.CHECK_SECONDS
            )
            or files.read_state(slot) != current
        ):
            raise ValueError
    except Exception:
        raise HarnessError("team_ticket_refresh") from None
    return ticket, pin


def structured(raw: str) -> object:
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except ValueError, HarnessError, RecursionError:
        raise argparse.ArgumentTypeError("Use JSON with unique keys.") from None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="harness team", description=__doc__, allow_abbrev=False
    )
    root.add_argument(
        "--workspace",
        type=Path,
        help="Starting workspace. Defaults to the nearest enrolled parent.",
    )
    root.add_argument(
        "--operator",
        action="store_true",
        help="Local interactive operator control. Unavailable in agent sessions.",
    )
    root.epilog = (
        "Lean daily workflow: brief, board, take, progress, submit, review, inbox, deliver. "
        "For live git-aware file claims & safe landing, use `harness radar`, `harness brief`, and `harness land-check`."
    )
    sub = root.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(
            name, help=help_text, description=help_text, allow_abbrev=False
        )

    ident = add(
        "identity",
        "Print this session's opaque identity or derive one for a T3 thread.",
    )
    ident.add_argument("--thread")
    init = add(
        "init",
        "Create a private project under the current identity. No hooks or network.",
    )
    init.add_argument("--name", required=True)
    init.add_argument("--lead")
    init.add_argument("--term-hours", type=int, default=24)
    init.add_argument("--host-project")
    init.add_argument("--tenant")
    init.add_argument("--project-key")
    board = add("board", "Show the dependency and ownership view.")
    board.add_argument(
        "--include-closed",
        action="store_true",
        help="Include verified and cancelled history in a private HTML snapshot.",
    )
    formats = board.add_mutually_exclusive_group()
    formats.add_argument(
        "--html",
        action="store_true",
        help="Print a self-contained, private interactive report to stdout.",
    )
    formats.add_argument("--json", action="store_true")
    formats.add_argument(
        "--save",
        action="store_true",
        help="Save the current private HTML board in your local state directory.",
    )
    brief = add("brief", "Read a current task or resume your project.")
    brief.add_argument("id", nargs="?")
    catch_up = add(
        "catch-up", "List open outcomes, late work, missing owners and next checks."
    )
    catch_up.add_argument("--after", type=int, default=0)
    impact = add(
        "impact",
        "Show visible users of a shared fact and whether they applied and tested it.",
    )
    impact.add_argument("id")
    deadlines = add(
        "deadlines",
        "Read the next page of current deadlines and escalations, without sending.",
    )
    deadlines.add_argument("--within-hours", type=int)
    for readout in (impact, deadlines, catch_up):
        readout.add_argument("--limit", type=int, default=50)
        readout.add_argument(
            "--position", type=int, help="Reject changed state between pages."
        )
        if readout != catch_up:
            readout.add_argument("--cursor", default="")
    changes = add("changes", "Read visible changes in a stable window.")
    history = add("history", "Read one task's investigation and decision trail.")
    history.add_argument("id")
    changes.add_argument("--through", type=int)
    for p in (changes, board, history, brief):
        p.add_argument("--after", type=int, default=0)
        p.add_argument("--limit", type=int, default=50)
    for op, help_text in (
        ("read-topic", "Read the current version of a shared fact."),
        ("refresh", "Discover your assignments, or select TASK and read its inputs."),
        ("check", "Check readiness for an assigned task."),
    ):
        p = add(op, help_text)
        if op == "refresh":
            p.add_argument("id", nargs="?")
        else:
            p.add_argument("id")
        if op == "check":
            p.add_argument("--version", required=True, type=int)
            p.add_argument(
                "--read-only",
                action="store_true",
                help="Verify a report-only assignment without requesting write clearance.",
            )
    add("inspect", "Read the handover and pin its position for acceptance.")
    add(
        "upgrade",
        "Upgrade a local project from a preview. Preserves assignments and history.",
    )
    from harness_core.coordination import workflows

    requirements = add(
        "requirements",
        "Show the required assessment and outcome fields for one workflow.",
    )
    requirements.add_argument("workflow", choices=workflows.KINDS)
    add("connect", "Register the current T3 session for the approved project relay.")
    add(
        "check-in",
        "Confirm the same active T3 lead when a review date passes. Keeps assignments, standby, roles and jobs in place.",
    )
    sb = add(
        "standby",
        "Nominate, verify, or clear a non-executing standby successor without waking it or transferring authority.",
    )
    sb_group = sb.add_mutually_exclusive_group(required=True)
    sb_group.add_argument(
        "--thread", help="Candidate T3 thread ID to verify read-only."
    )
    sb_group.add_argument("--actor", help="Explicit opaque actor ID for standby.")
    sb_group.add_argument(
        "--clear", action="store_true", help="Clear the current standby nomination."
    )
    add(
        "status",
        "Concise live summary of lead continuity, standby, active claims, pending deliveries, and hooks.",
    )
    take = add(
        "take",
        "Claim the user's independent request in this T3 project thread. No lead action or prior task ID required.",
    )
    take.add_argument("--objective", required=True)
    take.add_argument("--done-when", required=True)
    take.add_argument("--claims", nargs="+", default=[])
    take.add_argument(
        "--workflow", default="change", choices=["change", "journey", "diagnosis"]
    )
    roster = add(
        "roster",
        "Check current owners and live T3 presence without reading chats or waking workers.",
    )
    roster.add_argument("--after", type=int, default=0)
    roster.add_argument("--limit", type=int, default=50)
    roster.add_argument("--position", type=int)
    split = add(
        "split",
        "Route authorized linked outcomes to separate project threads. Submit the returned native T3 call immediately from this same lead, then confirm team roster.",
    )
    split.add_argument("--request", required=True)
    split.add_argument("--generation", type=int, required=True)
    split.add_argument("tasks", nargs="+", metavar="TASK@VERSION[:reviewer|:replace]")
    add(
        "join",
        "Verify this new thread's original assignment and bind to its current scope.",
    ).add_argument("effect")
    add("configure", "Edit project settings interactively in an operator terminal.")
    inbox = add(
        "inbox", "Read a page of notices. Use --ack to confirm receipt of that page."
    )
    inbox.add_argument("--ack", action="store_true")
    inbox.add_argument("--limit", type=int, default=50)
    send = add("deliver", "Drain an event window through the approved active T3 relay.")
    send.add_argument("--limit", type=int, default=50)
    receipts = add(
        "receipts",
        "Check delivery and acknowledgement positions without opening a conversation.",
    )
    receipts.add_argument("--after", default="")
    receipts.add_argument("--limit", type=int, default=50)
    add("record", "Read a single typed command as JSON on stdin. No raw prompts.")
    add(
        "intake",
        "Route a structured question, continuation, new outcome, hold or correction from stdin.",
    )
    for op, (required, optional) in commands.OPS.items():
        p = add(op, HELP[op])
        p.add_argument(
            "--request",
            help="Stable operation key. Defaults to the request fingerprint.",
        )
        p.add_argument(
            "--generation",
            type=int,
            required=True,
            help="Current lead generation from brief.",
        )
        if "id" in required.split():
            p.add_argument("id")
        for field in (required + " " + optional).split():
            if field == "id":
                continue
            arg = "--" + field.replace("_", "-")
            kw: dict[str, Any] = {"required": field in required.split()}
            if field in ("after", "needs", "claims"):
                kw.update(nargs="*", metavar="KEY")
            elif field in (
                "term_hours",
                "notice_hours",
                "version",
                "submission",
                "position",
                "budget",
                "cadence_hours",
                "last_pass",
                "measurement",
                "challenge",
                "reply",
            ):
                kw.update(type=int)
            elif field in ("review", "delivery", "contributes"):
                kw.update(action=argparse.BooleanOptionalAction, default=None)
            elif field in (
                "counts",
                "pins",
                "model_options",
                "role_policy",
                "metric",
                "trace",
                "outcome_proof",
                "timing",
                "interfaces",
                "reference",
                "contract",
                "integration",
            ):
                kw.update(type=structured)
            elif field == "workflow":
                kw.update(choices=workflows.KINDS)
            elif field == "exposure":
                kw.update(choices=["fresh", "informed"])
            elif field == "stance":
                kw.update(choices=["retain", "revise"])
            elif field == "routing":
                kw.update(choices=["manual", "linked"])
            elif field == "origin":
                kw.update(
                    choices=[
                        "observation",
                        "proposal",
                        "direction",
                        "interface",
                        "decision",
                        "constraint",
                    ]
                )
            elif field == "verdict":
                kw.update(choices=["pass", "fail"])
            elif field == "outcome":
                kw.update(choices=["complete", "failed", "absent"])
            p.add_argument(arg, **kw)
    return root


def request(options: argparse.Namespace) -> Doc:
    if options.command == "record":
        d = commands.decode(sys.stdin.read())
    else:
        d = {
            k: v
            for k, v in vars(options).items()
            if v is not None and k not in {"workspace", "operator", "command"}
        }
        d["op"] = options.command
    if "request" not in d:
        d["request"] = digest(d)
    return d


def principal(operator: bool, *, export: bool = False) -> str:
    if operator:
        require(
            (
                terminal.person_present()
                or (export and terminal.refusal(output_redirected=True) is None)
            )
            and not any(
                os.getenv(k)
                for k in (
                    "T3CODE_THREAD_ID",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_SESSION_ID",
                    "ANTIGRAVITY_CONVERSATION_ID",
                    "CLAUDE_CODE_AGENT_ID",
                    "CLAUDE_CODE_SUBAGENT_ID",
                    "CODEX_SUBAGENT_ID",
                )
            ),
            "operator",
        )
        return digest(["operator", os.geteuid()])
    return session()


def configure(v: View) -> Doc:
    require(v.operator, "operator")
    state = v.overview()
    change: Doc = {
        "op": "settings",
        "generation": state["generation"],
        "position": state["position"],
    }
    options = (
        ("term_hours", "Lead term in hours"),
        ("notice_hours", "Advance warning in hours"),
        ("routing", "Linked work routing (manual or linked)"),
        ("successor", "Successor identity"),
        ("budget", "Concurrent pending launch allowance"),
        ("model", "Requested model"),
        ("provider", "Provider instance ID"),
        ("model_options", "Provider options as a JSON object"),
        ("review", "Require independent review (yes or no)"),
        ("delivery", "Send private T3 notices (yes or no)"),
    )
    print(
        "Press Enter to keep a setting. Use - to clear a successor, model, provider, provider options or budget.",
        file=sys.stderr,
    )
    for field, label in options:
        print(
            f"{label} [{state[field if field != 'review' else 'review_required']}] ",
            file=sys.stderr,
            end="",
            flush=True,
        )
        value = input().strip()
        if not value:
            continue
        if value == "-" and field in ("successor", "budget", "model", "provider"):
            change[field] = None
        elif field == "model_options":
            change[field] = {} if value == "-" else commands.decode(value)
        elif field in ("budget", "term_hours", "notice_hours"):
            change[field] = int(value)
        elif field in ("review", "delivery"):
            require(value in ("yes", "no"))
            change[field] = value == "yes"
        else:
            change[field] = value
    change["request"] = digest(change)
    return change


def run(argv: Sequence[str]) -> int:
    args = parser().parse_args(argv)
    cmd = args.command
    try:
        if cmd == "requirements":
            from harness_core.coordination import workflows

            print(canonical(workflows.requirements(args.workflow)))
            return 0
        if cmd == "identity":
            print(
                actor_for_thread(args.thread)
                if args.thread
                else principal(args.operator)
            )
            return 0
        who = principal(
            args.operator,
            export=cmd
            in {
                "board",
                "brief",
                "changes",
                "history",
                "receipts",
                "read-topic",
                "impact",
                "catch-up",
                "deadlines",
            },
        )
        conf = paths.resolve()
        root = (args.workspace or Path.cwd()).resolve(strict=True)
        if cmd != "init" and args.workspace is None:
            root = locate(conf, root)
        store = Store(conf, root)
        result: Doc
        notify = False
        if cmd == "init":
            require(args.lead is None or args.operator, "operator")
            result = commands.initialize(
                store,
                args.lead or who,
                name=args.name,
                term_hours=args.term_hours,
                host_project=args.host_project,
                tenant=args.tenant,
                project_key=args.project_key,
            )
        elif cmd == "upgrade":
            with store.open(write=True) as db:
                v = View(store, db, who, operator=args.operator)
                require(v.lead or v.operator, "lead_only")
                result = {
                    "schema": db.execute("PRAGMA user_version").fetchone()[0],
                    "position": v.meta["updated"],
                }
        elif cmd == "refresh" and args.id is None:
            with store.open() as db:
                result = attention.assignments(
                    View(store, db, who, operator=args.operator)
                )
        elif cmd == "refresh":
            ticket, pin = _ticket_pin(store, key(args.id), who, select=True)
            result = engine.refresh(
                store,
                who,
                args.id,
                expected_ticket=ticket,
                ticket_receipt=pin,
            )
            notify = bool(result.get("ticket_changed"))
        elif cmd == "inspect":
            result = engine.handover(store, who, operator=args.operator)
        elif cmd == "check-in":
            from harness_core.coordination import continuity

            result = continuity.check_in(store, who)
        elif cmd == "standby":
            from harness_core.coordination import continuity

            result = continuity.standby(
                store,
                who,
                thread=args.thread,
                actor=args.actor,
                clear=args.clear,
                operator=args.operator,
            )
            notify = True
        elif cmd == "status":
            with store.open() as db:
                v = View(store, db, who, operator=args.operator)
                meta = v.overview()
                open_rows = v.active_rows(0, 200, True)
                active_tasks = [r for r in open_rows if focus.is_open(r)]
                claims = {r["id"]: r["claims"] for r in active_tasks if r["claims"]}
                pending_outbox = db.execute(
                    "SELECT count(*) FROM outbox WHERE status IN ('ready','deferred','queued','uncertain')"
                ).fetchone()[0]
                routed_count = db.execute("SELECT count(*) FROM routes").fetchone()[0]
                result = {
                    "workspace": meta["workspace"],
                    "generation": meta["generation"],
                    "state": meta["state"],
                    "clock_drift": meta["clock_drift"],
                    "lead": meta["lead"],
                    "due": meta["due"],
                    "successor": meta["successor"],
                    "standby": meta["standby"],
                    "delivery": meta["delivery"],
                    "project_threads": meta["project_threads"],
                    "open_tasks": len(active_tasks),
                    "active_claims": claims,
                    "routed_participants": routed_count,
                    "pending_deliveries": pending_outbox,
                }
        elif cmd == "connect":
            updates.connect(store, who, os.environ.get("T3CODE_THREAD_ID", ""))
            result = {"registered": True}
        elif cmd == "roster":
            result = threads.roster(store, who, args.after, args.limit, args.position)
        elif cmd == "take":
            result = threads.take(
                store, who, args.objective, args.done_when, args.claims, args.workflow
            )
            result["assignment"] = engine.refresh(
                store,
                who,
                result["id"],
            )
            result["next"] = (
                "Task ready. You own this direct task and can edit its claimed paths immediately."
            )
            notify = not result["replayed"]
        elif cmd == "split":
            tasks: list[tuple[str, int]] = []
            roles: dict[str, str] = {}
            for item in args.tasks:
                token, sep, role = item.partition(":")
                name, _, version = token.partition("@")
                require(version.isascii() and version.isdigit(), "stale")
                tasks.append((name, int(version)))
                if sep:
                    require(role in ("reviewer", "replace"), "thread_role")
                    roles[name] = role
            result = threads.split(
                store, who, args.generation, args.request, tasks, roles=roles
            )
        elif cmd == "join":
            result = threads.join(store, who, args.effect)
            with store.open() as db:
                task = View(store, db, who).one(result["id"])
            if task["ticket"] and task["owner"] == who:
                result["next"] = (
                    "Use harness tk refresh "
                    + task["ticket"]
                    + " then harness team refresh "
                    + result["id"]
                    + "."
                )
            else:
                result["assignment"] = engine.refresh(
                    store,
                    who,
                    result["id"],
                )
                result["next"] = (
                    "Record your own first assessment before reading author evidence. Use team assess then review."
                    if task["reviewer"] == who
                    else "Record the independent investigation. Apply and check the current assignment."
                )
            notify = not result["replayed"]
        elif cmd == "deliver":
            result = delivery.relay(
                store, who, limit=args.limit, operator=args.operator
            )
        elif cmd == "inbox":
            result = updates.inbox_page(
                store, who, limit=args.limit, consume=args.ack, operator=args.operator
            )
        elif cmd in commands.OPS or cmd in ("record", "configure", "intake"):
            if cmd == "configure":
                with store.open() as db:
                    snapshot = View(store, db, who, operator=args.operator)
                d = configure(snapshot)
            elif cmd == "intake":
                d = commands.decode(sys.stdin.read())
            else:
                d = request(args)
            if d.get("op") in (
                "apply",
                "submit",
                "begin",
                "prepare",
                "progress",
                "investigate",
                "measure",
            ):
                _ticket_pin(store, key(d.get("id")), who)
            result = (
                intake.route(store, who, d, operator=args.operator)
                if cmd == "intake"
                else engine.execute(store, who, d, operator=args.operator)
            )
            notify = not result.get("unchanged") and not result["replayed"]
        else:
            if cmd == "check":
                _ticket_pin(store, key(args.id), who)
            with store.open() as db:
                v = View(store, db, who, operator=args.operator)
                if cmd == "check":
                    if args.read_only:
                        row = v.one(key(args.id))
                        require(
                            row["read_only"] and row["version"] == args.version, "stale"
                        )
                        v.writable(row, reporting=True)
                    else:
                        row = v.authorize(key(args.id), args.version)
                    result = {
                        "status": row["status"],
                        "version": row["version"],
                        "generation": v.meta["generation"],
                        **({"read_only": True} if args.read_only else {}),
                    }
                elif cmd == "history":
                    result = updates.history(v, args.id, args.after, args.limit)
                elif cmd == "catch-up":
                    result = attention.catch_up(
                        v, args.after, args.limit, args.position
                    )
                elif cmd == "impact":
                    result = attention.impact(
                        v, args.id, args.cursor, args.limit, args.position
                    )
                elif cmd == "deadlines":
                    result = attention.deadlines(
                        v, args.cursor, args.limit, args.position, args.within_hours
                    )
                elif cmd == "receipts":
                    result = updates.status(v, after=args.after, limit=args.limit)
                elif cmd == "changes":
                    result = updates.changes(v, args.after, args.limit, args.through)
                elif cmd == "read-topic":
                    result = updates.topic(v, args.id)
                elif cmd == "brief":
                    name = args.id or v.current()
                    result = (
                        {**v.overview(), "task": v.one(name)}
                        if name
                        else v.board(args.after, args.limit)
                    )
                else:
                    from harness_core.coordination import board

                    exporting = args.html or args.save
                    require(exporting or not args.include_closed, "fields")
                    result = v.board(
                        args.after,
                        args.limit,
                        complete=exporting,
                        active=exporting and not args.include_closed,
                    )
                    if exporting:
                        result["open_only"] = not args.include_closed
                    if args.save:
                        from harness_core import files

                        directory = conf.ensure_state_dir(store.file.parent / "boards")
                        saved = directory / (who + ".html")
                        files.atomic_write(saved, board.html(result).encode())
                        print(saved)
                        return 0
                    if not args.json:
                        print(board.html(result) if args.html else board.text(result))
                        return 0
        # A committed receipt must survive a notification failure. Never
        # repeat the originating change in order to retry the relay.
        print(canonical(result), flush=True)
        if notify:
            try:
                with store.open() as db:
                    enabled = db.execute("SELECT delivery FROM project").fetchone()[0]
                if enabled:
                    feedback = delivery.relay(
                        store, who, operator=args.operator, respect_backoff=True
                    )
                    print(canonical({"relay": feedback}), file=sys.stderr)
            except (
                HarnessError,
                OSError,
                ValueError,
                TypeError,
                subprocess.SubprocessError,
                sqlite3.Error,
            ):
                print(
                    "Delivery pending. Reconcile with harness team inbox.",
                    file=sys.stderr,
                )
        if cmd == "deliver" and any(
            result[k] for k in ("queued", "deferred", "uncertain", "more", "pending")
        ):
            return 3
        return 0
    except (
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
        OSError,
        KeyError,
        OverflowError,
        TypeError,
        EOFError,
        RecursionError,
        HarnessError,
    ) as exc:
        code = (
            exc.code
            if isinstance(exc, HarnessError) and exc.code.startswith("team_")
            else "team_invalid"
        )
        print(
            canonical(
                {
                    "code": code,
                    **(
                        {"task_ids": exc.task_ids}
                        if isinstance(exc, GraphError) and exc.task_ids
                        else {}
                    ),
                    "hint": SUGGESTIONS.get(
                        code[5:], "Check the project, assignment and command fields."
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 3
