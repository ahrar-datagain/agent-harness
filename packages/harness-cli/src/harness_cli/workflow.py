"""CLI commands for harness stats (telemetry scoreboard), harness eval, and harness task."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from harness_core import evals_api, paths, radar, sensors, tasks, telemetry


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
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = None if opts.all else _resolve_ws(opts.workspace, config)
    summary = telemetry.summarize(config, workspace=ws, days=opts.days)
    if opts.json:
        print(json.dumps(summary, indent=2))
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
        help="Relative path of a fixed file in the workspace (HEAD=bad_code, working tree=good_code).",
    )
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

    if action == "add-case":
        if opts.from_git_fix:
            bad_code, good_code = evals_api.extract_git_fix_pair(ws, opts.from_git_fix)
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
        print(f"evals: {status} ({len(report['results'])} case(s) from {cases_path})")
        for row in report["results"]:
            ok = row.get("passed", row.get("ok"))
            print(
                f"  [{'ok' if ok else 'FAIL'}] {row['id']} ({row.get('rule', 'rubric')})"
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
