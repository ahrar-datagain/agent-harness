"""CLI commands for harness stats (telemetry scoreboard), harness eval, and harness task."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import shlex
import sqlite3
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
    land,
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
    tasks,
    telemetry,
    ui_proof,
    walks,
    watchdog,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError, render
from harness_core.stopping import listening

from . import leak as leak_cli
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
        description="Local telemetry scoreboard: whisper self-heal rate, verify-changed latency, land-check pass rate, and task throughput.",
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


def _format_task_line(t: dict[str, Any]) -> str:
    owner = f" @{t['owner_thread']}" if t["owner_thread"] else ""
    deps = (
        f" deps=[{','.join(cast(list[str], t['depends_on']))}]"
        if t["depends_on"]
        else ""
    )
    files_list = cast(list[str], t["files"])
    fhint = f" files={len(files_list)}" if files_list else ""
    ver = ""
    if t["last_verify_ok"] is True:
        ver = " [verified]"
    elif t["last_verify_ok"] is False:
        ver = " [verify-FAIL]"
    rounds = f" (r{t['rounds']})" if int(t["rounds"]) > 0 else ""
    return f"  [{t['status']}] {t['id']} [P{t['priority']}]{ver}{rounds}{owner}{deps}{fhint} — {t['title']}"


def run_task(argv: Sequence[str]) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--workspace",
        dest="sub_workspace",
        type=Path,
        default=None,
        help="Workspace root.",
    )
    common.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=False,
        help="Print JSON output.",
    )

    cli = argparse.ArgumentParser(
        prog="harness task",
        description="Lightweight structured task graph (dependencies, ready frontier, atomic claims, verify proof).",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    sub = cli.add_subparsers(dest="action")

    add_p = sub.add_parser(
        "add",
        parents=[common],
        help="Add a task with optional dependencies, files, and verify command.",
    )
    add_p.add_argument("title", help="Concise 1-line task title.")
    add_p.add_argument(
        "--id", help="Optional explicit task ID (slugged from title if omitted)."
    )
    add_p.add_argument(
        "--priority", type=int, default=2, choices=(0, 1, 2, 3), help="0=P0 .. 3=P3."
    )
    add_p.add_argument(
        "--depends",
        action="append",
        help="Dependency task ID(s), comma-separated or repeated.",
    )
    add_p.add_argument(
        "--files",
        action="append",
        help="Target file path(s), comma-separated or repeated.",
    )
    add_p.add_argument(
        "--verify",
        default="",
        help="Optional shell command run by `harness task verify`.",
    )
    add_p.add_argument(
        "--acceptance", default="", help="Concrete acceptance criterion."
    )

    sub.add_parser(
        "ready",
        parents=[common],
        help="Show open tasks with all dependencies satisfied.",
    )

    list_p = sub.add_parser("list", parents=[common], help="List tasks.")
    list_p.add_argument("--all", action="store_true", help="Include completed tasks.")
    list_p.add_argument("--status", choices=("open", "in_progress", "done", "blocked"))

    show_p = sub.add_parser("show", parents=[common], help="Show full task details.")
    show_p.add_argument("id")

    claim_p = sub.add_parser(
        "claim",
        parents=[common],
        help="Atomically claim an open ready task (and claim its files in Radar).",
    )
    claim_p.add_argument("id")
    claim_p.add_argument(
        "--no-radar", action="store_true", help="Skip auto-claiming files in Radar."
    )

    ver_p = sub.add_parser(
        "verify",
        parents=[common],
        help="Run verify-changed and verify_cmd for a task and record proof.",
    )
    ver_p.add_argument("id")
    ver_p.add_argument(
        "--no-tests", action="store_true", help="Skip mapped pytest runs."
    )

    done_p = sub.add_parser(
        "done",
        parents=[common],
        help="Mark a task done and print newly unblocked tasks.",
    )
    done_p.add_argument("id")
    done_p.add_argument("--note", default="", help="Short completion note.")
    done_p.add_argument(
        "--keep-claims", action="store_true", help="Keep Radar claims on task files."
    )

    reopen_p = sub.add_parser(
        "reopen",
        parents=[common],
        help="Reopen a task (increments rework rounds for telemetry).",
    )
    reopen_p.add_argument("id")
    reopen_p.add_argument("--reason", default="", help="Reason for reopening.")

    exp_p = sub.add_parser(
        "export", parents=[common], help="Export tasks to portable JSONL."
    )
    exp_p.add_argument(
        "--out",
        type=Path,
        help="Output file (default: <workspace>/.harness-tasks.jsonl).",
    )

    imp_p = sub.add_parser("import", parents=[common], help="Import tasks from JSONL.")
    imp_p.add_argument(
        "--file",
        type=Path,
        help="Input file (default: <workspace>/.harness-tasks.jsonl).",
    )

    opts = cli.parse_args(list(argv))
    opts.workspace = getattr(opts, "sub_workspace", None) or opts.workspace
    opts.json = bool(opts.json or getattr(opts, "sub_json", False))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    action = opts.action or "ready"

    if action == "add":
        item = tasks.add_task(
            config,
            ws,
            actor,
            title=opts.title,
            task_id=opts.id,
            priority=opts.priority,
            depends_on=_split_csv(opts.depends),
            raw_files=_split_csv(opts.files),
            verify_cmd=opts.verify,
            acceptance=opts.acceptance,
        )
        if opts.json:
            print(json.dumps(item, indent=2))
        else:
            print(f"Added task {item['id']} [P{item['priority']}]: {item['title']}")
        return 0

    if action == "ready":
        items = tasks.ready_tasks(config, ws, self_thread=actor.thread_id)
        if opts.json:
            print(json.dumps({"workspace": str(ws), "ready": items}, indent=2))
        else:
            if not items:
                print(f"No ready tasks in {ws.name}.")
            else:
                print(f"Ready tasks ({ws.name}, {len(items)}):")
                for it in items:
                    print(_format_task_line(it))
                    overlaps = cast(list[dict[str, Any]], it.get("radar_overlaps", []))
                    for ov in overlaps[:3]:
                        print(
                            f"    ! radar overlap: {ov['path']} held by {', '.join(ov['peers'])}"
                        )
        return 0

    if action == "list":
        items = tasks.list_tasks(config, ws, include_done=opts.all, status=opts.status)
        if opts.json:
            print(json.dumps({"workspace": str(ws), "tasks": items}, indent=2))
        else:
            if not items:
                print(f"No matching tasks in {ws.name}.")
            else:
                print(f"Tasks ({ws.name}, {len(items)}):")
                for it in items:
                    print(_format_task_line(it))
        return 0

    if action == "show":
        item = tasks.get_task(config, ws, opts.id)
        if item is None:
            print(f"Task not found: {opts.id}")
            return 2
        if opts.json:
            print(json.dumps(item, indent=2))
        else:
            print(_format_task_line(item))
            if item["acceptance"]:
                print(f"  acceptance: {item['acceptance']}")
            if item["files"]:
                print(f"  files:      {', '.join(cast(list[str], item['files']))}")
            if item["verify_cmd"]:
                print(f"  verify_cmd: {item['verify_cmd']}")
            if item["verify_summary"]:
                print(f"  verified:   {item['verify_summary']}")
            if item["note"]:
                print(f"  note:       {item['note']}")
        return 0

    if action == "claim":
        item = tasks.claim_task(
            config, ws, actor, opts.id, claim_radar=not opts.no_radar
        )
        if opts.json:
            print(json.dumps(item, indent=2))
        else:
            print(f"Claimed {item['id']} for {actor.thread_id}: {item['title']}")
            cols = cast(list[dict[str, Any]], item.get("radar_collisions", []))
            for c in cols:
                print(f"  ! radar collision: {c['path']} also held by {c['thread_id']}")
        return 3 if item.get("radar_collisions") else 0

    if action == "verify":
        res = tasks.verify_task(config, ws, actor, opts.id, run_tests=not opts.no_tests)
        if opts.json:
            print(json.dumps(res, indent=2))
        else:
            status = "OK" if res["ok"] else "FAILED"
            print(f"task verify ({opts.id}): {status} — {res['summary']}")
        return 0 if res["ok"] else 3

    if action == "done":
        item = tasks.done_task(
            config,
            ws,
            actor,
            opts.id,
            note=opts.note,
            release_radar=not opts.keep_claims,
        )
        if opts.json:
            print(json.dumps(item, indent=2))
        else:
            print(f"Done: {item['id']} — {item['title']}")
            unblocked = cast(list[dict[str, Any]], item.get("newly_unblocked", []))
            if unblocked:
                print("Newly unblocked:")
                for u in unblocked:
                    print(f"  -> {u['id']} [P{u['priority']}] — {u['title']}")
        return 0

    if action == "reopen":
        item = tasks.reopen_task(config, ws, actor, opts.id, reason=opts.reason)
        if opts.json:
            print(json.dumps(item, indent=2))
        else:
            print(f"Reopened {item['id']} (round {item['rounds']}): {item['title']}")
        return 0

    if action == "export":
        dest = opts.out or (ws / ".harness-tasks.jsonl")
        count = tasks.export_jsonl(config, ws, dest)
        if opts.json:
            print(json.dumps({"exported": count, "path": str(dest)}))
        else:
            print(f"Exported {count} task(s) to {dest}")
        return 0

    if action == "import":
        src = opts.file or (ws / ".harness-tasks.jsonl")
        count = tasks.import_jsonl(config, ws, src)
        if opts.json:
            print(json.dumps({"imported": count, "path": str(src)}))
        else:
            print(f"Imported {count} task(s) from {src}")
        return 0

    return 2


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
                    "Lead will serialize & re-chain cleanly at land time via 'harness land'."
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


def _applied(report: Mapping[str, Any]) -> str:
    """The first line of every landing that put its commit on the root checkout, now or before."""
    before = "ALREADY " if report.get("already_applied") else ""
    return (
        f"{before}APPLIED, do not re-apply: commit {report['landed_sha']} is on the root"
        f" checkout of {report['repo']}."
    )


def _print_settings_warning(result: Mapping[str, Any]) -> None:
    if notice := result.get("settings_warning"):
        print(f"  [warning] {notice}")


def _print_closed(action: str, res: Mapping[str, Any]) -> None:
    """An item that was closed, and what the close is worth."""
    rel = res["released"]
    tr = f", transition={res['transitioned_to']}" if res.get("transitioned_to") else ""
    # What the close is worth: certified, with what it says of a deployment, verified
    # with the first part it lacks, or closed without verification, with what was not.
    lacks: list[str] = []
    if res.get("unverified_close"):
        cert_s = " [CLOSED-UNVERIFIED]"
        lacks = list(cast(list[str], res["reasons"]))
    elif res.get("certified"):
        cert_s = " [CERTIFIED]"
        stated = cast(dict[str, Any], res["decision"]["certification"])
        lacks = [*stated["reasons"], work.deployment_said(stated)]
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


def _judged_elsewhere(
    typed: Sequence[str], opts: argparse.Namespace, report: Mapping[str, Any]
) -> list[str]:
    """The line for a refused landing whose item is judged in other repositories too: what they ask, and the way on."""
    decision = cast(dict[str, Any], report.get("completion_decision") or {})
    if decision.get("ok", True) or not decision.get("elsewhere"):
        return []
    there = cast(dict[str, str], decision["elsewhere"])
    # The same landing, without the item and without the option that needs one.
    alone: list[str] = ["harness", "land"]
    words = iter(typed)
    for word in words:
        if word == "--work":
            next(words, None)
        elif not word.startswith(("--work=", "--require-p")):
            alone.append(word)
    look = ["harness", "work", "context", "--work", str(decision["work_id"])]
    if opts.workspace:
        look += ["--workspace", str(opts.workspace)]
    return [
        f"item_judged_elsewhere: the close of {decision['work_id']} also judges"
        f" {' and '.join(there)}, which this landing does not change: "
        + "; ".join(f"{member}: {asked}" for member, asked in there.items())
        + f". To land this commit and leave the item open: `{shlex.join(alone)}`."
        f" To see what the item still needs: `{shlex.join(look)}`."
    ]


def _close_after_apply(
    config: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    opts: argparse.Namespace,
    report: Mapping[str, Any],
    ruleset: leak.Ruleset | None,
    repeat: str,
) -> dict[str, Any]:
    """Close the item by the commit that was just applied, or say why it is still open.

    This never raises. The commit is on the root checkout, and an error that left here
    would hide that. Whatever keeps the item open, the answer has the same three parts
    in `not_closed`: that the commit is applied, why the item is open, and the command
    that closes it (`next_command`) once that is settled. The item is read before it is
    called open: it can be closed already, before this landing or by this close, and
    there can be none of that name. `repeat` is the command for this very landing again.
    """
    asked = {
        "require_proof": opts.require_proof,
        "require_walkthrough": opts.require_walkthrough,
        "require_evaluator": opts.require_evaluator,
        "expected_environment": opts.expected_environment,
        "expected_frontend_sha": opts.expected_frontend_sha,
        "expected_backend_sha": opts.expected_backend_sha,
        "expected_deployment_id": opts.expected_deployment_id,
    }
    close = work.Close(
        "land",
        opts.work_id,
        landed_sha=report["landed_sha"],
        # Another repository of the item can have the same commit.
        landed_repo=report["repo"],
        allow_cross_thread=True,
        **asked,
    ).command()

    def not_closed(code: str, why: Sequence[str], then: str) -> dict[str, Any]:
        first, *more = why
        answer: dict[str, Any] = {
            "ok": False,
            "work_id": opts.work_id,
            "code": code,
            "not_closed": [
                _applied(report),
                f"Work {opts.work_id} is still open: {first}",
                *more,
                f"{then} `{close}`.",
            ],
            "next_command": close,
            "reasons": [f"work_not_closed: {code}"],
        }
        status = _item_status(config, ws, actor, opts.work_id)
        if status is None:
            look = ["harness", "work", "context", "--work", opts.work_id]
            look += ["--workspace", str(ws)]
            answer["status"] = "unknown"
            answer["not_closed"][1:] = [
                f"Whether work {opts.work_id} is closed is not known: {first} See it"
                f" with `{shlex.join(look)}`.",
                *more,
                f"If it is open, close it once that is settled: `{close}`.",
            ]
        elif not status:
            answer |= {"status": "missing", "next_command": ""}
            answer["not_closed"][1:] = [
                f"There is no work item {opts.work_id} in this workspace, so none was"
                " closed. Name the right one with --work and run the same landing again.",
                *([] if code == "work_item_not_found" else why),
            ]
        elif work.is_closed({"status": status}):
            # Closed before this landing, or by this close before it stopped.
            settled = code in ("work_item_closed", "parity_ahead")
            answer |= {"ok": settled, "status": status, "next_command": ""}
            answer["reasons"] = [] if settled else [f"close_stopped: {code}"]
            answer["not_closed"][1:] = [
                f"Work {opts.work_id} is closed ({status}).",
                *([] if settled else [f"The close of this landing stopped: {first}"]),
                *([] if settled else more),
            ]
        return answer

    judged = cast(dict[str, Any], report["completion_decision"] or {})
    if report["applied"] and judged:
        try:
            still_open = work.remember_integrated(
                config,
                ws,
                judged,
                repo=report["repo"],
                source=opts.source,
                commit=report["landed_sha"],
            )
            if not still_open and report["ok"] and report.get("root_ahead"):
                return not_closed(
                    "work_item_closed", ["the item was already closed."], "If open, run"
                )
        except Exception as exc:
            close = repeat
            return not_closed(
                exc.code if isinstance(exc, HarnessError) else "internal_error",
                [f"the applied commit could not be recorded: `{render(exc)}`."],
                "Check the item and repeat",
            )
    if not report["ok"]:
        # A direct close would not look at what is left here. The landing does, and closes.
        close = repeat
        return not_closed(
            "landing_not_finished",
            [f"the landing is not finished. {report['apply_error']}"],
            "When that is settled, close it:",
        )

    def has_left(why: str) -> dict[str, Any]:
        nonlocal close
        close = repeat
        return not_closed(
            "root_left_landing",
            [f"the root was read once more before the close. {why}"],
            "When the root holds it again, run",
        )

    if left := land.left_since(report):
        return has_left(left)
    stated = cast(dict[str, Any], judged.get("certification") or {})
    waits = [r for r in stated.get("reasons", ()) if r.startswith("deployment_pending")]
    if waits:
        stage = str(stated["basis"]["deployment"]["environment"])
        walk = ["harness", "ui", "walkthrough", "--work", opts.work_id]
        walk += ["--workspace", str(ws), "--env", stage, "--flow"]
        try:
            work.await_deployment(
                config,
                ws,
                actor,
                work_id=opts.work_id,
                landed_sha=report["landed_sha"],
                landed_repo=report["repo"],
                environment=stage,
            )
        except Exception as exc:
            return not_closed(
                exc.code if isinstance(exc, HarnessError) else "internal_error",
                [f"that it waits for a deployment was not recorded: `{render(exc)}`."],
                "The command that closes it once the deployment is shown:",
            )
        return not_closed(
            "deployment_pending",
            [
                waits[0].split(": ", 1)[1],
                "Push what landed and have it deployed. Then walk it there:"
                f" `{shlex.join(walk)} <flow.json>`.",
            ],
            "After that, close it:",
        )
    try:
        closed = work.land_work(
            config,
            ws,
            actor,
            work_id=opts.work_id,
            landed_sha=report["landed_sha"],
            landed_repo=report["repo"],
            allow_cross_thread=True,
            still=lambda: land.left_since(report, waiting=True),
            older=_older_comments,
            ruleset=ruleset,
            **asked,
        )
    except colophon_tickets.TicketCallError as exc:
        why = _ticket_answer(exc, ruleset) or "It gave no reason."
        return not_closed(
            exc.code,
            [f"Colophon refused a call. {why}", *exc.hints],
            "When that is settled, close it:",
        )
    except Exception as exc:
        if isinstance(exc, work.LocalRefusal) and exc.code == "root_left_landing":
            return has_left(exc.said)
        return not_closed(
            exc.code if isinstance(exc, HarnessError) else "internal_error",
            [
                exc.said
                if isinstance(exc, work.LocalRefusal)
                else f"the close stopped with `{render(exc)}`."
            ],
            "The command that closes it by this commit:",
        )
    if closed["ok"]:
        return closed
    issues = closed["decision"].get("parity", {}).get("issues", [])
    ahead = next(
        (
            i
            for i in issues
            if i["code"] == "parity_ahead"
            and i["repo"] == report["repo"]
            and i["commit"] == report["landed_sha"]
        ),
        None,
    )
    if ahead:
        close = repeat
        return not_closed(
            "parity_ahead",
            [
                "landed here, not pushed yet.",
                f"As of the last fetch or push, {report['repo']} lacks {report['landed_sha']} on its remote line.",
                f"Root ahead by {report['root_ahead']} commit(s). Lead runs `{report['push_command']}`.",
                *(
                    f"{parity.describe(i, full=True).rstrip('.')}."
                    f" Run `{i['next_command']}`."
                    for i in issues
                    if i["code"] != "parity_ahead" or i["repo"] != report["repo"]
                ),
            ],
            "After the push, repeat",
        )
    refused = not_closed(
        "close_refused",
        ["the close refused it, for the reasons below."],
        "When they are settled, close it:",
    )
    return {**closed, **refused, "reasons": closed["reasons"]}


def _item_status(
    config: paths.HarnessPaths, ws: Path, actor: radar.Actor, work_id: str
) -> str | None:
    """The status an item has now. Empty where there is no such item, None where nobody can tell."""
    try:
        item = work.get_contract_spec(config, ws, actor, work_id=work_id)["item"]
    except HarnessError as exc:
        return "" if exc.code == "work_item_not_found" else None
    except sqlite3.Error, OSError:
        return None
    return str(item["status"])


def _print_after_apply(report: Mapping[str, Any]) -> None:
    """What the lead does next. The line before it, `_applied`, is on the screen already."""
    for line in report.get("work_update", {}).get("not_closed", [])[1:]:
        print(line)
    if report.get("work_closed"):
        print(f"Its work item is closed already ({report['work_closed']}).")
    if (
        report["push_command"]
        and report.get("work_update", {}).get("code") != "parity_ahead"
    ):
        print(
            f"Root ahead by {report['root_ahead']} commit(s). Lead runs {report['push_command']}"
        )


def _landing_command(
    ws: Path,
    opts: argparse.Namespace,
    source: str,
    repo: str,
) -> str:
    """The same landing again, for this very commit in this very repository.

    It is made of what was understood, never of the words that were typed: a name can
    mean another commit by the time that somebody pastes it.
    """
    words = ["harness", "land", source] if source else ["harness", "land"]
    # A child in a plain folder can have the name of that folder.
    root = (ws / ".git").exists() and repo == radar.repo_key(ws, ws)
    for option, value in (
        ("--ff-only", opts.ff_only),
        ("--apply", opts.apply),
        ("--keep", not opts.cleanup),
        ("--rechain-migrations", opts.rechain_migrations),
        ("--run-tests", opts.run_tests),
        ("--check-callers", opts.check_callers),
        ("--require-visual", opts.require_visual),
        ("--require-visual-review", opts.require_visual_review),
        ("--require-proof", opts.require_proof),
        ("--require-walkthrough", opts.require_walkthrough),
        ("--require-evaluator", opts.require_evaluator),
        ("--json", opts.json),
    ):
        words += [option] if value else []
    # One word each: a value can begin with a dash.
    for option, value in (
        ("--into", opts.into_ref),
        ("--work", opts.work_id),
        ("--env", opts.expected_environment),
        ("--expected-frontend-sha", opts.expected_frontend_sha),
        ("--expected-backend-sha", opts.expected_backend_sha),
        ("--expected-deployment-id", opts.expected_deployment_id),
        ("--repo", "." if root else repo),
        ("--workspace", str(ws)),
    ):
        words += [f"{option}={value}"] if value else []
    return shlex.join(words)


def _print_interrupted(
    ws: Path,
    opts: argparse.Namespace,
    said: bool,
    move: land.Move | None,
) -> None:
    """What an interrupted command left, and how to finish it.

    `move` is what it was about to do to the root. Without one it had not come that far.
    `said` is whether its first line is out.
    """
    left: dict[str, Any] = {"applied": False, "landed_sha": "", "root_moved": False}
    landing = move.landing if move else None
    later = ""
    repo = opts.repo or radar.repo_key(ws, ws)
    if move:
        repo = move.key
        left = land.interrupted(move)
        later = left.pop("later")
    source = (move.source if move else "") or opts.source
    again = _landing_command(ws, opts, source, repo)
    if opts.json:
        report = {"ok": False, "code": "interrupted", **left, "repo": repo}
        report |= {"work_id": opts.work_id} if opts.work_id else {}
        report |= {"later_commits": later} if later else {}
        print(json.dumps({**report, "next_command": again}), flush=True)
        return
    if landing and left["applied"] and not said:
        print(_applied({**left, "repo": repo}))
    if left["applied"] is None or left["root_moved"] is None:
        how = "Whether the commit is on the root checkout is not known."
        how += f" This command tells: `{again}`."
    elif landing and left["applied"]:
        how = "That was after the commit had come to the root."
        how += f" {later} This finishes the landing without them:" if later else ""
        how += "" if later else " This command finishes the landing:"
        how += f" `{again}`."
    elif left["root_moved"]:
        at = f"The root was moved from {left['root_before'][:12]} to {left['root_at'][:12]}"
        how = (
            f"{at}, its cached line. Nothing else was applied. This command says what is"
            f" left: `{again}`."
            if left["applied"]
            else f"{at} meanwhile, which does not hold what was about to be applied."
            " Look at it with checkout-audit first."
        )
    else:
        how = "This landing has applied nothing, and the root has not moved."
    print(f"Interrupted. {how}", flush=True)


def _print_finished(report: Mapping[str, Any]) -> None:
    """The item that a landing closed, and the source that it removed."""
    if (closed := report.get("work_update")) and "released" in closed and closed["ok"]:
        _print_closed("land", closed)
    cln = cast(dict[str, Any] | None, report.get("cleanup"))
    if cln is not None:
        rem_wt = len(cast(list[Any], cln.get("removed_worktrees", [])))
        del_br = len(cast(list[Any], cln.get("deleted_branches", [])))
        print(
            f"  Post-land cleanup: removed {rem_wt} merged worktree(s), deleted {del_br} merged branch(es)."
        )


@private_list.with_report
def run_land(scan: private_list.WorkspaceScan, argv: Sequence[str]) -> int:
    # Support `harness land check [paths...]` as a clean alias for `harness land-check`.
    args_list = list(argv)
    if args_list and args_list[0] == "check":
        return radar_cli.run_land_check(args_list[1:])

    cli = argparse.ArgumentParser(
        prog="harness land",
        description="Pre-landing check (`harness land check [paths]`) or deterministic Lead landing pipeline (`harness land <source>`).",
    )
    cli.add_argument(
        "source",
        nargs="?",
        default="",
        help="Source branch name, commit SHA, worktree directory path, or 'check' for path-scoped land-check.",
    )
    cli.add_argument(
        "--into",
        dest="into_ref",
        default="",
        help="Target ref (default: origin/qa -> origin/main -> HEAD).",
    )
    cli.add_argument(
        "--repo",
        default="",
        help="Sub-repository name or relative path (required where more than one can be meant).",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
    cli.add_argument(
        "--work",
        dest="work_id",
        default="",
        help="Optional work-item / Colophon ticket ID to mark landed after --apply succeeds.",
    )
    cli.add_argument(
        "--rechain-migrations",
        action="store_true",
        help="Re-chain stale Alembic down_revision onto target head when applying.",
    )
    cli.add_argument(
        "--run-tests",
        action="store_true",
        help="Run verify-changed tests in the source worktree (reuses fresh Tree-SHA receipt).",
    )
    cli.add_argument(
        "--apply",
        action="store_true",
        help="Cherry-pick commits onto current checkout after all gates pass (dry-run by default).",
    )
    cli.add_argument(
        "--ff-only",
        action="store_true",
        help="Fast-forward the clean root to the cached line without applying a source.",
    )
    disposal = cli.add_mutually_exclusive_group()
    disposal.add_argument(
        "--keep",
        dest="cleanup",
        action="store_false",
        help="Keep the source checkout and branch after apply.",
    )
    disposal.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="After --apply succeeds, safely prune the merged source worktree and merged branch (never deletes unmerged/protected branches).",
    )
    cli.add_argument(
        "--check-callers",
        action="store_true",
        help="Run cross-repo FE↔BE route caller drift check and warn on broken frontend call sites.",
    )
    cli.add_argument(
        "--require-visual",
        action="store_true",
        help="Block landing if modified UI files lack a fresh Tree-SHA Visual Proof Receipt covering affected bare default routes.",
    )
    cli.add_argument(
        "--require-visual-review",
        action="store_true",
        help="Also require a passing multimodal visual review verdict on the Visual Proof Receipt.",
    )
    cli.add_argument(
        "--require-proof",
        action="store_true",
        help="Require active work-item acceptance contract criteria to be satisfied before landing.",
    )
    cli.add_argument(
        "--require-walkthrough",
        action="store_true",
        help="Require a fresh sandboxed live QA walkthrough receipt with passing assertions.",
    )
    cli.add_argument(
        "--require-evaluator",
        action="store_true",
        help="Require independent cross-provider evaluator approval on the walkthrough receipt.",
    )
    cli.add_argument(
        "--env",
        dest="expected_environment",
        default="",
        help="Expected walkthrough environment label (e.g. qa, staging).",
    )
    cli.add_argument(
        "--expected-frontend-sha",
        default="",
        help="Expected deployed frontend revision SHA observed during walkthrough.",
    )
    cli.add_argument(
        "--expected-backend-sha",
        default="",
        help="Expected deployed backend revision SHA observed during walkthrough.",
    )
    cli.add_argument(
        "--expected-deployment-id",
        default="",
        help="Expected live deployment ID observed during walkthrough.",
    )
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )

    opts = cli.parse_args(args_list)
    config = paths.resolve()
    try:
        ws = parity.checked_workspace(
            opts.workspace or _resolve_ws(None, config), children=False
        )
    except parity.UnsafeCheckout as exc:
        refusal = land.unsafe_result(exc)
        print(json.dumps(refusal) if opts.json else refusal["apply_error"])
        return 3
    # A linked checkout means its workspace. It is not removed for whoever named it.
    here, ws = ws, radar.canonical_workspace(ws)
    # Before anything of this command's own can end it.
    if opts.apply and opts.work_id:
        work.acting(config, ws)
    # Invalid files are command errors. Deployment requirements are evaluated
    # by the landing decision for both renderers.
    try:
        workspace_policy.validate(ws)
    except HarnessError as exc:
        if opts.json:
            print(json.dumps({"ok": False, "code": exc.code, **exc.detail}))
        raise
    # Before anything lands. It stops nobody, and whoever lands decides.
    donts = desk.donts(config.state, radar.current_actor().thread_id, ws)
    if not opts.json:
        for told in donts:
            print(f"  [don't] {told}", flush=True)
    if opts.ff_only:
        if (
            not opts.apply
            or opts.source
            or any(
                x.split("=")[0]
                not in ("--ff-only", "--apply", "--repo", "--workspace", "--json")
                for x in args_list
                if x.startswith("--")
            )
        ):
            cli.error(
                "--ff-only requires --apply and accepts only --workspace, --repo and --json"
            )
        moves: list[land.Move] = []
        try:
            result = land.fast_forward(
                config, here, repo_rel=opts.repo, begun=moves.append
            )
            watchdog.command_result(config, ws, radar.current_actor(), "land", result)
        except KeyboardInterrupt:
            with contextlib.suppress(OSError):
                _print_interrupted(ws, opts, False, moves[-1] if moves else None)
            raise
        print(
            json.dumps({**result, "donts": donts})
            if opts.json
            else f"{result['repo']} {result['verdict']} {result['apply_error']}"
        )
        return 0 if result["ok"] else 3
    if not opts.source:
        cli.error("provide a source or --ff-only --apply")
    if not opts.apply and ("--keep" in args_list or "--cleanup" in args_list):
        cli.error("--keep and --cleanup require --apply")
    actor = radar.current_actor()
    moves: list[land.Move] = []
    # Read before anything is applied: afterwards it could only fail too late.
    ruleset = scan.ruleset(ws) if opts.apply and opts.work_id else None
    said = False
    try:
        report = land.land_branch(
            config,
            here,
            actor,
            opts.source,
            into_ref=opts.into_ref,
            repo_rel=opts.repo,
            rechain_migrations=opts.rechain_migrations,
            run_tests=opts.run_tests,
            apply=opts.apply,
            cleanup=opts.cleanup,
            check_callers=opts.check_callers,
            require_visual=opts.require_visual,
            require_visual_review=opts.require_visual_review,
            work_id=opts.work_id,
            require_proof=opts.require_proof,
            require_walkthrough=opts.require_walkthrough,
            require_evaluator=opts.require_evaluator,
            expected_environment=opts.expected_environment,
            expected_frontend_sha=opts.expected_frontend_sha,
            expected_backend_sha=opts.expected_backend_sha,
            expected_deployment_id=opts.expected_deployment_id,
            range_check=lambda repo, expr: leak_cli.range_hits(scan, repo, expr),
            begun=moves.append,
            older=_older_comments,
        )
        if elsewhere := _judged_elsewhere(args_list, opts, report):
            report["reasons"].extend(elsewhere)
        if len(only := report.get("repos", [])) == 1:
            report["next_command"] = _landing_command(ws, opts, opts.source, only[0])
        if (landed := report.get("landed_source")) and (now := report["source_now"]):
            report["next_command"] = _landing_command(ws, opts, landed, report["repo"])
            report["other_command"] = _landing_command(ws, opts, now, report["repo"])
        again = bool(report.get("already_applied"))
        if (report["applied"] or again) and not opts.json:
            # Said before anything else is tried: nothing that follows can take it back.
            print(_applied(report), flush=True)
            said = True
        if again and opts.work_id:
            # A second try leaves an item alone that is closed.
            status = _item_status(config, ws, actor, opts.work_id) or ""
            report["work_closed"] = status if work.is_closed({"status": status}) else ""
        if (
            (report["applied"] or again)
            and opts.work_id
            and not report.get("work_closed")
        ):
            source = moves[-1].source if moves else opts.source
            repeat = _landing_command(ws, opts, source, report["repo"])
            update = _close_after_apply(
                config, ws, actor, opts, report, ruleset, repeat
            )
            report["work_update"] = update
            report["ok"] = update["ok"]
            report["reasons"].extend(update["reasons"])
        if opts.apply:
            watchdog.command_result(config, ws, actor, "land", report)
    except KeyboardInterrupt:
        if opts.apply:
            # Who read this can be gone by the same key press.
            with contextlib.suppress(OSError):
                _print_interrupted(ws, opts, said, moves[-1] if moves else None)
        raise
    report = radar_cli.typed_here(report, ws, config)
    report["donts"] = donts
    if "source" not in report:
        if opts.json:
            print(json.dumps(report))
        elif again:
            _print_after_apply(report)
            print(f"land ({report['repo']}): {report['verdict']}")
            for reason in report["reasons"]:
                print(f"  - {reason}")
            for warn in report["warnings"]:
                print(f"  [warning] {warn}")
            _print_finished(report)
        else:
            print(f"{report['repo']} {report['verdict']} {report['apply_error']}")
            if report.get("other_command"):
                print(f"To finish that landing: `{report['next_command']}`.")
                print(f"To land what the name is now: `{report['other_command']}`.")
            elif report.get("next_command"):
                print(f"To land it there: `{report['next_command']}`.")
            if report["push_command"]:
                print(report["push_command"])
        return 0 if report["ok"] else 3
    if opts.json:
        print(json.dumps(report, indent=2))
    else:
        if report["applied"]:
            _print_after_apply(report)
        rcpt = cast(dict[str, Any] | None, report.get("receipt"))
        rcpt_s = f", receipt={rcpt['receipt_id']}" if rcpt else ""
        print(
            f"land ({report['repo']}): {report['verdict']} — {report['source']} ({report['source_sha']}) -> "
            f"{report['into_ref']} ({report['into_sha']}) [+{report['ahead']}/-{report['behind']} commits, "
            f"{len(report['changed_files'])} file(s){rcpt_s}]"
        )
        if not report.get("line_oid"):
            print(f"  Remote comparison unavailable ({report['line_source']}).")
        for reason in report["reasons"]:
            print(f"  - {reason}")
        for c in report["conflicts"][:10]:
            print(f"  [conflict] {c}")
        for h in report["leak_hits"][:10]:
            print(f"  [leak] {h['path']}:{h['line']}:{h['col']} ({h['pattern']})")
        for sf in report["sensor_findings"][:10]:
            print(
                f"  [{sf['rule']}] {sf['path']}:{sf['line']} — {sf['message']}\n"
                f"    fix: {sf['fix']}"
            )
        for rc in report["migrations"]["rechain_needed"]:
            print(
                f"  [rechain] {rc['path']} ({rc['revision']}): "
                f"down_revision '{rc['current_down']}' -> '{rc['target_down']}'"
            )
        for warn in report.get("warnings", []):
            print(f"  [warning] {warn}")
        if report["apply_error"]:
            print(f"  [apply-error] {report['apply_error']}")
        elif report["applied"]:
            print(
                f"  Applied {len(report['commits'])} commit(s); rechained={len(report['rechained'])}."
            )
            _print_finished(report)
        drift = cast(dict[str, Any] | None, report.get("caller_drift"))
        if drift is not None and not drift.get("ok", True):
            print(f"  {routes.format_caller_drift_text(drift)}")
    return 0 if report["ok"] else 3


# What a close is worth, as `work done` and `work land` print it.
_CLOSE_STATES = (
    " The close prints CERTIFIED (every required criterion rests on machine evidence,"
    " an independent evaluator passed the item's files on that tree and any required"
    " deployment was shown), VERIFIED with the part it lacks, or CLOSED-UNVERIFIED."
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


def _approver_refused(exc: HarnessError, as_json: bool) -> int:
    """A person reads the sentence. A script reads the tokens."""
    if "caller_was" not in exc.detail:
        raise exc
    hint = work.approver_remedy(exc)
    if as_json:
        print(json.dumps({"ok": False, "code": exc.code, **exc.detail, "hint": hint}))
    else:
        print(f"{exc}. {hint}")
    return 1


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


# The work actions that act on a named item and take `--allow-cross-thread`. A waiver is not one: it is
# another party's by design, and refuses the option.
_OVERRIDE_ACTIONS: Final = (
    "start",
    "verify",
    "submit",
    "spec",
    "prove",
    "land",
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
    works for the item as it is: proof is for a criterion, so an item with no contract is told how to give
    it one; an item is started again from its ticket, so one whose ticket was never made is told how to
    give it the ticket first, and only an item with neither is told to start a new one.
    """
    work_id = str(exc.detail.get("work_id", ""))
    ticket = str(exc.detail.get("ticket", ""))
    ways = [
        (
            "To add proof to it, with the criterion's code and one of --receipt ID, "
            "--walkthrough ID, --visual ID or --manual",
            f"harness work prove {work_id} --criterion=CODE",
        )
        if exc.detail.get("contract")
        else (
            "It has no criterion to add proof to. To give it one, with a code, the class of proof "
            "it needs (test, visual, walkthrough, api_calc or manual) and its text",
            f'harness work spec {work_id} --ac "CODE|CLASS|TEXT"',
        )
    ]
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
    """What the proof matcher says about a criterion's receipt, and what a rejected review was given.

    These lines can name paths of this checkout. They are printed here and are in no
    reason, record or ticket: a decision carries them only for the command that asks
    with `on_screen` (`work.FOR_THE_SCREEN`).
    """
    decision = cast(dict[str, Any], res.get("decision") or {})
    told = cast(dict[str, dict[str, Any]], decision.get("verification_proof") or {})
    for code, row in told.items():
        if row.get("code") and row.get("message"):
            print(f"    {code}: {row['message']}")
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
    opts: argparse.Namespace, action: str, work_id: str, main: Mapping[str, str]
) -> str:
    """The close that was asked for, from the folder that can judge the whole item.

    Work that is only here is named by its commit: `done` would judge what is checked
    out there. Every option that was given goes along.
    """
    sha = str(getattr(opts, "landed_sha", "")) or main.get("commit", "")
    options = {field.name for field in dataclasses.fields(work.Close)}
    typed: dict[str, Any] = {k: v for k, v in vars(opts).items() if k in options}
    typed |= {"landed_sha": sha, "work_id": work_id}
    typed["action"] = "land" if sha else action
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


def _say_closed_item(res: Mapping[str, Any]) -> None:
    if res["closed_item"]:
        print(f"  {res['closed_item']}")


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
    subm_p.add_argument("--require-proof", action="store_true")
    subm_p.add_argument("--require-walkthrough", action="store_true")
    subm_p.add_argument("--require-evaluator", action="store_true")
    subm_p.add_argument("--allow-cross-thread", action="store_true")
    subm_p.add_argument("--no-comment", action="store_true")

    spec_p = sub.add_parser(
        "spec",
        parents=[sub_common],
        help="View or define versioned acceptance criteria, invariants, and visual/spec references on a work item.",
    )
    spec_p.add_argument("work_id", nargs="?", default="")
    spec_p.add_argument(
        "--ac",
        action="append",
        help="Acceptance criterion text (or 'proof_class:text' / 'CODE|proof_class|text'). Repeatable.",
    )
    spec_p.add_argument(
        "--proof-class",
        default="test",
        choices=("test", "visual", "walkthrough", "api_calc", "manual"),
        help="Default proof class for --ac entries (default: test).",
    )
    spec_p.add_argument(
        "--optional",
        action="store_true",
        help="Mark newly added --ac entries as optional.",
    )
    spec_p.add_argument(
        "--invariant-file",
        type=Path,
        default=None,
        help="JSON file containing typed invariant definitions (list or {invariants/assertions: [...]}).",
    )
    spec_p.add_argument(
        "--from-file",
        type=Path,
        default=None,
        help="JSON file containing {criteria, invariants, references}.",
    )
    spec_p.add_argument(
        "--screenshot",
        action="append",
        help="Approved reference screenshot file path (repeatable).",
    )
    spec_p.add_argument(
        "--spec-url",
        action="append",
        help="Approved Colophon or design spec URL (repeatable).",
    )
    spec_p.add_argument(
        "--preview-url",
        action="append",
        help="Approved preview/QA URL reference (repeatable).",
    )
    spec_p.add_argument(
        "--ref",
        action="append",
        help="Explicit reference as 'kind:uri' (repeatable).",
    )
    spec_p.add_argument(
        "--approved-by",
        default="",
        help="A label for the approver. A weaker contract needs a caller that has not worked on "
        "this item in any role.",
    )
    spec_p.add_argument("--source-ref", default="")
    spec_p.add_argument(
        "--replace",
        action="store_true",
        help="Replace prior generation criteria/invariants/references instead of merging.",
    )
    spec_p.add_argument("--allow-cross-thread", action="store_true")

    prove_p = sub.add_parser(
        "prove",
        parents=[sub_common],
        help="Record an immutable proof attempt linking evidence to contract acceptance criteria.",
    )
    prove_p.add_argument("work_id", nargs="?", default="")
    prove_p.add_argument(
        "--ac",
        action="append",
        help="Criterion code(s) (repeatable or comma-separated, e.g. AC-1,AC-2).",
    )
    prove_p.add_argument(
        "--criterion",
        action="append",
        default=[],
        metavar="CODE",
        help="One criterion code, exactly as the contract has it, also with a comma in it (repeatable).",
    )
    prove_p.add_argument(
        "--walkthrough", default="", help="Walkthrough receipt ID (wt-...)."
    )
    prove_p.add_argument(
        "--visual", default="", help="Visual proof receipt ID (vis-...)."
    )
    prove_p.add_argument(
        "--receipt", default="", help="Verification receipt ID (rcpt-...)."
    )
    prove_p.add_argument(
        "--manual",
        action="store_true",
        help="Record manual proof (ONLY valid for proof_class=manual criteria).",
    )
    prove_p.add_argument(
        "--fail",
        action="store_true",
        help="Record a failed proof attempt (invalidates earlier passing attempts).",
    )
    prove_p.add_argument("--candidate-sha", default="")
    prove_p.add_argument("--env", default="")
    prove_p.add_argument("--deployed-frontend-sha", default="")
    prove_p.add_argument("--deployed-backend-sha", default="")
    prove_p.add_argument("--deployment-id", default="")
    prove_p.add_argument("--note", default="")
    prove_p.add_argument("--allow-cross-thread", action="store_true")

    waive_p = sub.add_parser(
        "waive",
        parents=[sub_common],
        help="Grant or revoke an expiring waiver for a specific acceptance criterion.",
    )
    waive_p.add_argument("work_id", nargs="?", default="")
    waive_p.add_argument(
        *("--ac", "--criterion"),
        default="",
        help="Criterion code to waive, exactly as the contract has it (e.g. AC-2).",
    )
    waive_p.add_argument(
        "--approved-by",
        default="",
        help="A label for the approver. The caller itself must not have worked on this item in "
        "any role. On an item from before roles were recorded, only its stored owner and "
        "contract authors are known.",
    )
    waive_p.add_argument(
        "--reason", default="", help="Concrete justification for waiver."
    )
    waive_p.add_argument("--ttl", default="24h", help="Expiry duration (default: 24h).")
    waive_p.add_argument("--revoke", default="", help="Revoke an existing waiver ID.")
    waive_p.add_argument("--allow-cross-thread", action="store_true")

    ctx_p = sub.add_parser(
        "context",
        parents=[sub_common],
        help="Build a compact structural Context Pack (contract, routes, schemas, callers, tests, visual/evidence gaps).",
    )
    ctx_p.add_argument("targets", nargs="*", help="Optional target file paths.")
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
        help="Account for a peer holding claims, work or tasks (repeatable).",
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
        help="Carry an open work ID, task:ID or team:ID (repeatable).",
    )
    ho_p.add_argument(
        "--notes",
        choices=["-"],
        help="Read decisions, in_flight, unverified and next_action as a JSON object on stdin.",
    )
    land_p = sub.add_parser(
        "land",
        parents=[sub_common],
        help="Record landed commit SHA + receipt on Colophon ticket, transition state, and release claims/locks/migrations."
        + _CLOSE_STATES,
    )
    land_p.add_argument("work_id", nargs="?", default="")
    land_p.add_argument(
        "--sha",
        dest="landed_sha",
        default="",
        help="ID of the landed commit, full or short. A branch or tag name is refused.",
    )
    land_p.add_argument(
        "--repo",
        dest="landed_repo",
        default=None,
        help="With --sha: the repository it landed in, where several of the item's have that commit.",
    )
    land_p.add_argument("--transition", default="")
    land_p.add_argument("--note", default="")
    land_p.add_argument("--keep-resources", action="store_true")
    land_p.add_argument("--require-proof", action="store_true")
    land_p.add_argument("--require-walkthrough", action="store_true")
    land_p.add_argument("--require-evaluator", action="store_true")
    land_p.add_argument("--env", dest="expected_environment", default="")
    land_p.add_argument("--expected-frontend-sha", default="")
    land_p.add_argument("--expected-backend-sha", default="")
    land_p.add_argument("--expected-deployment-id", default="")
    land_p.add_argument("--unverified-close", action="store_true")
    land_p.add_argument("--reason", dest="unverified_reason", default="")
    land_p.add_argument("--allow-cross-thread", action="store_true")

    done_p = sub.add_parser(
        "done",
        parents=[sub_common],
        help="Mark work item done (enforcing contract & walkthrough proof gates) and release Radar claims/locks."
        + _CLOSE_STATES,
    )
    done_p.add_argument("work_id", nargs="?", default="")
    done_p.add_argument("--transition", default="")
    done_p.add_argument("--note", default="")
    done_p.add_argument("--keep-resources", action="store_true")
    done_p.add_argument("--require-proof", action="store_true")
    done_p.add_argument("--require-walkthrough", action="store_true")
    done_p.add_argument("--require-evaluator", action="store_true")
    done_p.add_argument("--env", dest="expected_environment", default="")
    done_p.add_argument("--expected-frontend-sha", default="")
    done_p.add_argument("--expected-backend-sha", default="")
    done_p.add_argument("--expected-deployment-id", default="")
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
    # Before anything of these commands' own can end them.
    if action in ("start", "submit", "land", "done", "sync"):
        work.acting(config, ws)
    if action in ("submit", "land", "done"):
        workspace_policy.validate(
            ws, purpose="inspect" if action == "submit" else "environment"
        )
    if action in ("start", "submit", "land", "done"):
        # In doubt another folder may count as the workspace: an item started there is not found again later.
        workspace_policy.settled(ws)
    ruleset = (
        scan.ruleset(ws)
        if action
        in (
            "start",
            "submit",
            "spec",
            "land",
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
                older=_older_comments,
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
                older=_older_comments,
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
            if res["not_tested"]:
                print(f"  {res['not_tested']}")
            proof = v.get("verification_proof")
            if res["ok"] and proof and proof["grade"] is None:
                radar_cli.print_unproved(proof)
            if not res["work_id"] and (told := _kept_around(ws, actor)):
                print(f"  For no work item. {told}")
        return 0 if res["ok"] else 3

    if action == "spec":
        has_mutations = bool(
            opts.ac
            or opts.invariant_file is not None
            or opts.from_file is not None
            or opts.screenshot
            or opts.spec_url
            or opts.preview_url
            or opts.ref
            or opts.replace
        )
        if not has_mutations:
            spec = work.get_contract_spec(config, ws, actor, work_id=opts.work_id)
            if as_json:
                print(json.dumps(spec, indent=2))
            else:
                print(work.format_contract_spec_text(spec))
            return 0

        criteria_list: list[dict[str, Any]] = []
        invariants_list: list[dict[str, Any]] = []
        references_list: list[dict[str, Any]] = []

        if opts.from_file is not None:
            if not opts.from_file.is_file():
                print(f"Contract file not found: {opts.from_file}")
                return 2
            raw_doc = json.loads(opts.from_file.read_text(encoding="utf-8"))
            if isinstance(raw_doc, dict):
                doc_map = cast(dict[str, Any], raw_doc)
                criteria_list.extend(
                    cast(list[dict[str, Any]], doc_map.get("criteria") or [])
                )
                invariants_list.extend(
                    cast(
                        list[dict[str, Any]],
                        doc_map.get("invariants") or doc_map.get("assertions") or [],
                    )
                )
                references_list.extend(
                    cast(list[dict[str, Any]], doc_map.get("references") or [])
                )

        if opts.invariant_file is not None:
            if not opts.invariant_file.is_file():
                print(f"Invariant file not found: {opts.invariant_file}")
                return 2
            raw_inv = json.loads(opts.invariant_file.read_text(encoding="utf-8"))
            if isinstance(raw_inv, list):
                invariants_list.extend(cast(list[dict[str, Any]], raw_inv))
            elif isinstance(raw_inv, dict):
                inv_map = cast(dict[str, Any], raw_inv)
                invariants_list.extend(
                    cast(
                        list[dict[str, Any]],
                        inv_map.get("invariants") or inv_map.get("assertions") or [],
                    )
                )

        valid_classes = {"test", "visual", "walkthrough", "api_calc", "manual"}
        for raw_ac in opts.ac or ():
            entry = str(raw_ac).strip()
            code = ""
            pclass = str(opts.proof_class)
            text = entry
            if "|" in entry:
                parts = [p.strip() for p in entry.split("|", 2)]
                if len(parts) == 3 and parts[1].lower() in valid_classes:
                    code, pclass, text = parts[0], parts[1].lower(), parts[2]
            elif ":" in entry:
                prefix, rest = entry.split(":", 1)
                if prefix.strip().lower() in valid_classes and rest.strip():
                    pclass, text = prefix.strip().lower(), rest.strip()
            criteria_list.append(
                {
                    "code": code,
                    "text": text,
                    "proof_class": pclass,
                    "required": not bool(opts.optional),
                }
            )

        for sp in opts.screenshot or ():
            references_list.append({"kind": "screenshot", "uri": str(sp).strip()})
        for su in opts.spec_url or ():
            references_list.append({"kind": "spec_url", "uri": str(su).strip()})
        for pu in opts.preview_url or ():
            references_list.append({"kind": "preview_url", "uri": str(pu).strip()})
        for rf in opts.ref or ():
            if ":" in str(rf):
                rk, ru = str(rf).split(":", 1)
                references_list.append({"kind": rk.strip(), "uri": ru.strip()})
            else:
                references_list.append({"kind": "doc", "uri": str(rf).strip()})

        try:
            res = work.define_contract(
                config,
                ws,
                actor,
                work_id=opts.work_id,
                criteria=criteria_list,
                invariants=invariants_list,
                references=references_list,
                approved_by=opts.approved_by,
                source_ref=opts.source_ref,
                replace=opts.replace,
                allow_cross_thread=opts.allow_cross_thread,
                ruleset=ruleset,
            )
        except HarnessError as exc:
            return _approver_refused(exc, as_json)
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            saved = work.get_contract_spec(config, ws, actor, work_id=res["work_id"])
            if saved["generation"] != res["generation"]:
                raise HarnessError("work_contract_changed")
            print(work.format_contract_spec_text(saved))
            if res.get("ticket_mark") == "waiting":
                print(
                    "  Its ticket does not know of this contract yet, so nobody on another machine does."
                    " `harness work sync` tells it."
                )
            _say_closed_item(res)
        return 0

    if action == "prove":
        ev_kind = ""
        ev_ref = ""
        if opts.walkthrough:
            ev_kind, ev_ref = "walkthrough", opts.walkthrough
        elif opts.visual:
            ev_kind, ev_ref = "visual", opts.visual
        elif opts.receipt:
            ev_kind, ev_ref = "receipt", opts.receipt
        elif opts.manual:
            ev_kind, ev_ref = "manual", ""
        else:
            print("Provide one of --walkthrough, --visual, --receipt, or --manual.")
            return 2
        res = work.record_proof_attempt(
            config,
            ws,
            actor,
            work_id=opts.work_id,
            criterion_codes=[*_split_csv(opts.ac), *opts.criterion],
            evidence_kind=ev_kind,
            evidence_ref=ev_ref,
            candidate_sha=opts.candidate_sha,
            deployed_frontend_sha=opts.deployed_frontend_sha,
            deployed_backend_sha=opts.deployed_backend_sha,
            deployment_id=opts.deployment_id,
            environment=opts.env,
            ok=not opts.fail,
            note=opts.note,
            allow_cross_thread=opts.allow_cross_thread,
        )
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            codes_s = ", ".join(cast(list[str], res.get("criterion_codes", [])))
            passed = bool(res.get("passed", False))
            tag = "OK" if passed else "FAIL"
            print(
                f"work prove ({res['work_id']} v{res['generation']}): {tag} "
                f"[{ev_kind}:{ev_ref or 'manual'}] -> {codes_s}"
            )
            _say_closed_item(res)
        return 0 if bool(res.get("passed", False)) else 3

    if action == "waive":
        if opts.allow_cross_thread:
            refused = (
                "A waiver is always another thread's act, so --allow-cross-thread has nothing "
                "to allow here. Run the command without it."
            )
            # One object under --json, like every other refusal of these commands.
            print(
                _refusal_object("work_waive_takes_no_override", refused)
                if as_json
                else refused
            )
            return 2
        if opts.revoke:
            res = work.revoke_waiver(config, ws, opts.revoke)
            res = radar_cli.typed_here(res, ws, config)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"Waiver {opts.revoke}: {'revoked' if res['revoked'] else 'not found / already revoked'}"
                )
                _say_closed_item(res)
            return 0 if res["revoked"] else 2
        if not opts.ac or not opts.reason:
            print(
                "Provide --ac and --reason from a distinct approver thread (or --revoke <waiver_id>)."
            )
            return 2
        ttl_s = locks.parse_ttl_seconds(opts.ttl)
        try:
            res = work.grant_waiver(
                config,
                ws,
                actor,
                work_id=opts.work_id,
                criterion_code=opts.ac,
                approved_by=opts.approved_by,
                reason=opts.reason,
                ttl_seconds=ttl_s,
            )
        except HarnessError as exc:
            return _approver_refused(exc, as_json)
        res = radar_cli.typed_here(res, ws, config)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Granted waiver {res['waiver_id']} for {res['work_id']} v{res['generation']} "
                f"{res['criterion_code']} (approved_by={res['approved_by']})"
            )
            _say_closed_item(res)
        return 0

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
                require_proof=opts.require_proof,
                require_walkthrough=opts.require_walkthrough,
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

    if action in ("land", "done"):
        fn = work.done_work if action == "done" else work.land_work
        kwargs: dict[str, Any] = {
            "work_id": opts.work_id,
            "note": opts.note,
            "transition": opts.transition,
            "release_resources": not opts.keep_resources,
            "require_proof": opts.require_proof,
            "require_walkthrough": opts.require_walkthrough,
            "require_evaluator": opts.require_evaluator,
            "expected_environment": opts.expected_environment,
            "expected_frontend_sha": opts.expected_frontend_sha,
            "expected_backend_sha": opts.expected_backend_sha,
            "expected_deployment_id": opts.expected_deployment_id,
            "unverified_close": opts.unverified_close,
            "unverified_reason": opts.unverified_reason,
            "allow_cross_thread": opts.allow_cross_thread,
            # This command prints the decision to the person who ran it, below.
            "on_screen": True,
            "older": _older_comments,
            "ruleset": ruleset,
        }
        donts: list[str] = []
        if action == "land":
            # Before anything is closed. It stops nobody, and whoever lands decides.
            donts = desk.donts(config.state, actor.thread_id, ws)
            for told in donts if not as_json else ():
                print(f"  [don't] {told}", flush=True)
            kwargs["landed_sha"] = opts.landed_sha
            kwargs["landed_repo"] = opts.landed_repo
        res = _ticket_call(
            action, as_json, ruleset, lambda: fn(config, ws, actor, **kwargs)
        )
        if action == "land":
            res["donts"] = donts
        watchdog.command_result(config, ws, actor, "work " + action, res)
        decided = cast(dict[str, Any], res.get("decision") or {})
        main = cast(dict[str, str], decided.get("main_folder") or {})
        if main:
            res["next_command"] = _close_there(opts, action, str(res["work_id"]), main)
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
        help="Consult mode (default: review; use 'evaluate' for independent walkthrough certification).",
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
        "--walkthrough-receipt",
        default="",
        help="Specific Walkthrough Proof Receipt ID (wt-...) for --mode evaluate.",
    )
    cli.add_argument(
        "--work-id",
        default="",
        help="Optional work item ID whose contract & references ground the review/evaluation.",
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
            walkthrough_receipt_id=opts.walkthrough_receipt,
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
        if opts.mode == "evaluate" and exc.code in (
            "work_provenance_incomplete",
            "consult_no_eligible_target",
        ):
            hint = (
                f"{receipts.provenance_remedy(exc)} Waivers remain available for unverified work."
                if exc.code == "work_provenance_incomplete"
                else "Use an allowed evaluator from a family outside the listed producer families."
            )
            # Whose family could not be shown is not a list of excluded families.
            unknown = exc.detail.get("family_unknown")
            if opts.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": exc.code,
                            "excluded_families": {} if unknown else exc.detail,
                            **({"family_unknown": unknown} if unknown else {}),
                            "hint": hint,
                        }
                    )
                )
            else:
                print(f"{exc}. {hint}")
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
        if packet.get("walkthrough_receipt_id"):
            print(f"  Walkthrough: {packet['walkthrough_receipt_id']}")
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
    """Default-route UI visual proof capture, Colophon spec discovery, and multimodal review receipts."""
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
        description="Default-route UI visual proof capture, Colophon spec comparison & multimodal review receipts.",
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

    sp_p = sub.add_parser(
        "specs",
        parents=[sub_common],
        help="Discover Colophon design prototypes/specs matching routes, workspace config, or a ticket.",
    )
    sp_p.add_argument(
        "--routes",
        action="append",
        help="Route(s) to match (repeatable or comma-separated).",
    )
    sp_p.add_argument(
        "--ticket",
        default="",
        help="Optional Colophon ticket key to inspect context URLs.",
    )
    sp_p.add_argument("--query", default="", help="Optional Colophon search query.")

    cap_p = sub.add_parser(
        "capture",
        parents=[sub_common],
        help="Capture real host Chrome/Playwright screenshots of bare default routes (+ optional Colophon spec side-by-side).",
    )
    cap_p.add_argument(
        "paths",
        nargs="*",
        help="Optional changed UI file paths for tree-SHA binding / --auto-routes.",
    )
    cap_p.add_argument(
        "--url",
        dest="base_url",
        default="",
        help="Base app URL (e.g. http://localhost:3000).",
    )
    cap_p.add_argument(
        "--routes",
        action="append",
        help="Bare route path(s) to capture (e.g. /registry,/config).",
    )
    cap_p.add_argument(
        "--auto-routes",
        action="store_true",
        help="Auto-discover bare default routes affected by dirty/specified frontend files.",
    )
    cap_p.add_argument(
        "--spec-url",
        default="",
        help="Optional Colophon/design spec URL to screenshot side-by-side.",
    )
    cap_p.add_argument(
        "--spec-slug",
        default="",
        help="Optional Colophon site slug to resolve and screenshot side-by-side.",
    )
    cap_p.add_argument(
        "--viewport",
        action="append",
        help="Viewport WIDTHxHEIGHT (repeatable or comma-separated; default 1440x900).",
    )
    cap_p.add_argument(
        "--storage-state",
        default="",
        help="Optional Playwright storageState JSON for authenticated app routes.",
    )
    cap_p.add_argument(
        "--spec-storage-state",
        default="",
        help="Optional Playwright storageState JSON for private Colophon specs.",
    )
    cap_p.add_argument(
        "--wait-selector",
        default="",
        help="Optional CSS selector to wait for before screenshotting.",
    )
    cap_p.add_argument(
        "--wait-ms",
        type=int,
        default=None,
        help="Extra settle time in ms (default 800).",
    )
    cap_p.add_argument(
        "--allow-query",
        action="store_true",
        help="Allow query params on captured routes (marks query_bypass=true so strict default-route gates know).",
    )
    cap_p.add_argument(
        "--headed",
        action="store_true",
        help="Launch headed Chrome instead of headless.",
    )
    cap_p.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Per-navigation timeout seconds (default 30).",
    )

    att_p = sub.add_parser(
        "attach",
        parents=[sub_common],
        help="Attach pre-captured PNG screenshot(s) into a verified Tree-SHA Visual Proof Receipt.",
    )
    att_p.add_argument(
        "paths", nargs="*", help="Optional changed UI file paths for tree-SHA binding."
    )
    att_p.add_argument(
        "--route", required=True, help="Bare default route path (e.g. /registry)."
    )
    att_p.add_argument(
        "--image",
        required=True,
        type=Path,
        help="Actual rendered route PNG screenshot.",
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
        help="Inspect the latest Visual or Walkthrough Proof Receipt for the workspace or tree SHA.",
    )
    st_p.add_argument("--tree-sha", default="", help="Specific git tree SHA.")
    st_p.add_argument(
        "--receipt",
        default="",
        help="Specific receipt ID (vis-..., wt-... or walk-...).",
    )
    st_p.add_argument(
        "--walkthrough",
        action="store_true",
        help="Inspect latest walkthrough receipt instead of visual receipt.",
    )
    st_p.add_argument("--work", dest="work_id", default="", help="Filter by work ID.")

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

    wt_p = sub.add_parser(
        "walkthrough",
        parents=[sub_common],
        help="Run a trusted sandboxed live Chrome walkthrough with deployment binding and typed assertions.",
    )
    wt_p.add_argument(
        "paths", nargs="*", help="Optional changed paths for tree-SHA binding."
    )
    wt_p.add_argument("--url", dest="base_url", default="", help="Base app URL.")
    wt_p.add_argument(
        "--routes",
        action="append",
        help="Bare route(s) to visit if --flow is omitted (repeatable or comma-separated).",
    )
    wt_p.add_argument(
        "--flow",
        type=Path,
        default=None,
        help="JSON flow file defining steps, observations, and typed assertions.",
    )
    wt_p.add_argument(
        "--work", dest="work_id", default="", help="Work item ID to bind."
    )
    wt_p.add_argument("--contract-gen", type=int, default=0)
    wt_p.add_argument("--env", dest="environment", default="local")
    wt_p.add_argument("--version-url", default="")
    wt_p.add_argument("--expected-frontend-sha", default="")
    wt_p.add_argument("--expected-backend-sha", default="")
    wt_p.add_argument("--expected-deployment-id", default="")
    wt_p.add_argument("--role", dest="effective_role", default="")
    wt_p.add_argument("--viewport", default="1440x900")
    wt_p.add_argument("--storage-state", default="")
    wt_p.add_argument("--wait-ms", type=int, default=None)
    wt_p.add_argument("--headed", action="store_true")
    wt_p.add_argument("--timeout", type=int, default=30)

    rwt_p = sub.add_parser(
        "record-walkthrough",
        parents=[sub_common],
        help="Record an independent evaluator verdict (`pass` | `fail`) on a Walkthrough Proof Receipt.",
    )
    rwt_p.add_argument(
        "--receipt", required=True, help="Walkthrough receipt ID (wt-...)."
    )
    rwt_p.add_argument("--verdict", required=True, choices=("pass", "fail"))
    rwt_p.add_argument(
        "--reviewer",
        required=True,
        help="Evaluator provider (codex, claudeAgent, antigravity).",
    )
    rwt_p.add_argument("--model", default="")
    rwt_p.add_argument("--author-provider", default="")
    rwt_p.add_argument("--reviewer-thread", default="")
    rwt_p.add_argument(
        "--reviewer-run-id",
        default="",
        help="Required with --dispatch-id: the ID of your own run (self-declared), not a thread ID.",
    )
    rwt_p.add_argument("--dispatch-id", default="")
    rwt_p.add_argument(
        "--allow-same-actor",
        action="store_true",
        help="Record an advisory note only. Cannot satisfy independent evaluation.",
    )
    rwt_p.add_argument("--summary", default="")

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

    if action == "specs":
        sp_res = ui_proof.discover_design_specs(
            ws,
            routes_list=_split_csv(opts.routes),
            ticket_key=opts.ticket,
            query=opts.query,
        )
        if as_json:
            print(json.dumps(sp_res, indent=2))
        else:
            specs_found = cast(list[dict[str, Any]], sp_res.get("specs", []))
            col_s = (
                "connected"
                if sp_res["colophon_available"]
                else f"offline ({sp_res['colophon_error']})"
            )
            print(
                f"Design Specs ({ws.name}, Colophon {col_s}): {len(specs_found)} match(es)"
            )
            for s in specs_found:
                label = s.get("slug") or s.get("title") or s.get("source")
                rt = f" [{s['route']}]" if s.get("route") else ""
                print(
                    f"  - {label}{rt} ({s.get('visibility', '')}) -> {s.get('url', '')}"
                )
        return 0

    if action == "capture":
        author = consult.detect_author_provider()
        res = ui_proof.capture_visual_proof(
            config,
            ws,
            actor,
            base_url=opts.base_url,
            routes_list=_split_csv(opts.routes),
            auto_routes=opts.auto_routes,
            raw_paths=opts.paths,
            repo_filter=repo_rel,
            spec_url=opts.spec_url,
            spec_slug=opts.spec_slug,
            viewports=_split_csv(opts.viewport),
            storage_state=opts.storage_state,
            spec_storage_state=opts.spec_storage_state,
            wait_selector=opts.wait_selector,
            wait_ms=opts.wait_ms,
            allow_query=opts.allow_query,
            headed=opts.headed,
            timeout_s=opts.timeout,
            author_provider=author,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(ui_proof.format_visual_receipt_text(res["receipt"]))
            for trap in cast(list[dict[str, Any]], res.get("default_view_traps", []))[
                :5
            ]:
                print(f"  [trap] {trap['path']}:{trap['line']} — {trap['message']}")
        return 0 if res["ok"] else 3

    if action == "attach":
        author = consult.detect_author_provider()
        res = ui_proof.attach_visual_proof(
            config,
            ws,
            actor,
            route=opts.route,
            image_path=opts.image,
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

    if action == "walkthrough":
        author = consult.detect_author_provider()
        flow_doc: dict[str, Any] = {}
        if opts.flow is not None:
            if not opts.flow.is_file():
                print(f"Walkthrough flow file not found: {opts.flow}")
                return 2
            raw_flow = json.loads(opts.flow.read_text(encoding="utf-8"))
            if isinstance(raw_flow, dict):
                flow_doc = cast(dict[str, Any], raw_flow)
        res = ui_proof.capture_walkthrough_proof(
            config,
            ws,
            actor,
            base_url=opts.base_url or str(flow_doc.get("base_url") or ""),
            steps_spec=cast(list[dict[str, Any]], flow_doc.get("steps") or []),
            routes_list=_split_csv(opts.routes)
            or cast(list[str], flow_doc.get("routes") or []),
            observations_spec=cast(
                list[dict[str, Any]], flow_doc.get("observations") or []
            ),
            assertions_spec=cast(
                list[dict[str, Any]], flow_doc.get("assertions") or []
            ),
            work_id=opts.work_id or str(flow_doc.get("work_id") or ""),
            contract_gen=opts.contract_gen,
            environment=opts.environment
            if opts.environment != "local"
            else str(flow_doc.get("environment") or "local"),
            expected_frontend_sha=opts.expected_frontend_sha,
            expected_backend_sha=opts.expected_backend_sha,
            expected_deployment_id=opts.expected_deployment_id,
            effective_role=opts.effective_role or str(flow_doc.get("role") or ""),
            version_url=opts.version_url or str(flow_doc.get("version_url") or ""),
            viewport=opts.viewport or str(flow_doc.get("viewport") or "1440x900"),
            storage_state=opts.storage_state,
            raw_paths=opts.paths,
            repo_filter=repo_rel,
            wait_ms=opts.wait_ms,
            headed=opts.headed,
            timeout_s=opts.timeout,
            author_provider=author,
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(ui_proof.format_walkthrough_receipt_text(res["receipt"]))
        return 0 if res["ok"] else 3

    if action == "record-walkthrough":
        author = (
            consult.normalize_provider(opts.author_provider)
            if opts.author_provider.strip()
            else ""
        )
        reviewer = consult.normalize_provider(opts.reviewer)
        updated = receipts.record_walkthrough_review(
            config,
            ws,
            walkthrough_id=opts.receipt,
            verdict=opts.verdict,
            reviewer_provider=reviewer,
            reviewer_model=opts.model,
            author_provider=author,
            reviewer_thread=opts.reviewer_thread or actor.thread_id,
            reviewer_run_id=opts.reviewer_run_id,
            caller_thread=actor.thread_id,
            caller_provider=actor.provider,
            dispatch_id=opts.dispatch_id,
            summary=opts.summary,
            require_independent=not opts.allow_same_actor,
        )
        telemetry.record(
            config,
            ws,
            actor,
            "ui_walkthrough_review",
            ok=(opts.verdict == "pass"),
            meta={
                "walkthrough_id": updated["walkthrough_id"],
                "verdict": opts.verdict,
                "author_provider": updated["author_provider"],
                "reviewer_provider": updated["reviewer_provider"],
                "cross_provider": updated["cross_provider"],
            },
        )
        if as_json:
            print(json.dumps(updated, indent=2))
        else:
            print(ui_proof.format_walkthrough_receipt_text(updated))
        return 0 if opts.verdict == "pass" else 3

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
    if getattr(opts, "walkthrough", False) or rcpt_arg.startswith("wt-"):
        wrec = receipts.latest_walkthrough_receipt(
            config,
            ws,
            repo=repo_rel,
            tree_sha=getattr(opts, "tree_sha", ""),
            work_id=getattr(opts, "work_id", ""),
            walkthrough_id=rcpt_arg,
        )
        if as_json:
            print(json.dumps({"workspace": str(ws), "receipt": wrec}, indent=2))
        else:
            print(
                ui_proof.format_walkthrough_receipt_text(
                    wrec, repo=repo_rel, work_id=getattr(opts, "work_id", "")
                )
            )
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
