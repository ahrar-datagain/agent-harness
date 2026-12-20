"""CLI commands for harness stats (telemetry scoreboard), harness eval, and harness task."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import (
    consult,
    evals_api,
    land,
    leak,
    locks,
    paths,
    radar,
    receipts,
    routes,
    sensors,
    tasks,
    telemetry,
    ui_proof,
    work,
)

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
    summary = telemetry.summarize(config, workspace=ws, days=opts.days)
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

    active = locks.list_locks(config, ws)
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

    sub.add_parser(
        "status",
        aliases=("list",),
        parents=[sub_common],
        help="Show active migration slot reservations.",
    )

    nxt = sub.add_parser(
        "next",
        parents=[sub_common],
        help="Atomically allocate the next monotonic revision.",
    )
    nxt.add_argument(
        "--dir",
        dest="versions_dir",
        default="alembic/versions",
        help="Versions dir inside repo.",
    )
    nxt.add_argument(
        "--base",
        dest="base_ref",
        default="",
        help="Base ref (defaults to origin/qa -> origin/main -> HEAD).",
    )
    nxt.add_argument(
        "--slug", default="", help="Short descriptive slug for filename hint."
    )
    nxt.add_argument(
        "--chain-reserved",
        action="store_true",
        help="Chain onto the latest active reservation instead of base head.",
    )

    rel = sub.add_parser(
        "release",
        parents=[sub_common],
        help="Release an unused reserved revision slot.",
    )
    rel.add_argument("revision", help="Revision ID to release.")
    rel.add_argument(
        "--force",
        action="store_true",
        help="Force-release another thread's slot (lead override).",
    )

    landed = sub.add_parser(
        "mark-landed",
        parents=[sub_common],
        help="Mark a reserved revision slot as landed.",
    )
    landed.add_argument("revision", help="Revision ID that landed.")
    landed.add_argument("--force", action="store_true", help="Lead override.")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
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
        return 0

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
        else:
            print(
                f"Refused: slot {opts.revision} is owned by {res['owner_thread']} (use --force as lead)."
            )
        return 0 if res["ok"] else 3

    items = locks.list_migrations(config, ws, repo_rel=repo_rel)
    if as_json:
        print(json.dumps({"workspace": str(ws), "migrations": items}, indent=2))
    elif not items:
        print(f"migrations ({ws.name}): no active reservations")
    else:
        print(f"migrations ({ws.name}): {len(items)} active reservation(s)")
        for m in items:
            slug = f" ({m['slug']})" if m["slug"] else ""
            print(
                f"  * {m['repo']}: {m['revision']} <- {m['parent_revision']}{slug} "
                f"owner={m['owner_thread']} [{m['checkout']}]"
            )
    return 0


def run_land(argv: Sequence[str]) -> int:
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
        help="Sub-repository name or relative path (required for multi-repo workspaces).",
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
        "--cleanup",
        action="store_true",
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
        "--json", action="store_true", default=False, help="Print JSON output."
    )

    opts = cli.parse_args(args_list)
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    private, _notice = private_list.read(None, required=False)
    ruleset = leak.Ruleset.local(private)

    report = land.land_branch(
        config,
        ws,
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
        ruleset=ruleset,
    )
    if report["applied"] and opts.work_id:
        report["work_update"] = work.land_work(
            config,
            ws,
            actor,
            work_id=opts.work_id,
            landed_sha=str(report.get("landed_sha") or report["source_sha"]),
            ruleset=ruleset,
        )
    if opts.json:
        print(json.dumps(report, indent=2))
    else:
        rcpt = cast(dict[str, Any] | None, report.get("receipt"))
        rcpt_s = f", receipt={rcpt['receipt_id']}" if rcpt else ""
        print(
            f"land ({report['repo']}): {report['verdict']} — {report['source']} ({report['source_sha']}) -> "
            f"{report['into_ref']} ({report['into_sha']}) [+{report['ahead']}/-{report['behind']} commits, "
            f"{len(report['changed_files'])} file(s){rcpt_s}]"
        )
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
            cln = cast(dict[str, Any] | None, report.get("cleanup"))
            if cln is not None:
                rem_wt = len(cast(list[Any], cln.get("removed_worktrees", [])))
                del_br = len(cast(list[Any], cln.get("deleted_branches", [])))
                print(
                    f"  Post-land cleanup: removed {rem_wt} merged worktree(s), deleted {del_br} merged branch(es)."
                )
        drift = cast(dict[str, Any] | None, report.get("caller_drift"))
        if drift is not None and not drift.get("ok", True):
            print(f"  {routes.format_caller_drift_text(drift)}")
    return 0 if report["ok"] else 3


def run_work(argv: Sequence[str]) -> int:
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
        help="Optional provider that performed the cross-provider review (recorded in review receipt).",
    )
    subm_p.add_argument("--reviewer-model", default="")
    subm_p.add_argument("--note", default="")
    subm_p.add_argument("--strict", action="store_true")
    subm_p.add_argument("--no-comment", action="store_true")

    land_p = sub.add_parser(
        "land",
        parents=[sub_common],
        help="Record landed commit SHA + receipt on Colophon ticket, transition state, and release claims/locks/migrations.",
    )
    land_p.add_argument("work_id", nargs="?", default="")
    land_p.add_argument("--sha", dest="landed_sha", default="")
    land_p.add_argument("--transition", default="")
    land_p.add_argument("--note", default="")
    land_p.add_argument("--keep-resources", action="store_true")

    done_p = sub.add_parser(
        "done",
        parents=[sub_common],
        help="Mark work item done and release Radar claims/locks.",
    )
    done_p.add_argument("work_id", nargs="?", default="")
    done_p.add_argument("--transition", default="")
    done_p.add_argument("--note", default="")
    done_p.add_argument("--keep-resources", action="store_true")

    sub.add_parser(
        "sync",
        parents=[sub_common],
        help="Flush offline-queued Colophon items/comments and refresh remote ticket statuses.",
    )

    cfg_p = sub.add_parser(
        "config",
        parents=[sub_common],
        help="View or save workspace work settings (project key, default landing transition).",
    )
    cfg_p.add_argument("--land-transition", default=None)

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    project_key = str(getattr(opts, "sub_project", "") or opts.project or "")
    actor = radar.current_actor()
    action = opts.action or "status"
    private, _notice = private_list.read(None, required=False)
    ruleset = leak.Ruleset.local(private)

    if action == "config":
        saved = work.configure(
            config,
            ws,
            project_key=project_key if project_key else None,
            land_transition=opts.land_transition,
        )
        if as_json:
            print(json.dumps({"workspace": str(ws), "settings": saved}, indent=2))
        else:
            print(f"work config ({ws.name}): {saved or '(defaults)'}")
        return 0

    if action == "start":
        res = work.start_work(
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
            offline=opts.offline,
            ruleset=ruleset,
        )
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
            for col in res.get("radar_collisions", []):
                print(f"  ! radar collision: {col['path']} held by {col['thread_id']}")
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
        )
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
        return 0 if res["ok"] else 3

    if action == "submit":
        res = work.submit_work(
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
            publish_comment=not opts.no_comment,
            ruleset=ruleset,
        )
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
                if res.get("same_provider_review_warning"):
                    print(f"  [warning] {res['same_provider_review_warning']}")
                if res.get("high_risk_paths") and not (
                    res.get("review_receipt")
                    and res["review_receipt"].get("cross_provider")
                ):
                    ct = cast(dict[str, Any], res.get("consult_target") or {})
                    print(
                        f"  [consult] High-risk paths touched — consider `harness consult` "
                        f"({ct.get('reviewer_provider')}/{ct.get('reviewer_model')})."
                    )
            else:
                print(f"work submit ({res['work_id']}): BLOCKED")
                for fail in res["land_check"].get("actionable_failures", [])[:8]:
                    print(
                        f"  [{fail['rule']}] {fail['path']}:{fail['line']} — {fail['message']}\n"
                        f"    fix: {fail['fix']}"
                    )
        return 0 if res["ok"] else 3

    if action in ("land", "done"):
        fn = work.done_work if action == "done" else work.land_work
        kwargs: dict[str, Any] = {
            "work_id": opts.work_id,
            "note": opts.note,
            "transition": opts.transition,
            "release_resources": not opts.keep_resources,
            "ruleset": ruleset,
        }
        if action == "land":
            kwargs["landed_sha"] = opts.landed_sha
        res = fn(config, ws, actor, **kwargs)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            rel = res["released"]
            tr = (
                f", transition={res['transitioned_to']}"
                if res.get("transitioned_to")
                else ""
            )
            print(
                f"work {action} ({res['work_id']}): OK{tr} "
                f"[released: claims={rel['radar_claims']}, locks={rel['locks']}, migrations={rel['migrations']}]"
            )
        return 0

    if action == "sync":
        res = work.sync_work(
            config, ws, actor, project_key=project_key, ruleset=ruleset
        )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            if not res.get("connected"):
                print(f"work sync: OFFLINE ({res.get('reason')})")
            else:
                print(
                    f"work sync: {'OK' if res['ok'] else 'PARTIAL'} "
                    f"(synced={res['synced_items']}, refreshed={res['refreshed']})"
                )
                for err in res.get("errors", []):
                    print(f"  ! {err}")
        return 0 if res["ok"] else 3

    # status / list
    res = work.status_work(
        config,
        ws,
        actor,
        project_key=project_key,
        include_remote=not getattr(opts, "local_only", False),
        limit=getattr(opts, "limit", 25),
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
        else:
            print("  Active local work: none")
        remote = cast(list[dict[str, Any]], res["remote_open_issues"])
        if remote:
            print(f"  Colophon open issues ({len(remote)}):")
            for iss in remote[:10]:
                prio = f" [{iss['priority']}]" if iss["priority"] else ""
                print(f"    - {iss['key']} [{iss['status']}]{prio} — {iss['summary']}")
        elif res["project_key"] and col["authenticated"]:
            print("  Colophon open issues: none")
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


def run_consult(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness consult",
        description="Pick an opposite-provider reviewer target (`delegate_task` JSON) and emit an architecture-grounded, context-rich review or second-opinion brief.",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Optional target paths (defaults to this thread's active Radar claims).",
    )
    cli.add_argument("--workspace", type=Path, default=None, help="Workspace root.")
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
        "--record-verdict",
        choices=("pass", "changes_requested"),
        default="",
        help="Record a cross-provider review outcome receipt instead of generating a new consult brief.",
    )
    cli.add_argument("--reviewer-provider", default="")
    cli.add_argument("--reviewer-model", default="")
    cli.add_argument("--summary", default="")
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()

    if opts.record_verdict:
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
        )
        if opts.json:
            print(json.dumps(rec, indent=2))
        else:
            cross = "cross-provider" if rec["cross_provider"] else "SAME-PROVIDER"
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

    private, _notice = private_list.read(None, required=False)
    ruleset = leak.Ruleset.local(private)
    packet = consult.build_consult_packet(
        config,
        ws,
        actor,
        topic=opts.topic,
        context=extra_context,
        raw_paths=opts.paths,
        mode=opts.mode,
        author_provider=opts.author_provider,
        prefer_provider=opts.prefer_provider,
        visual_receipt_id=opts.visual_receipt,
        include_visual=True,
        force_visual=opts.visual,
        screenshot_paths=_split_csv(opts.screenshots),
        ruleset=ruleset,
    )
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
        if sel.get("warning"):
            print(f"  [warning] {sel['warning']}")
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

    st_p = sub.add_parser(
        "status",
        parents=[sub_common],
        help="Inspect the latest Visual Proof Receipt for the workspace or tree SHA.",
    )
    st_p.add_argument("--tree-sha", default="", help="Specific git tree SHA.")
    st_p.add_argument(
        "--receipt", default="", help="Specific visual receipt ID (vis-...)."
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
    rec_p.add_argument("--summary", default="", help="Concise visual review summary.")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(getattr(opts, "sub_workspace", None) or opts.workspace, config)
    repo_rel = str(getattr(opts, "sub_repo", "") or opts.repo or "")
    as_json = bool(opts.json or getattr(opts, "sub_json", False))
    actor = radar.current_actor()
    action = opts.action or "status"

    if action == "routes":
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

    if action == "record":
        author = consult.detect_author_provider(explicit=opts.author_provider)
        reviewer = consult.normalize_provider(opts.reviewer)
        updated = receipts.record_visual_review(
            config,
            ws,
            visual_id=opts.receipt,
            verdict=opts.verdict,
            reviewer_provider=reviewer,
            reviewer_model=opts.model,
            author_provider=author,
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

    # status
    rec = receipts.latest_visual_receipt(
        config,
        ws,
        repo=repo_rel,
        tree_sha=getattr(opts, "tree_sha", ""),
        visual_id=getattr(opts, "receipt", ""),
    )
    if as_json:
        print(json.dumps({"workspace": str(ws), "receipt": rec}, indent=2))
    else:
        print(ui_proof.format_visual_receipt_text(rec))
    return 0
