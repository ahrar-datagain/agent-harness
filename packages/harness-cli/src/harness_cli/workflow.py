"""CLI commands for harness stats (telemetry scoreboard) and harness eval."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    colophon_tickets,
    consult,
    context_pack,
    desk,
    evals_api,
    leak,
    locks,
    migration_giver,
    migration_map,
    migration_view,
    parity,
    paths,
    radar,
    receipts,
    routes,
    screen,
    sensors,
    telemetry,
    ui_proof,
    walks,
    watchdog,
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
    return radar.resolve_workspace(config=config)


def run_stats(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness stats",
        description="Local telemetry scoreboard: verify-changed latency, land-check pass rate, and task throughput.",
    )
    cli.add_argument(
        "--workspace",
        type=Path,
        help="Filter metrics to one workspace (omit with --all to aggregate everything).",
    )
    cli.add_argument(
        "--all",
        action="store_true",
        help="Aggregate across all tracked workspaces.",
    )
    cli.add_argument(
        "--days",
        type=int,
        default=14,
        help="Lookback window in days (default: 14).",
    )
    cli.add_argument(
        "--flaky",
        action="store_true",
        help="Show focused flaky-test quarantine and repeated-failure offenders.",
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = None if opts.all else _resolve_ws(opts.workspace, config)
    if ws:
        with workspace_policy.only_shows():
            workspace_policy.location(ws)
    summary = telemetry.summarize(config, workspace=ws, days=opts.days)
    desks = [] if opts.flaky else desk.counts(config.state, opts.days, time.time())
    summary["desks"] = desks
    if opts.json:
        if opts.flaky:
            v = cast(dict[str, Any], summary["verify_changed"])
            print(
                json.dumps(
                    {
                        "scope": summary["scope"],
                        "days": summary["days"],
                        "flaky_steps": v.get("flaky_steps", []),
                        "repeated_failures": v.get("repeated_failures", []),
                        "flaky_retries": v.get("flaky_retries", {}),
                    },
                    indent=2,
                )
            )
        else:
            print(json.dumps(summary, indent=2))
    elif opts.flaky:
        print(telemetry.format_flaky_text(summary))
    else:
        print(telemetry.format_stats_text(summary))
        print("".join(f"{line}\n" for line in desk.counted(desks, time.time())), end="")  # fmt: skip
    return 0


def run_eval(argv: Sequence[str]) -> int:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace",
        dest="sub_workspace",
        type=Path,
        default=None,
        help="Workspace root.",
    )
    sub_common.add_argument(
        "--file",
        dest="sub_file",
        type=Path,
        default=None,
        help="Explicit path to cases.json.",
    )
    sub_common.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=False,
        help="Print JSON output.",
    )

    cli = argparse.ArgumentParser(
        prog="harness eval",
        description="Run sensor calibration evals or capture real bug fixes into permanent regression cases.",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument(
        "--file", type=Path, default=None, help="Explicit path to cases.json."
    )
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    sub = cli.add_subparsers(dest="action")

    run_p = sub.add_parser(
        "run", parents=[sub_common], help="Calibrate all sensor-backed eval cases."
    )
    run_p.add_argument(
        "--score",
        type=Path,
        help="Optional JSON file mapping {case_id: response_text} to score rubrics.",
    )

    sub.add_parser(
        "list",
        parents=[sub_common],
        help="List all registered regression/rubric eval cases.",
    )

    add_p = sub.add_parser(
        "add-case",
        parents=[sub_common],
        help="Calibrate and save a new regression case (from files, strings, or --from-git-fix).",
    )
    add_p.add_argument(
        "--id", required=True, help="Unique case ID (e.g. n1-invoice-batch)."
    )
    add_p.add_argument(
        "--rule",
        required=True,
        choices=sensors.ALL_RULES,
        help="Sensor rule expected to catch bad_code and pass good_code.",
    )
    add_p.add_argument(
        "--filename",
        help="Synthetic or relative filename (defaults to --from-git-fix path).",
    )
    add_p.add_argument(
        "--from-git-fix",
        help="Relative path of a fixed file in the workspace (HEAD=bad, working tree=good; or use --commit).",
    )
    add_p.add_argument(
        "--commit",
        default="",
        help="Optional git commit SHA/ref for --from-git-fix (captures commit~1 as bad, commit as good).",
    )
    add_p.add_argument("--category", default="regression", help="Case category label.")
    add_p.add_argument("--bad-file", type=Path, help="File containing buggy code.")
    add_p.add_argument("--good-file", type=Path, help="File containing fixed code.")
    add_p.add_argument("--bad-code", help="Inline buggy snippet.")
    add_p.add_argument("--good-code", help="Inline fixed snippet.")
    add_p.add_argument(
        "--prompt", default="", help="Short description of the real incident."
    )
    add_p.add_argument(
        "--replace",
        action="store_true",
        help="Overwrite an existing case with the same --id.",
    )

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws_arg = getattr(opts, "sub_workspace", None) or opts.workspace
    file_arg = getattr(opts, "sub_file", None) or opts.file
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    ws = _resolve_ws(ws_arg, config)
    action = opts.action or "run"
    cases_path = evals_api.resolve_cases_path(
        ws,
        explicit=file_arg,
        config=config,
        for_write=(action == "add-case"),
    )

    if action == "list":
        cases = evals_api.load_cases(cases_path)
        if as_json:
            print(
                json.dumps(
                    {
                        "path": str(cases_path),
                        "total": len(cases),
                        "cases": [
                            {
                                "id": c.get("id"),
                                "category": c.get("category", ""),
                                "sensor_rule": c.get("sensor_rule", ""),
                                "filename": c.get("filename", ""),
                            }
                            for c in cases
                        ],
                    },
                    indent=2,
                )
            )
        else:
            print(f"Eval cases ({len(cases)} in {cases_path}):")
            for c in cases:
                rule = c.get("sensor_rule") or "rubric-only"
                print(f"  - {c.get('id')} [{c.get('category', 'general')}] ({rule})")
        return 0

    if action == "add-case":
        if opts.from_git_fix:
            bad_code, good_code = evals_api.extract_git_fix_pair(
                ws, opts.from_git_fix, commit=opts.commit
            )
            filename = opts.filename or opts.from_git_fix
        else:
            if opts.bad_file is not None:
                bad_code = opts.bad_file.read_text(encoding="utf-8")
            elif opts.bad_code is not None:
                bad_code = opts.bad_code
            else:
                print("Provide --from-git-fix, --bad-file, or --bad-code.")
                return 2
            if opts.good_file is not None:
                good_code = opts.good_file.read_text(encoding="utf-8")
            elif opts.good_code is not None:
                good_code = opts.good_code
            else:
                print("Provide --from-git-fix, --good-file, or --good-code.")
                return 2
            if not opts.filename:
                print("Provide --filename when not using --from-git-fix.")
                return 2
            filename = opts.filename

        res = evals_api.add_case(
            cases_path,
            case_id=opts.id,
            rule=opts.rule,
            filename=filename,
            bad_code=bad_code,
            good_code=good_code,
            prompt=opts.prompt,
            category=opts.category,
            replace=opts.replace,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            cal = cast(dict[str, Any], res["calibration"])
            if res["ok"]:
                print(
                    f"eval add-case: SAVED {opts.id} ({opts.rule}) -> {res['path']} "
                    f"(calibrated RED+GREEN; total={res['total_cases']})"
                )
            else:
                print(
                    f"eval add-case: REJECTED {opts.id} — calibration failed "
                    f"(caught_bad={cal['caught_bad']}, clean_good={cal['clean_good']})"
                )
        return 0 if res["ok"] else 3

    # run
    cases = evals_api.load_cases(cases_path)
    score_file = getattr(opts, "score", None)
    if score_file is not None:
        raw = json.loads(score_file.read_text(encoding="utf-8"))
        report = evals_api.score_responses(
            cases, {str(k): str(v) for k, v in raw.items()}
        )
    else:
        report = evals_api.calibrate_sensors(cases)
    report["path"] = str(cases_path)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "OK" if report["ok"] else "FAILED"
        rate = (
            f" — {report['passed']}/{report['checked']} ({report['pass_rate_pct']}%)"
            if "pass_rate_pct" in report
            else ""
        )
        print(
            f"evals: {status} ({len(report['results'])} case(s){rate} from {cases_path})"
        )
        for row in report["results"]:
            ok = row.get("passed", row.get("ok"))
            detail = ""
            if not ok and "caught_bad" in row:
                detail = (
                    f" [caught_bad={row['caught_bad']}, clean_good={row['clean_good']}]"
                )
            print(
                f"  [{'ok' if ok else 'FAIL'}] {row['id']} ({row.get('rule', 'rubric')}){detail}"
            )
    return 0 if report["ok"] else 3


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
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "acquire":
        ttl_s = locks.parse_ttl_seconds(opts.ttl)
        res = locks.acquire_lock(
            config, ws, actor, opts.name, ttl_seconds=ttl_s, note=opts.note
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
        res = locks.release_lock(config, ws, actor, opts.name, force=opts.force)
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
    active = locks.list_locks(config, ws, strict=True)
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
    # Whoever has asked for that one alone has got nothing.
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
        print(f"migrations ({ws.name}): no folder of migrations here")
    return code


def _print_settings_warning(result: Mapping[str, Any]) -> None:
    if notice := result.get("settings_warning"):
        print(f"  [warning] {notice}")


def _print_closed(action: str, res: Mapping[str, Any]) -> None:
    """An item that was closed, and what the close is worth."""
    rel = res["released"]
    tr = f", transition={res['transitioned_to']}" if res.get("transitioned_to") else ""
    # What the close is worth: certified, verified
    # with the first part it lacks, or closed without verification, with what was not.
    lacks: list[str] = []
    if res.get("unverified_close"):
        cert_s = " [CLOSED-UNVERIFIED]"
        lacks = list(cast(list[str], res["reasons"]))
    elif res.get("certified"):
        cert_s = " [CERTIFIED]"
        stated = cast(dict[str, Any], res["decision"]["certification"])
        lacks = [*stated["reasons"]]
    else:
        dec = cast(dict[str, Any], res.get("decision") or {})
        stated = cast(dict[str, Any], dec.get("certification") or {})
        lacks = list(cast(list[str], stated.get("reasons", [])))
        first = lacks[0].split(":", 1)[0] if lacks else "not_stated"
        cert_s = f" [VERIFIED, not certified: {first}]"
    print(
        f"work {action} ({res['work_id']}): OK{cert_s}{tr} evaluator_identity_source={res['evaluator_identity_source']} "
        f"[released: claims={rel['radar_claims']}, locks={rel['locks']}, migrations={rel['migrations']}]"
    )
    for issue in res.get("decision", {}).get("parity", {}).get("warnings", []):
        if issue["code"] in {"parity_item_unchanged", "parity_work_elsewhere"}:
            print(f"  [warning] {issue['code']}: {issue['message']}")
    _print_settings_warning(res)
    if res.get("ticket_delivery"):
        print(f"  {res['ticket_delivery']}")
    judged_at = res.get("decision", {}).get("judged_at", "")
    for reason in dict.fromkeys([judged_at, *lacks] if judged_at else lacks):
        print(f"  - {reason}")
    for issue in res.get("decision", {}).get("parity", {}).get("warnings", []):
        if issue["code"] in {
            "parity_source_retained",
            "parity_item_changed_since",
        }:
            print(f"  [warning] {parity.describe(issue, full=True)}")


# What a close is worth, as `work done` prints it.
_CLOSE_STATES = (
    " The close prints CERTIFIED (every required criterion rests on machine evidence,"
    " an independent evaluator passed the item's files on that tree), VERIFIED with the"
    " part it lacks, or CLOSED-UNVERIFIED."
)


def _defaults_without_workspace(project: str, command: str) -> str:
    """What `work config` and `work start` both say about create defaults that no create uses.

    One sentence with the command to run for that project. It holds none of the defaults' values, so it can
    be pasted into a ticket or a hand-off.
    """
    return (
        f"The create defaults saved for {project} have no Colophon workspace on them, so no create uses "
        f"them. Save them again while signed in to Colophon (`colophon login`): {command}"
    )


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


# The work actions that act on a named item and take `--allow-cross-thread`.
_OVERRIDE_ACTIONS: Final = (
    "start",
    "verify",
    "submit",
    "done",
)


def _override_command(action: str, work_id: str) -> str:
    """The command that repeats a refused work action under the override: its action and its item only.

    The action is the one that was parsed, never a word found among what was typed: the value of an option
    can be the name of an action. Nothing else that was typed is repeated either. A command line can hold a
    person's address or private text, and a refusal is not the place to show it again.
    """
    if action not in _OVERRIDE_ACTIONS or not work_id:
        return ""
    named = f"--work {work_id}" if action == "start" else work_id
    return f"harness work {action} {named} --allow-cross-thread"


def _closed_item_ways(exc: HarnessError) -> tuple[str, list[tuple[str, str]]]:
    """What a person can do at a closed work item: the sentence, then each way on with its command.

    The commands carry the item's own ID and ticket key and nothing that was typed. Each is one that
    works for the item as it is: an item is started again from its ticket, so one whose ticket was never
    made is told how to give it the ticket first, and only an item with neither is told to start a new one.
    """
    work_id = str(exc.detail.get("work_id", ""))
    ticket = str(exc.detail.get("ticket", ""))
    ways: list[tuple[str, str]] = []
    if ticket:
        ways.append(
            (
                "To work on it again (this reopens it and makes you its owner)",
                f"harness work start --ticket {ticket}",
            )
        )
    elif exc.detail.get("pending_create"):
        ways += [
            (
                "Its ticket was never made. To work on it again, first give it the key of a ticket "
                "that exists",
                f"harness work start --work {work_id} --ticket KEY",
            ),
            (
                "then start from that ticket (this reopens it and makes you its owner)",
                "harness work start --ticket KEY",
            ),
        ]
    else:
        ways.append(
            (
                "It has no ticket to reopen it from. For more work, start a new item",
                'harness work start "TITLE"',
            )
        )
    return "This work item is closed, so the command did not run.", ways


def _print_proof(res: Mapping[str, Any]) -> None:
    """What a rejected review was given.

    These lines can name paths of this checkout. They are printed here and are in no
    reason, record or ticket: a decision carries them only for the command that asks
    with `on_screen` (`work.FOR_THE_SCREEN`).
    """
    decision = cast(dict[str, Any], res.get("decision") or {})
    held = cast(dict[str, dict[str, Any]], decision.get("rejected_reviews") or {})
    for review_id, row in held.items():
        given = ", ".join(row["given"]) or "paths it did not record"
        said = " ".join(row["summary"].split())
        print(
            f"    {review_id} was given {given}."
            f" Asked for by thread {row['asked_for_by'] or 'unknown'}."
            + (f" The reviewer: {said}" if said else "")
        )


def _close_there(
    opts: argparse.Namespace, work_id: str, main: Mapping[str, str]
) -> str:
    """The close that was asked for, from the folder that can judge the whole item.

    Work that is only here is named by its commit: `done` would judge what is checked
    out there. Every option that was given goes along.
    """
    sha = str(getattr(opts, "landed_sha", "")) or main.get("commit", "")
    options = {field.name for field in dataclasses.fields(work.Close)}
    typed: dict[str, Any] = {k: v for k, v in vars(opts).items() if k in options}
    typed |= {"landed_sha": sha, "work_id": work_id}
    return (
        f"{work.Close(**typed).command()} {shlex.quote('--workspace=' + main['path'])}"
    )


def _refusal_object(code: str, hint: str, **commands: object) -> str:
    """A refusal for `--json`: `ok`, `code` and `hint` whatever the action, and the way on as a
    command or commands where there is one to give."""
    return json.dumps({"ok": False, "code": code, "hint": hint, **commands}, indent=2)


@private_list.with_report
def run_work(scan: private_list.WorkspaceScan, argv: Sequence[str]) -> int:
    """`harness work`. A refusal because the item is another thread's, or is closed, says how to go on."""
    parsed: dict[str, Any] = {}

    def here[T](said: T) -> T:
        ws = cast(Path | None, parsed.get("workspace"))
        return said if ws is None else radar_cli.typed_here(said, ws, paths.resolve())

    try:
        return _run_work(scan, argv, parsed)
    except HarnessError as exc:
        # What is printed comes from what was parsed, never from scanning the typed words.
        action, as_json = str(parsed.get("action", "")), bool(parsed.get("json"))
        if exc.code == "work_item_closed":
            closed, ways = _closed_item_ways(exc)
            ways = [(how, here(run)) for how, run in ways]
            if as_json:
                said = " ".join([closed, *(f"{how}: `{run}`." for how, run in ways)])
                print(
                    _refusal_object(
                        exc.code, said, commands=[run for _how, run in ways]
                    )
                )
            else:
                print(closed)
                for how, run in ways:
                    print(f"  {how}:")
                    print(f"    {run}")
        elif exc.code == "work_item_thread_mismatch":
            command = here(
                _override_command(action, str(exc.detail.get("work_id", "")))
            )
            hint = (
                "This work item belongs to another thread. To act on it on purpose, "
                "run the same command with --allow-cross-thread."
            )
            if as_json:
                print(_refusal_object(exc.code, hint, command=command))
            else:
                print(hint)
                if command:
                    print(f"  {command}")
                    print("  Keep the other options of the command you ran.")
        elif exc.code == "work_item_not_found" and (
            told := _kept_around(parsed.get("workspace"))
        ):
            print(_refusal_object(exc.code, told) if as_json else told)
        elif isinstance(exc, work.LocalRefusal):
            # Its sentence can name paths of this checkout: it is printed, never recorded.
            told = here(exc.said)
            print(_refusal_object(exc.code, told) if as_json else told)
        raise


def _kept_around(ws: Path | None, owner: radar.Actor | None = None) -> str:
    """That open items about this workspace are kept for the folder around it, and how to go on with them there."""
    config = paths.resolve()
    folder, items = work.items_around(config, ws) if ws else (ws, [])
    if owner:
        items = [row for row in items if radar.owns_thread(owner, row["thread_id"])]
    if not folder or not items:
        return ""
    names = ", ".join(row["id"] for row in items[:5])
    more = f" and {len(items) - 5} more" if len(items) > 5 else ""
    run = radar_cli.typed_here("harness work status", folder, config)
    return f"Kept for {folder}: {names}{more}. Go on there: `{run}`"


def _say_unrecorded(res: dict[str, Any]) -> None:
    if not res["hand_in_recorded"]:
        print(
            "  The hand-in is not recorded: this session could not write the harness state."
        )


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


def _older_comments(
    status: colophon_tickets.ColophonStatus, ticket: str, cursor: str
) -> Iterator[dict[str, Any]]:
    from harness_guardd import mcp, ticket_reader
    from harness_tickets.contract import Problem

    try:
        policy = dict(
            tenant=status.workspace_subdomain, **mcp.selected(Path(status.binary))
        )
        with mcp.process(paths.resolve(), policy) as child:
            reader = ticket_reader.StdioReader(child, time.monotonic() + 12)
            if reader.who()["workspace"]["id"] != status.workspace_id:
                raise HarnessError("colophon_workspace_mismatch")
            while cursor:
                page = reader.page("comments", ticket, cursor)
                yield from page["comments"]
                cursor = page["next"]
    except Problem, KeyError, ValueError, OSError, TypeError:
        raise HarnessError("work_ticket_check_history") from None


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
        description="Unified work-item lifecycle backed by Colophon (with offline local cache & leak gating).",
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
        help="Show Colophon connectivity, local active work, and remote open issues.",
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
        nargs="?",
        default="",
        metavar="TICKET",
        help="Its number, such as EX-12, or a work item. Without one, the ticket of your own item.",
    )

    start_p = sub.add_parser(
        "start",
        parents=[sub_common],
        help="Create or bind a Colophon ticket and associate current thread/worktree/branch.",
    )
    start_p.add_argument("title", nargs="?", default="", help="Ticket summary/title.")
    start_p.add_argument(
        "--ticket",
        default="",
        help="Existing Colophon ticket key to bind (e.g. PROJ-42).",
    )
    start_p.add_argument("--type", dest="issue_type", default="")
    start_p.add_argument("--priority", default="")
    start_p.add_argument("--description", default="")
    start_p.add_argument(
        "--parent", default="", help="Parent issue key, for a type that requires one."
    )
    start_p.add_argument("--assignee", default="", help="Assignee: me or an email.")
    start_p.add_argument("--labels", action="append", help="Labels, comma-separated.")
    start_p.add_argument(
        "--field",
        action="append",
        metavar="ID=VALUE",
        help="A custom field the issue type requires (repeatable).",
    )
    start_p.add_argument(
        "--work",
        dest="resume_work",
        default="",
        metavar="WORK_ID",
        help="Change the pending create of this work item instead of starting a new one; "
        "with --ticket, bind it to a ticket that already exists.",
    )
    start_p.add_argument(
        "--new-ticket",
        action="store_true",
        help="With --work: confirm a new create under a new key, for a create Colophon may have forgotten.",
    )
    start_p.add_argument(
        "--allow-cross-thread",
        action="store_true",
        help="With --work: change a work item that another thread owns, on purpose.",
    )
    start_p.add_argument(
        "--take-over",
        action="store_true",
        help="With --ticket: go on, although the ticket is done, or another item or thread has it. That work is given up.",
    )
    start_p.add_argument(
        "--files", action="append", help="Target paths to claim in Radar."
    )
    start_p.add_argument(
        "--offline",
        action="store_true",
        help="Create locally without contacting Colophon.",
    )

    ver_p = sub.add_parser(
        "verify",
        parents=[sub_common],
        help="Run Tree-SHA verified checks and link the receipt to the active work item.",
    )
    ver_p.add_argument("work_id", nargs="?", default="")
    ver_p.add_argument("--files", action="append", help="Paths to verify.")
    ver_p.add_argument("--no-tests", action="store_true")
    ver_p.add_argument("--no-cache", action="store_true")
    ver_p.add_argument("--fix", action="store_true")
    ver_p.add_argument(
        "--allow-cross-thread",
        action="store_true",
        help="Verify a named work item that another thread owns, on purpose.",
    )

    subm_p = sub.add_parser(
        "submit",
        parents=[sub_common],
        help="Run pre-landing check with receipt reuse and post leak-screened receipt/review ref to Colophon.",
    )
    subm_p.add_argument("work_id", nargs="?", default="")
    subm_p.add_argument("--files", action="append")
    subm_p.add_argument("--review-ref", default="")
    subm_p.add_argument(
        "--reviewer-provider",
        default="",
        help="Rejected on author submit (self_review_rejected): independent reviewer must record verdicts via `harness consult --record-verdict`.",
    )
    subm_p.add_argument(
        "--reviewer-model",
        default="",
        help="Rejected on author submit (self_review_rejected): independent reviewer must record verdicts via `harness consult --record-verdict`.",
    )
    subm_p.add_argument("--note", default="")
    subm_p.add_argument("--strict", action="store_true")
    subm_p.add_argument("--require-evaluator", action="store_true")
    subm_p.add_argument("--allow-cross-thread", action="store_true")
    subm_p.add_argument("--no-comment", action="store_true")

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

    ho_p = sub.add_parser(
        "handoff",
        parents=[sub_common],
        help="Build a leak-screened compact handoff packet for fresh-session / post-compaction continuation.",
    )
    ho_p.add_argument("work_id", nargs="?", default="")
    ho_p.add_argument(
        "--files", action="append", help="Optional explicit target files."
    )

    mode = ho_p.add_mutually_exclusive_group()
    mode.add_argument(
        "--lead",
        action="store_true",
        help="Save a screened workspace packet in harness state.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Check transfer safety only (0 safe, 3 unsafe).",
    )
    ho_p.add_argument(
        "--in-flight",
        action="append",
        default=[],
        metavar="THREAD_ID",
        help="Account for a peer holding claims or open work (repeatable).",
    )
    ho_p.add_argument(
        "--draft",
        action="store_true",
        help="Save an explicitly unprepared lead draft even if local checks fail.",
    )
    ho_p.add_argument(
        "--carry",
        action="append",
        default=[],
        metavar="WORK_ID",
        help="Carry an open work ID (repeatable).",
    )
    ho_p.add_argument(
        "--notes",
        choices=["-"],
        help="Read decisions, in_flight, unverified and next_action as a JSON object on stdin.",
    )
    done_p = sub.add_parser(
        "done",
        parents=[sub_common],
        help="Close the item, by a commit with --sha, and release its claims, locks and migration numbers."
        + _CLOSE_STATES,
    )
    done_p.add_argument("work_id", nargs="?", default="")
    done_p.add_argument(
        "--sha",
        dest="landed_sha",
        default="",
        help="Close it by this commit: its ID, full or short. A branch or tag name is refused.",
    )
    done_p.add_argument(
        "--repo",
        dest="landed_repo",
        default=None,
        help="With --sha: the repository it landed in, where several of the item's have that commit.",
    )
    done_p.add_argument("--transition", default="")
    done_p.add_argument("--note", default="")
    done_p.add_argument("--keep-resources", action="store_true")
    done_p.add_argument("--require-evaluator", action="store_true")
    done_p.add_argument(
        "--unverified-close",
        action="store_true",
        help="Explicitly close without certification (marks status=closed_unverified, certified=0; requires --reason).",
    )
    done_p.add_argument("--reason", dest="unverified_reason", default="")
    done_p.add_argument("--allow-cross-thread", action="store_true")

    sync = sub.add_parser(
        "sync",
        parents=[sub_common],
        help="Flush offline-queued Colophon items/comments and refresh remote ticket statuses.",
    )

    sync.add_argument(
        "--settle",
        metavar="REF",
        help="Stop retrying one checked close without sending it.",
    )
    sync.add_argument("--note", help="Record why that close needs no more retries.")
    sync.add_argument(
        "--allow-cross-thread",
        action="store_true",
        help="Settle another thread's close and record the override.",
    )

    cfg_p = sub.add_parser(
        "config",
        parents=[sub_common],
        help="View or save workspace work settings (project key, default landing transition).",
    )
    cfg_p.add_argument("--land-transition", default=None)
    cfg_p.add_argument("--default-type", default="")
    cfg_p.add_argument("--default-parent", default="")
    cfg_p.add_argument("--default-assignee", default="")
    cfg_p.add_argument("--default-labels", action="append")
    cfg_p.add_argument(
        "--default-field",
        action="append",
        metavar="ID=VALUE",
        help="A custom field every create in the project carries unless a flag says otherwise (repeatable).",
    )
    cfg_p.add_argument(
        "--clear-defaults",
        action="store_true",
        help="Remove the project's saved create defaults before applying any given here.",
    )
    cfg_p.add_argument(
        "--drop-store-rules",
        action="store_true",
        help="Before going back to an older version: take out of this workspace's stores the rules that hold older builds to today's order and closes. Takes no other setting.",
    )

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    if opts.action == "place":
        return place_cli.run(opts, ws, as_json)
    project_key = str(getattr(opts, "sub_project", "") or opts.project or "")
    if opts.action == "add":
        return pieces_cli.run(opts, ws, project_key, scan.ruleset(ws), as_json)
    actor = radar.current_actor()
    action = opts.action or "status"
    parsed.update(action=action, json=as_json, workspace=ws)
    if ticket := _ticket_to_show(config, ws, actor, opts):
        text = _ticket_call(
            action,
            as_json,
            scan.ruleset(ws),
            partial(colophon_tickets.issue_text, ticket, as_json=as_json),
        )
        print(text.rstrip("\n"))
        return 0
    # Before anything of these commands' own can end them.
    if action in ("start", "submit", "done", "sync"):
        work.acting(config, ws)
    if action in ("submit", "done"):
        workspace_policy.validate(
            ws, purpose="inspect" if action == "submit" else "environment"
        )
    if action in ("start", "submit", "done"):
        # In doubt another folder may count as the workspace: an item started there is not found again later.
        workspace_policy.settled(ws)
    ruleset = (
        scan.ruleset(ws)
        if action
        in (
            "start",
            "submit",
            "done",
            "sync",
            "handoff",
            "status",
            "list",
            "config",
        )
        else None
    )

    if action == "config" and opts.drop_store_rules:
        others = (
            opts.land_transition is not None,
            opts.default_type,
            opts.default_parent,
            opts.default_assignee,
            opts.default_labels,
            opts.default_field,
            opts.clear_defaults,
            project_key,
        )
        if any(others):
            cli.error("--drop-store-rules takes no other setting.")
        dropped = work.drop_store_rules(config, ws)
        if as_json:
            print(json.dumps({"workspace": str(ws), "dropped": dropped}, indent=2))
        else:
            print(f"work config ({ws.name}): dropped {', '.join(dropped) or 'none'}")
            print("  The next command of this version that writes puts them in again.")
        return 0

    if action == "config":
        defaults = colophon_tickets.create_fields(
            issue_type=opts.default_type,
            parent=opts.default_parent,
            assignee=opts.default_assignee,
            labels=_split_csv(opts.default_labels),
            fields=colophon_tickets.parse_field_pairs(opts.default_field or ()),
        )
        saved = work.configure(
            config,
            ws,
            project_key=project_key if project_key else None,
            land_transition=opts.land_transition,
            create_defaults=(
                defaults if defaults != colophon_tickets.CreateFields() else None
            ),
            clear_create_defaults=opts.clear_defaults,
            ruleset=ruleset,
        )
        if as_json:
            print(json.dumps({"workspace": str(ws), "settings": saved}, indent=2))
        else:
            print(f"work config ({ws.name}): {saved or '(defaults)'}")
            for name, there in cast(
                dict[str, str], saved.get(work.DEFAULTS_MOVED) or {}
            ).items():
                print(
                    f"  The create defaults of {name} are now saved for Colophon workspace {there} "
                    "and are used for creates there."
                )
            for name, command in cast(
                dict[str, str], saved.get(work.DEFAULTS_NOT_USED) or {}
            ).items():
                print(f"  ! {_defaults_without_workspace(name, command)}")
        return 0

    if action == "start" and opts.take_over and not opts.ticket:
        cli.error("--take-over goes with --ticket KEY.")

    if action == "start" and opts.resume_work:
        not_taken = [
            name
            for name, given in (
                ("a title", opts.title),
                ("--files", opts.files),
                ("--offline", opts.offline),
            )
            if given
        ]
        if not_taken:
            cli.error(
                f"--work changes a pending create and does not take {' or '.join(not_taken)}. It takes "
                "--type, --priority, --parent, --assignee, --labels, --field, --description, --ticket, "
                "--new-ticket and --allow-cross-thread, and --project for an item saved without one."
            )
        res = _ticket_call(
            action,
            as_json,
            ruleset,
            lambda: work.complete_pending_create(
                config,
                ws,
                actor,
                work_id=opts.resume_work,
                issue_type=opts.issue_type,
                priority=opts.priority,
                parent=opts.parent,
                assignee=opts.assignee,
                labels=_split_csv(opts.labels),
                fields=colophon_tickets.parse_field_pairs(opts.field or ()),
                description=opts.description,
                project_key=project_key,
                ticket_key=opts.ticket,
                new_ticket=opts.new_ticket,
                take_over=opts.take_over,
                allow_cross_thread=opts.allow_cross_thread,
                ruleset=ruleset,
            ),
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            it = res["item"]
            did = {
                "bound": f"bound to {res['ticket']}",
                "new_key": "will be sent as a new create under a new key",
                "updated": "pending create updated; its key is unchanged",
            }[res["action"]]
            print(f"work start ({it['id']}): {did}")
            if res.get("warning"):
                print(f"  note: {res['warning']}")
            if res.get("next"):
                print(f"  next: {res['next']}")
        return 0

    if action == "start":
        if opts.new_ticket or opts.allow_cross_thread:
            cli.error("--new-ticket and --allow-cross-thread go with --work WORK_ID.")
        res = _ticket_call(
            action,
            as_json,
            ruleset,
            lambda: work.start_work(
                config,
                ws,
                actor,
                title=opts.title,
                ticket_key=opts.ticket,
                project_key=project_key,
                raw_files=_split_csv(opts.files),
                issue_type=opts.issue_type,
                priority=opts.priority,
                description=opts.description,
                parent=opts.parent,
                assignee=opts.assignee,
                labels=_split_csv(opts.labels),
                fields=colophon_tickets.parse_field_pairs(opts.field or ()),
                offline=opts.offline,
                take_over=opts.take_over,
                ruleset=ruleset,
            ),
        )
        if res.get("not_started"):
            # Nothing was written, so this does not say that work was started.
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(f"work start ({res['item']['id']}): {res['warning']}")
            if res["ok"]:
                return 0
            print("error code=work_item_taken_over", file=sys.stderr)
            return 1
        failure = cast(dict[str, Any] | None, res.get("create_failure"))
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            it = res["item"]
            sync_tag = "synced" if it["synced"] else "local/pending-sync"
            print(
                f"Started work {it['id']} [{sync_tag}] on {it['checkout']} ({it['branch'] or 'no-branch'}): {it['title']}"
            )
            if res.get("warning"):
                print(f"  note: {res['warning']}")
            passed_over = cast(dict[str, str], res.get("defaults_not_applied") or {})
            if passed_over.get("reason") == "saved_without_workspace":
                print(
                    "  note: "
                    + _defaults_without_workspace(
                        passed_over["project"], passed_over["command"]
                    )
                )
            elif passed_over:
                print(
                    f"  note: The create defaults saved for {passed_over['project']} were not applied: "
                    "they belong to another Colophon workspace than the one this create goes to."
                )
            checked = cast(dict[str, str], res.get("field_check") or {})
            if checked.get("state") == "skipped":
                print(
                    f"  note: required fields were not checked before the create ({checked['reason']})."
                )
            if failure is not None:
                print(f"  ! Colophon refused the create ({failure['code']})")
                print(f"    reason: {failure['reason'] or '(Colophon gave none)'}")
                for hint in cast(list[str], failure["hints"]):
                    print(f"    {hint}")
            _print_ticket_warnings(res)
            for col in res.get("radar_collisions", []):
                print(f"  ! radar collision: {col['path']} held by {col['thread_id']}")
        if failure is not None:
            # The same value-free line and exit status a refused create always had; the item is saved above.
            print(f"error code={failure['code']}", file=sys.stderr)
            return 1
        return 3 if res.get("radar_collisions") else 0

    if action == "verify":
        res = work.verify_work(
            config,
            ws,
            actor,
            work_id=opts.work_id,
            raw_paths=_split_csv(opts.files),
            run_tests=not opts.no_tests,
            fix_format=opts.fix,
            use_cache=not opts.no_cache,
            allow_cross_thread=opts.allow_cross_thread,
        )
        watchdog.command_result(config, ws, actor, "work " + action, res)
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            v = res["verify"]
            tag = "OK" if res["ok"] else "FAILED"
            cache_s = " [cached]" if v.get("cached") else ""
            print(
                f"work verify ({res['work_id'] or ws.name}): {tag}{cache_s} "
                f"receipt={v.get('receipt_id')} ({v['duration_ms']}ms)"
            )
            for fw in cast(list[str], v.get("flaky_warnings", [])):
                print(f"  [FLAKY] {fw}")
            proof = v.get("verification_proof")
            if res["ok"] and proof and proof["grade"] is None:
                radar_cli.print_unproved(proof)
            if not res["work_id"] and (told := _kept_around(ws, actor)):
                print(f"  For no work item. {told}")
        return 0 if res["ok"] else 3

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

    if action == "handoff":
        from harness_core import handoff

        from . import skills as authoring

        if (opts.lead or opts.check) and (opts.work_id or opts.files or project_key):
            cli.error(
                "Workspace handoffs cannot select one work item, project or file."
            )
        if not (opts.lead or opts.check) and (opts.in_flight or opts.carry):
            cli.error("--in-flight and --carry require --lead or --check.")
        if (opts.notes or opts.draft) and not opts.lead:
            cli.error("--notes and --draft require --lead.")
        source = None
        if opts.lead:
            try:
                source = authoring.checkout(None)
            except HarnessError as exc:
                if exc.code != "skill_checkout_missing":
                    raise
                # A non-managed installation has no comparable source revision.
                source = None
        try:
            ho = context_pack.build_work_handoff(
                config,
                ws,
                actor,
                work_id=opts.work_id,
                raw_targets=_split_csv(opts.files),
                ruleset=ruleset,
                mode="lead" if opts.lead else "check" if opts.check else "work",
                draft=opts.draft,
                in_flight=opts.in_flight,
                carry=opts.carry,
                notes=handoff.parse_notes(sys.stdin.read()) if opts.notes else None,
                source=source,
            )
        except HarnessError as exc:
            if exc.code not in ("handoff_invalid_selection", "handoff_invalid_notes"):
                raise
            cli.error(exc.code)
        if opts.check:
            if as_json:
                print(json.dumps(ho))
            else:
                print(handoff.describe_verdict(ho))
            return 0 if ho["safe"] else 3
        if opts.lead and ho["ok"]:
            target = handoff.save_packet(config, ws, ho)
            ho["saved_path"] = str(target.relative_to(config.state))
            watchdog.record_packet(config, ws, actor, ho)
        if as_json:
            print(json.dumps(ho, indent=2))
        elif not ho["ok"] and ho.get("safe_point"):
            print(handoff.describe_verdict(ho["safe_point"]))
        elif not ho["ok"]:
            print("Handoff withheld by leak screening.", file=sys.stderr)
        else:
            if opts.lead:
                print(f"Saved in harness state at {ho['saved_path']}")
                with contextlib.suppress(HarnessError):
                    machine, thread = desk.me()
                    print(f"What agents say to you comes to the next lead once they run: `harness desk take-over {thread} --at {machine}`")  # fmt: skip
            print(ho["markdown"])
        return 0 if ho["ok"] else 3

    if action == "submit":
        res = _ticket_call(
            action,
            as_json,
            ruleset,
            lambda: work.submit_work(
                config,
                ws,
                actor,
                work_id=opts.work_id,
                raw_paths=_split_csv(opts.files),
                review_ref=opts.review_ref,
                reviewer_provider=opts.reviewer_provider,
                reviewer_model=opts.reviewer_model,
                note=opts.note,
                strict=opts.strict,
                require_evaluator=opts.require_evaluator,
                allow_cross_thread=opts.allow_cross_thread,
                publish_comment=not opts.no_comment,
                ruleset=ruleset,
            ),
        )
        if not opts.strict or res["ok"]:
            watchdog.command_result(config, ws, actor, "work " + action, res)
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if res["ok"]:
                posted = (
                    "comment posted"
                    if res.get("comment_posted")
                    else ("queued for sync" if res.get("queued_sync") else "local")
                )
                print(f"work submit ({res['work_id']}): OK ({posted})")
                _say_unrecorded(res)
                for line in ("deployment_pending", "not_judged_here"):
                    if res.get(line):
                        print(f"  - {res[line]}")
                if opts.strict:
                    radar_cli.print_strict_evidence(res["land_check"])
                if res.get("same_provider_review_warning"):
                    print(f"  [warning] {res['same_provider_review_warning']}")
                if res.get("high_risk_paths") and not (
                    res.get("review_receipt")
                    and res["review_receipt"].get("cross_provider")
                ):
                    ct = cast(dict[str, Any] | None, res.get("consult_target"))
                    if ct:
                        print(
                            f"  [consult] High-risk paths touched. Run harness consult ({ct['reviewer_provider']}/{ct['reviewer_model']})."
                        )
                    else:
                        print(
                            "  [consult] No target suggested. Check --author-provider and review.allowed_models."
                        )
            else:
                print(f"work submit ({res['work_id']}): BLOCKED")
                _say_unrecorded(res)
                radar_cli.print_strict_evidence(res["land_check"])
                for fail in [
                    f
                    for f in res["land_check"].get("actionable_failures", [])
                    if not f["rule"].startswith("strict.")
                ][:8]:
                    print(
                        f"  [{fail['rule']}] {fail['path']}:{fail['line']} — {fail['message']}\n"
                        f"    fix: {fail['fix']}"
                    )
                cd = cast(dict[str, Any] | None, res.get("decision"))
                if cd is not None:
                    for reason in cast(list[str], cd.get("reasons", [])):
                        print(f"  [proof] {reason}")
            _print_settings_warning(res)
        return 0 if res["ok"] else 3

    if action == "done":
        kwargs: dict[str, Any] = {
            "work_id": opts.work_id,
            "landed_sha": opts.landed_sha,
            "landed_repo": opts.landed_repo,
            "note": opts.note,
            "transition": opts.transition,
            "release_resources": not opts.keep_resources,
            "require_evaluator": opts.require_evaluator,
            "unverified_close": opts.unverified_close,
            "unverified_reason": opts.unverified_reason,
            "allow_cross_thread": opts.allow_cross_thread,
            # This command prints the decision to the person who ran it, below.
            "on_screen": True,
            "older": _older_comments,
            "ruleset": ruleset,
        }
        # Before anything is closed. It stops nobody, and whoever closes it decides.
        donts = desk.donts(config.state, actor.thread_id, ws)
        for told in donts if not as_json else ():
            print(f"  [don't] {told}", flush=True)
        res = _ticket_call(
            action,
            as_json,
            ruleset,
            lambda: work.done_work(config, ws, actor, **kwargs),
        )
        res["donts"] = donts
        watchdog.command_result(config, ws, actor, "work " + action, res)
        decided = cast(dict[str, Any], res.get("decision") or {})
        main = cast(dict[str, str], decided.get("main_folder") or {})
        if main:
            res["next_command"] = _close_there(opts, str(res["work_id"]), main)
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if not res.get("ok", True):
                print(f"work {action} ({res.get('work_id', '')}): BLOCKED")
                blk_reasons = list(cast(list[str], res.get("reasons", [])))
                if not blk_reasons:
                    dec = cast(dict[str, Any], res.get("decision") or {})
                    blk_reasons = list(cast(list[str], dec.get("reasons", [])))
                for reason in blk_reasons:
                    print(f"  - {reason}")
                if main:
                    print(f"    Run: `{res['next_command']}`.")
                    if "uncommitted" in main:
                        print(
                            f"    Work in {main['uncommitted']} here is in no commit, and"
                            " that close does not see it. Commit it first."
                        )
                _print_settings_warning(res)
                _print_proof(res)
            else:
                _print_closed(action, res)
                _print_proof(res)
                _print_ticket_warnings(res)
        return 0 if res.get("ok", True) else 3

    if action == "sync":
        res = work.sync_work(
            config,
            ws,
            actor,
            project_key=project_key,
            ruleset=ruleset,
            older=_older_comments,
            settle=opts.settle,
            allow_cross_thread=opts.allow_cross_thread,
            note=opts.note,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        elif res.get("settled"):
            print(f"Stopped retries for {res['settled']}. Nothing sent.")
        else:
            if not res.get("connected"):
                print(f"work sync: OFFLINE ({res.get('reason')})")
            else:
                print(
                    f"work sync: {'OK' if res['ok'] else 'PARTIAL'} "
                    f"(synced={res['synced_items']}, refreshed={res['refreshed']})"
                )
                details = cast(list[dict[str, Any]], res.get("error_details") or [])
                for idx, err in enumerate(res.get("errors", [])):
                    print(f"  ! {err}")
                    detail = details[idx] if idx < len(details) else {}
                    if detail.get("reason"):
                        print(f"    reason: {detail['reason']}")
                    for hint in cast(list[str], detail.get("hints") or []):
                        print(f"    {hint}")
                _print_ticket_warnings(res)
        return 0 if res["ok"] else 3

    # status / list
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
            print(f"  Active local work ({len(local_items)}):")
            for it in local_items[:10]:
                sync_s = "" if it["synced"] else " [pending-sync]"
                rcpt_s = (
                    f" rcpt={it['last_receipt_id']}" if it["last_receipt_id"] else ""
                )
                print(
                    f"    * {it['id']} [{it['status']}]{sync_s}{rcpt_s} ({it['branch'] or it['checkout']}) — {it['title']}"
                )
                if it.get("goes_on_with"):
                    print(f"      its ticket goes on with {it['goes_on_with']}")
            if any("kept_for" in it for it in local_items):
                print(f"  {_kept_around(ws)}")
        else:
            print("  Active local work: none")
        for notice in res.get("waiting_tickets", []):
            print(f"  {notice}")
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


def run_routes(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness routes",
        description="Zero-boot pure AST route, payload schema, and FE↔BE caller resolver (FastAPI/Starlette, Next.js App Router, Express/Hono; supports --ref).",
    )
    cli.add_argument(
        "query",
        nargs="?",
        default="",
        help="Optional substring filter matching path, handler, or file (same as --filter).",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument("--repo", default="", help="Sub-repository name or relative path.")
    cli.add_argument(
        "--ref",
        default="",
        help="Optional git ref/SHA to scan via batched git ls-tree + cat-file (no checkout switch).",
    )
    cli.add_argument(
        "--filter",
        dest="filter_text",
        default="",
        help="Filter routes by path, handler, file, or HTTP method substring.",
    )
    cli.add_argument(
        "--schema",
        action="store_true",
        help="Resolve Pydantic/dataclass/TypedDict/TypeScript request and response payload schemas (up to depth 3).",
    )
    cli.add_argument(
        "--check-callers",
        action="store_true",
        help="Verify frontend API call sites against mounted backend routes across repos in the workspace.",
    )
    cli.add_argument(
        "--base-ref",
        default="",
        help="Optional backend base ref for --check-callers to highlight routes removed since base-ref.",
    )
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)

    if opts.check_callers:
        drift = routes.check_route_callers(
            ws,
            backend_repo=opts.repo,
            ref=opts.ref,
            base_ref=opts.base_ref,
        )
        if opts.json:
            print(json.dumps(drift, indent=2))
        else:
            print(routes.format_caller_drift_text(drift))
        return 0 if drift["ok"] else 3

    flt = opts.filter_text or opts.query
    report = routes.scan_routes(
        ws,
        repo_rel=opts.repo,
        ref=opts.ref,
        filter_text=flt,
        include_schema=opts.schema,
    )
    if opts.json:
        print(json.dumps(report, indent=2))
    else:
        print(routes.format_routes_text(report))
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
        help="Optional target paths (default: the files of the item you name, or of your newest open item with --mode evaluate, else this thread's active Radar claims).",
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
        choices=("review", "second-opinion", "evaluate"),
        default="review",
        help="Consult mode (default: review; 'evaluate' reviews the item's own files, which is what `work done` counts).",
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
        "--work-id",
        default="",
        help="Optional work item ID that the review/evaluation is about.",
    )
    cli.add_argument(
        "--screenshots",
        action="append",
        help="Additional PNG screenshot path(s) to include in the multimodal review brief (repeatable or comma-separated).",
    )
    cli.add_argument(
        "--record-verdict",
        choices=("pass", "changes_requested"),
        default="",
        help="Record a cross-provider review outcome receipt instead of generating a new consult brief.",
    )
    cli.add_argument("--reviewer-provider", default="")
    cli.add_argument("--reviewer-model", default="")
    cli.add_argument("--author-thread", default="")
    cli.add_argument("--reviewer-thread", default="")
    cli.add_argument(
        "--reviewer-run-id",
        default="",
        help="Required with --dispatch-id: the ID of your own run (self-declared), not a thread ID.",
    )
    cli.add_argument("--dispatch-id", default="")
    cli.add_argument("--require-independent", action="store_true")
    cli.add_argument("--summary", default="")
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()

    workspace_policy.validate(ws)
    workspace_policy.settled(ws)
    if opts.record_verdict:
        if opts.since:
            print("`--from` is for a new brief. A verdict is of the files as they are.")
            return 2
        if not opts.reviewer_provider:
            print("Provide --reviewer-provider when using --record-verdict.")
            return 2
        rec = consult.record_review_outcome(
            config,
            ws,
            actor,
            raw_paths=opts.paths,
            author_provider=opts.author_provider,
            reviewer_provider=opts.reviewer_provider,
            reviewer_model=opts.reviewer_model,
            verdict=opts.record_verdict,
            summary=opts.summary,
            author_thread=opts.author_thread,
            reviewer_thread=opts.reviewer_thread,
            reviewer_run_id=opts.reviewer_run_id,
            dispatch_id=opts.dispatch_id,
            require_independent=opts.require_independent,
        )
        if opts.json:
            print(json.dumps(rec, indent=2))
        else:
            if rec["cross_provider"]:
                cross = "cross-provider"
            elif (
                rec["author_provider"]
                and rec["reviewer_provider"]
                and rec["author_provider"] != rec["reviewer_provider"]
            ):
                cross = "advisory/unassigned"
            else:
                cross = "SAME-PROVIDER"
            print(
                f"Recorded review {rec['review_id']} ({rec['verdict']}, {cross}: "
                f"author={rec['author_provider']} -> reviewer={rec['reviewer_provider']})"
            )
        return 0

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

    ruleset = scan.ruleset(ws)
    try:
        packet = consult.build_consult_packet(
            config,
            ws,
            actor,
            topic=opts.topic,
            context=extra_context,
            raw_paths=opts.paths,
            mode=opts.mode,
            author_provider=opts.author_provider,
            author_model=opts.author_model,
            prefer_provider=opts.prefer_provider,
            visual_receipt_id=opts.visual_receipt,
            work_id=opts.work_id,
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
                            "excluded_families": exc.detail,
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
        for_item = cast(dict[str, Any] | None, packet.get("item_evaluation"))
        if for_item and for_item["note"]:
            print(f"  [evaluation] {for_item['note']}")
        if packet["high_risk_paths"]:
            print(f"  High-risk paths: {', '.join(packet['high_risk_paths'][:6])}")
        if ctx.get("active_work"):
            aw = cast(dict[str, Any], ctx["active_work"])
            print(f"  Work context: {aw['id']} [{aw['status']}] — {aw['title']}")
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
        given += [opts.pictures_show_data_of, opts.every_picture_looked_at_by]
        if opts.due and any(given):
            pub_p.error(
                "--due stands alone. It looks at every subject of this project."
            )
        if not opts.due and not (opts.folder and opts.subject):
            pub_p.error("a walk needs FOLDER and --subject NAME")
        # The key of a walk comes from the vault. One of the shell's could belong to another workspace.
        os.environ.pop("COLOPHON_TOKEN", None)
    config = paths.resolve()
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
    workspace_policy.validate(ws, purpose="environment")
    repo_rel = str(getattr(opts, "sub_repo", "") or opts.repo or "")
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "routes":
        with workspace_policy.only_shows():
            impact = ui_proof.analyze_ui_impact(
                ws, opts.paths, repo_filter=repo_rel, ref=opts.ref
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
        res = ui_proof.attach_visual_proof(
            config,
            ws,
            actor,
            pictures=list(zip(opts.route, opts.image, strict=True)),
            spec_image_path=opts.spec_image,
            compare_image_path=opts.compare_image,
            base_url=opts.base_url,
            spec_url=opts.spec_url,
            viewport=opts.viewport,
            repo_filter=repo_rel,
            raw_paths=opts.paths,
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
        telemetry.record(
            config,
            ws,
            actor,
            "ui_visual_review",
            ok=(opts.verdict == "pass"),
            meta={
                "visual_id": updated["visual_id"],
                "verdict": opts.verdict,
                "author_provider": updated["author_provider"],
                "reviewer_provider": updated["reviewer_provider"],
                "cross_provider": updated["cross_provider"],
            },
        )
        if as_json:
            print(json.dumps(updated, indent=2))
        else:
            print(ui_proof.format_visual_receipt_text(updated))
        return 0 if opts.verdict == "pass" else 3

    if action == "publish":
        say = list[str]().append if as_json else partial(print, flush=True)
        # Up to its last word, so that a signal cuts off nothing that this says.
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
                        say=say,
                        stopping=stopping,
                    )
                )
            if as_json:
                print(json.dumps(done, indent=2), flush=True)
        return 0 if done["state"] in ("proven", "checked", "looked") else 3

    # status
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
