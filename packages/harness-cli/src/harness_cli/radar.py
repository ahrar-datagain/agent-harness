"""CLI commands for live shared-checkout radar, auto-brief, and safe landing checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import time
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Final, cast

from harness_core import (
    change_shown,
    code_rules,
    comments,
    gc,
    needs,
    parity,
    paths,
    radar,
    screen,
    sensors,
    verify,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.guard import settings

from . import private_list, review_hooks


def hook_entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("radar", event, root, is_codex, acp)


def waiting_entry(
    event: str, root: Path, is_codex: bool, acp: bool = False
) -> settings.Registration:
    return review_hooks.entry("waiting", event, root, is_codex, acp)


_CHANGING: Final = (
    *("environment", "thread", "link", "title", "machine", "state", "finished"),
    "places",
)


def _resolve_ws(explicit: Path | None, config: paths.HarnessPaths) -> Path:
    if explicit is not None:
        return explicit.resolve()
    return radar.resolve_workspace()


def names_typed(
    ws: Path, names: Sequence[str] | None, named: Path | None = None
) -> list[str]:
    """File names as somebody has typed them, each named from the workspace.

    A name belongs to the folder where it is typed, and only if it isn't there to the workspace. Of a new or deleted file
    its folder tells which. Whoever has `named` the workspace names the files from there.
    """
    here = Path.cwd()
    if named is not None or not here.is_relative_to(ws):
        here = ws

    def local(name: str) -> bool:
        if here == ws or not name.strip() or os.path.isabs(name):
            return False
        there = ws / name
        if (here / name).exists() or there.exists():
            return (here / name).exists()
        return (here / name).parent.exists() or not there.parent.exists()

    def typed(name: str) -> str:
        own = local(name)
        at = os.path.join(here if own else ws, name)
        way = radar.led_out(at)
        return os.path.relpath(way, ws) if own or way != at else name

    return [*map(typed, names or ())]


# A command of ours in a line, up to where its own words begin. The proof check ends a
# sentence with its command and puts no quotes around it.
_NAMED: Final = re.compile(
    r"(`harness (?:work|verify(?:-changed)?|land|consult|ui|radar)|\b[Rr]un harness verify(?:-changed)?)(?= )"
    r"(?![^`]*--workspace)"
)
# A command on its own. A note in it can hold anything, a quote too.
_ALONE: Final = re.compile(
    r"\A(harness (?:work|verify(?:-changed)?|land|consult|ui|radar))(?= )(?!.*--workspace)",
    re.DOTALL,
)
# The members of a result whose text this program wrote. Titles, notes, a reviewer's
# words and what a test printed are somebody else's, and stay as they are.
_OUR_LINES: Final = frozenset(
    {
        *("reasons", "message", "hint", "fix", "warnings", "elsewhere", "not_closed"),
        *("command", "commands", "next", "next_command", "not_tested"),
        *("deployment_pending", "not_judged_here", "gaps", "closed_item"),
    }
)


def typed_here[T](value: T, ws: Path, config: paths.HarnessPaths) -> T:
    """A line or a result as it is printed: each command in it is for this workspace.

    What is stored names no folder, so a line has none. The person who reads it can have
    asked about another workspace than the one they are in, and there the command would
    act on theirs. Every command that prints such lines passes them through here.
    """
    if radar.resolve_workspace() == ws:
        return value
    option = shlex.quote(f"--workspace={ws}")

    def said(part: Any, ours: bool) -> Any:
        if isinstance(part, str):
            if not ours:
                return part
            command = _ALONE if part.startswith("harness ") else _NAMED
            return command.sub(lambda m: f"{m[1]} {option}", part)
        if isinstance(part, Mapping):
            rows = cast(Mapping[str, Any], part)
            return {name: said(row, name in _OUR_LINES) for name, row in rows.items()}
        if isinstance(part, list | tuple):
            return [said(row, ours) for row in cast(Sequence[Any], part)]
        return part

    return cast(T, said(value, True))


def run_radar(argv: Sequence[str]) -> int:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--workspace",
        dest="sub_workspace",
        type=Path,
        default=None,
        help="Workspace root (auto-detected by default).",
    )
    sub_common.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=False,
        help="Print JSON output.",
    )

    cli = argparse.ArgumentParser(
        prog="harness radar",
        description="Live git-aware cross-worktree radar: track active thread claims, collisions, drift, locks, and dirty hotspots.",
    )
    cli.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Workspace root (auto-detected by default).",
    )
    cli.add_argument(
        "--json", action="store_true", default=False, help="Print JSON output."
    )
    cli.add_argument(
        "--check",
        action="store_true",
        help="Exit 3 on unowned leftovers or collisions.",
    )
    sub = cli.add_subparsers(dest="action")

    status_p = sub.add_parser(
        "status",
        parents=[sub_common],
        help="Show active threads, claimed files, collisions, drift, and dirty hotspots.",
    )
    status_p.add_argument("--check", dest="sub_check", action="store_true")
    threads_p = sub.add_parser(
        "threads",
        parents=[sub_common],
        help="Every open T3 thread on every machine that works in these repositories, and what it changes.",
    )
    threads_p.add_argument(
        "--all", action="store_true", help="The threads of every project."
    )
    pulls_p = sub.add_parser(
        "pulls",
        parents=[sub_common],
        help="Our own open pull requests of this project that somebody has forgotten.",
    )
    pulls_sub = pulls_p.add_subparsers(dest="pulls_action")
    leave_p = pulls_sub.add_parser(
        "leave", help="Say nothing more of these. It is kept here and not on GitHub."
    )
    leave_p.add_argument("urls", nargs="+", metavar="URL")
    until = leave_p.add_mutually_exclusive_group(required=True)
    until.add_argument("--until", metavar="YYYY-MM-DD", help="To the end of that day.")
    until.add_argument("--for-good", action="store_true")
    again_p = pulls_sub.add_parser("again", help="Speak of these again.")
    again_p.add_argument("urls", nargs="+", metavar="URL")
    who_p = sub.add_parser(
        "who",
        parents=[sub_common],
        help="Show owners for specific paths (or full status when no paths given).",
    )
    who_p.add_argument(
        "paths", nargs="*", help="Optional path(s) to look up active Radar owners for."
    )
    who_p.add_argument(
        "--commit",
        nargs="+",
        default=[],
        help="Where these commits were made, on which branches they lie and who handed them in. A range works too, such as origin/main..abc1234, and MACHINE:BRANCH for a branch of another machine.",
    )
    who_p.add_argument(
        "--work",
        default="",
        metavar="ITEM",
        help="With --commit: the item that asks. Its own lines are marked.",
    )
    who_p.add_argument(
        "--get",
        action="store_true",
        help="With --commit: bring these commits here from the shared place, whole and each under a name of its own. No branch and no file changes.",
    )

    claim = sub.add_parser(
        "claim",
        parents=[sub_common],
        help="Claim one or more workspace paths for this thread.",
    )
    claim.add_argument(
        "paths", nargs="+", help="Relative or absolute paths inside the workspace."
    )
    claim.add_argument(
        "--goal", default="", help="Short 1-line goal for peer visibility."
    )

    rel = sub.add_parser(
        "release",
        parents=[sub_common],
        help="Release claimed paths (or all claims for this thread).",
    )
    rel.add_argument(
        "paths", nargs="*", help="Specific paths to release; omit to release all."
    )
    rel.add_argument(
        "--thread", help="Release claims for a specific thread ID instead of current."
    )

    sub.add_parser("prune", parents=[sub_common], help="Remove expired radar claims.")
    drop_p = sub.add_parser(
        "drop",
        help="Take a message that you have read and done out of your own queue in T3. Nobody is told that you were stopped.",
    )
    drop_p.add_argument("run", metavar="RUN", help="Its number, as it stood below it.")

    cfg_cmd = sub.add_parser(
        "config",
        parents=[sub_common],
        help="View or update per-workspace radar settings.",
    )
    cfg_cmd.add_argument(
        "--lease-minutes",
        type=int,
        help="Inactivity lease expiry in minutes (5-10080).",
    )
    cfg_cmd.add_argument(
        "--scratch-warn-mb",
        type=int,
        help="/dev/shm warning threshold in MB (16-65536).",
    )
    toggle = cfg_cmd.add_mutually_exclusive_group()
    toggle.add_argument(
        "--enable",
        action="store_true",
        help="Enable radar advisory hooks in this workspace.",
    )
    toggle.add_argument(
        "--disable",
        action="store_true",
        help="Disable radar advisory hooks in this workspace.",
    )
    hooks_cmd = sub.add_parser(
        "hooks",
        help="Manage advisory-only (zero PreToolUse) radar hooks across Claude, Codex, and Antigravity.",
    )
    hsub = hooks_cmd.add_subparsers(dest="hook_action", required=True)
    for name in ("show", "add", "status", "remove"):
        hp = hsub.add_parser(name)
        hp.add_argument("--agent", choices=("claude", "codex", "antigravity"))
        if name in ("add", "remove"):
            hp.add_argument("--dry-run", action="store_true")

    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    action = opts.action or "status"
    ws_arg = getattr(opts, "sub_workspace", None) or opts.workspace
    as_json = bool(opts.json or getattr(opts, "sub_json", False))

    check = bool(opts.check or getattr(opts, "sub_check", False))
    if check and action != "status":
        cli.error("--check applies to radar status only")
    if action == "hooks":
        hook_opts = argparse.Namespace(
            action=opts.hook_action,
            agent=opts.agent,
            dry_run=getattr(opts, "dry_run", False),
        )
        first = review_hooks.manage("radar", hook_entry, hook_opts, config)
        second = review_hooks.manage("waiting", waiting_entry, hook_opts, config)
        return max(first, second)

    ws = _resolve_ws(ws_arg, config)
    actor = radar.current_actor()

    if action == "threads":
        from harness_core import neighbours_list, threads

        now = time.time()
        found = neighbours_list.listing(config.state, None if opts.all else ws, now)
        if as_json:
            print(json.dumps(found))
        else:
            lines = neighbours_list.lines_of(found, now)
            none = (
                "No thread has been read yet." if threads.machine() else "No T3 here."
            )
            print("\n".join(lines) or none)
        return 0

    if action == "pulls":
        from harness_core import pulls

        now = time.time()
        found = pulls.of_project(config.state, ws)
        if opts.pulls_action:
            if trouble := found.get("trouble"):
                cli.error(trouble)
            known = {row["url"] for key in ("rows", "left") for row in found.get(key, ())}  # fmt: skip
            if unknown := [url for url in opts.urls if url not in known]:
                cli.error(
                    f"no forgotten pull request of this project: {' '.join(unknown)}. `harness radar pulls` has them."
                )
            ends = 0.0
            if opts.pulls_action == "leave":
                try:
                    ends = pulls.end_of(opts.until) if opts.until else pulls.FOR_GOOD
                except ValueError:
                    cli.error(
                        f"no day such as 2027-01-15, and for ever is --for-good: {opts.until}"
                    )
                if ends <= now:
                    cli.error(f"that day is over: {opts.until}")
            try:
                pulls.leave(config.state, opts.urls, ends, now)
            except ValueError:
                cli.error(
                    f"{pulls.left_file(config.state)} is damaged. Repair it, or remove it if nothing in it matters."
                )
            found = pulls.of_project(config.state, ws)
        print(json.dumps(found) if as_json else "\n".join(pulls.listing(found, now)))
        return 0

    if action == "claim":
        claimed, collisions = radar.claim_paths(
            config,
            ws,
            actor,
            names_typed(ws, opts.paths, ws_arg),
            goal=opts.goal,
            source="manual",
        )
        out: dict[str, Any] = {
            "workspace": str(ws),
            "thread_id": actor.thread_id,
            "claimed": claimed,
            "collisions": [
                {
                    "path": c.path,
                    "thread_id": c.thread_id,
                    "provider": c.provider,
                    "goal": c.goal,
                }
                for c in collisions
            ],
        }
        if as_json:
            print(json.dumps(out))
        else:
            print(f"Claimed {len(claimed)} path(s) for {actor.thread_id} in {ws.name}.")
            if collisions:
                print("WARNING — active peer collisions (steer owner to coordinate):")
                for c in collisions:
                    goal = f" ({c.goal})" if c.goal else ""
                    print(f"  ! {c.path} -> {c.thread_id}{goal}")
        return 3 if collisions else 0

    if action == "release":
        target_thread = opts.thread or actor.thread_id
        names = names_typed(ws, opts.paths, ws_arg)
        removed = radar.release_paths(config, ws, target_thread, names or None)
        if as_json:
            print(
                json.dumps(
                    {
                        "workspace": str(ws),
                        "thread_id": target_thread,
                        "released": removed,
                    }
                )
            )
        else:
            print(f"Released {removed} claim(s) for {target_thread} in {ws.name}.")
        return 0

    if action == "prune":
        removed = radar.prune_expired(config, ws)
        if as_json:
            print(json.dumps({"workspace": str(ws), "pruned": removed}))
        else:
            print(f"Pruned {removed} expired claim(s) in {ws.name}.")
        return 0

    if action == "config":
        enabled_arg: bool | None = None
        if opts.enable:
            enabled_arg = True
        elif opts.disable:
            enabled_arg = False
        saved = radar.configure(
            config,
            ws,
            lease_minutes=opts.lease_minutes,
            scratch_warn_mb=opts.scratch_warn_mb,
            enabled=enabled_arg,
        )
        if as_json:
            print(json.dumps({"workspace": str(ws), "settings": saved}))
        else:
            print(
                f"Radar settings ({ws.name}): enabled={saved['enabled']} "
                f"lease_minutes={saved['lease_minutes']} scratch_warn_mb={saved['scratch_warn_mb']}"
            )
        return 0

    if action == "drop":
        from harness_core import waiting

        good, line = waiting.drop(opts.run)
        print(line)
        return 0 if good else 1

    if action == "who" and (opts.commit or opts.work or opts.get):
        from harness_core import screen, shared_get, who_has

        if opts.paths or not opts.commit:
            cli.error("--commit takes commits alone, and --work goes with it")
        words = shared_get.words_of(config, opts.commit)
        if opts.get and any(".." in word for word in words):
            cli.error("--get takes no range. The last commit of it brings the others")
        try:
            found = who_has.listing(config, ws, words, opts.work)
        except HarnessError as exc:
            if exc.code != "work_item_not_found":
                raise
            cli.error(f"there is no item {opts.work!r} in this workspace")
        there = shared_get.ask(config, ws, found, words, opts.get)
        found["there"] = there
        open_ = bool(found["unread"] or found["shut"])
        if there:
            known = {word for repo in there["repos"] for word in repo["ends"]}
            known |= {*(there["got"] or ())}
            found["unknown"] = [one for one in found["unknown"] if one not in known]
            open_ |= bool(there["why"] or there["unread"] or there["shut"])
        if found["unknown"]:
            from harness_core import in_hand

            found["is"] = in_hand.beside(config.state, found["unknown"], ws, time.time())  # fmt: skip
        if as_json:
            print(json.dumps(screen.data({"workspace": str(ws), **found})))
        else:
            lines = who_has.lines_of(found)
            lines += shared_get.lines_of(there, ws) if there else []
            print("\n".join(lines + found.get("is", [])))
        missing = (
            found["unknown"] or opts.get and not (there and {*words} <= {*there["got"]})
        )
        return 1 if missing or open_ else 0

    who_paths = names_typed(ws, getattr(opts, "paths", None), ws_arg)
    if action == "who" and who_paths:
        claims, _ = radar.active_claims(config, ws)
        holders_by_actor, _ = radar.reported_claims(claims)
        by_path: dict[str, list[radar.ClaimRecord]] = {}
        for c in holders_by_actor:
            by_path.setdefault(c.path, []).append(c)
        from harness_core import neighbours, neighbours_list

        everywhere = neighbours_list.listing(config.state, ws, time.time())
        results: list[dict[str, Any]] = []
        for raw in who_paths:
            norm = radar.normalize_claim_path(ws, raw) or raw
            around = (norm, *map(str, PurePosixPath(norm).parents))
            holders = [one for at in around for one in by_path.get(at, [])]
            changing = neighbours_list.holding(everywhere, ws, norm)
            results.append(
                {
                    "path": norm,
                    "holders": [
                        {
                            "thread_id": h.thread_id,
                            "provider": h.provider,
                            "goal": h.goal,
                            "source": h.source,
                            "claimed": h.path,
                        }
                        for h in holders
                    ],
                    "changing": [
                        {key: row[key] for key in _CHANGING} for row in changing
                    ],
                }
            )
        if as_json:
            print(json.dumps({"workspace": str(ws), "paths": results}))
        else:
            for row in results:
                holders_list = cast(list[dict[str, Any]], row["holders"])
                if not holders_list:
                    print(f"  {row['path']}: unclaimed")
                else:
                    desc = ", ".join(
                        f"{h['thread_id']} ({h['provider']}"
                        + (
                            f", has {h['claimed']}/)"
                            if h["claimed"] != row["path"]
                            else ")"
                        )
                        for h in holders_list
                    )
                    print(f"  {row['path']}: {desc}")
                for one in cast(list[dict[str, Any]], row["changing"]):
                    where = ", ".join(one["places"]) or "the file"
                    way = neighbours.send(
                        one["environment"], one["thread"], one["state"]
                    )
                    way = "finished, don't write there" if one["finished"] else way
                    print(
                        f"    {neighbours.called(one)} on {one['machine']} changes {where} · {way}"
                    )
        return 0

    snap = radar.snapshot(config, ws, self_thread=actor.thread_id, compare_topics=check)
    if as_json:
        if not check:
            snap["leftovers"] = parity.display_snapshot(snap["leftovers"])
        print(json.dumps(snap))
    else:
        print(radar.format_radar_text(snap))
    return 3 if check and (snap["collisions"] or not snap["leftovers"]["ready"]) else 0


def run_brief(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness brief",
        description="Print a compact (<10-line) situational brief for the current workspace.",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    cli.add_argument(
        "--quiet-if-clean",
        action="store_true",
        help="Emit nothing if there are no active peers, collisions, warnings, or large dirty buildup.",
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    text, data = radar.build_brief(
        config,
        ws,
        self_thread=actor.thread_id,
        quiet_if_clean=opts.quiet_if_clean,
    )
    if opts.json:
        data["leftovers"] = parity.display_snapshot(data["leftovers"])
        print(json.dumps({"brief": text, "snapshot": data}))
    elif text:
        print("\n".join(filter(None, (text, needs.told(ws)))))
        radar.shown(config, data)
    return 0


def _print_findings(report: dict[str, Any], named: Path | None) -> None:
    """Few findings of a rule one by one, and first. Many of them get one line, so that all of it fits on a screen."""
    rows: dict[str, list[dict[str, Any]]] = {}
    for kind in ("leak", "format", "lint", "sensor", "older"):
        for one in report["leak_hits" if kind == "leak" else f"{kind}_findings"]:
            rule = kind if kind in ("leak", "older") else str(one["rule"])
            rows.setdefault(rule, []).append(one)
            if rule == comments.RULE and not report["comments_can_go"]:
                rows[rule][-1] = one | {"fix": comments.BY_HAND}
    room, many = 10, list[str]()
    for rule in sorted(rows, key=lambda rule: (rule == "older", len(rows[rule]))):
        its = rows[rule]
        alone = len(its) <= min(5, room)
        room -= len(its) if alone else 0
        says = [f" — {one['message']}\n    fix: {one['fix']}" if one.get("message") else "" for one in its]  # fmt: skip
        if alone:
            for one, more in zip(its, says, strict=True):
                col = f":{one['col']}" if "col" in one else ""
                what = f" ({one.get('rule') or one.get('pattern')})" if rule in ("leak", "older") else ""  # fmt: skip
                print(f"  [{rule}] {one['path']}:{one['line']}{col}{what}{more}")
            continue
        found = [(str(one["path"]), int(one["line"])) for one in its]
        files = sorted({path for path, _ in found})
        said = says[0] if len({*says}) == 1 else says[0].replace(" — ", " — the first: ", 1)  # fmt: skip
        if rule == comments.RULE:
            said = f"\n    {comments.KEEP}\n    fix: {_comments_out(report, files, len(its), named)}"
        many.append(f"  [{rule}] {len(its)} in {len(files)} file{'s' if len(files) > 1 else ''}: {code_rules.places(found)}{said}")  # fmt: skip
    print("\n".join(many[:12]), end="\n" if many else "")
    if len(many) > 12:
        print(f"  … and {len(many) - 12} more rules: `--json` has them all")


def _comments_out(
    report: dict[str, Any], files: list[str], count: int, named: Path | None
) -> str:
    """The call that takes these comments out, with their number if it needs that, as it has to be typed here."""
    ws, here = Path(report["workspace"]), Path.cwd()
    at = ws if named or not here.is_relative_to(ws) else here
    if not (going := report["comments_can_go"]):
        return comments.BY_HAND
    call = comments.command((os.path.relpath(ws / one, at) for one in files), going)
    left = f" {going} of them go, the others only by hand." if going < count else ""
    return typed_here(f"{call}{left}", ws, paths.resolve())


def _json(report: dict[str, Any]) -> str:
    """Each sentence once, by its rule. The findings only say where."""
    says: dict[str, dict[str, Any]] = {}

    def short(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for one in rows:
            its = {k: one[k] for k in ("message", "fix") if k in one}
            same = its and says.setdefault(str(one["rule"]), its) == its
            found.append({k: v for k, v in one.items() if k not in its} if same else one)  # fmt: skip
        return found

    lists = ("sensor_findings", "older_findings", "actionable_failures")
    brief = {k: short(v) if k in lists else v for k, v in report.items()}
    if (receipt := report.get("receipt")) and "sensor_findings" in receipt:
        brief["receipt"] = receipt | {"sensor_findings": short(receipt["sensor_findings"])}  # fmt: skip
    return json.dumps({"rules": says, **brief})


def _print_deleted(report: dict[str, Any]) -> None:
    """The old comments that `--fix` has taken out, for whoever has never read them. At most a screen of them."""
    old = report["deleted_old_comments"]
    if not old:
        return
    print("  Old comments that are gone now. Read them. What the code can't say goes into a name, or into one line with a link:")  # fmt: skip
    room, ws = 30, Path(report["workspace"])
    for n, one in enumerate(old):
        text = str(one["text"]).split("\n")
        if (room := room - len(text)) < 0:
            files = [str(other["path"]) for other in old[n:]]
            for repo, its in verify.group_by_repo(ws, files).items():
                at = () if repo == Path.cwd() else ("-C", os.path.relpath(repo))
                call = ("git", *at, "diff", "HEAD", "--", *its)
                print(f"    … and more: `{shlex.join(call)}`")
            break
        print(f"    {one['path']}:{one['line']} " + "\n      ".join(text))


def _print_comparison(report: dict[str, Any], named: Path | None) -> None:
    print(f"  {report['older_count']} older finding(s)")
    for step in report.get("steps", []):
        if step.get("comparison") == "not compared":
            print(f"  [not compared] {step['repo']} / {step['name']}")
    for error in report["comparison_errors"]:
        print(f"  [unverified] {error}")
    for note in report["comparison_notes"]:
        print(f"  [note] {note}")
    _print_findings(report, named)


def _quick_files(
    workspace: Path, values: list[str], as_json: bool, *, explicit: bool
) -> list[str]:
    """Resolve shell paths from the invoking member before workspace normalization."""
    resolved: list[str] = []
    for value in names_typed(workspace, values, workspace if explicit else None):
        candidate = workspace / value
        if candidate.is_dir():
            hint = "Pass individual changed file paths. A folder may include unrelated edits."
        elif path := radar.normalize_claim_path(workspace, candidate):
            resolved.append(path)
            continue
        else:
            hint = "A supplied file path is invalid or outside the selected workspace."
        print(
            json.dumps({"ok": False, "status": "usage_error", "hint": hint})
            if as_json
            else hint
        )
        raise SystemExit(2)
    return resolved


def _print_input_notes(steps: list[dict[str, Any]]) -> None:
    for note in dict.fromkeys(
        step[key]
        for step in steps
        for key in ("reuse_error", "input_note")
        if key in step
    ):
        print(f"  [receipt] {note}")


def print_unproved(proof: dict[str, Any]) -> None:
    print(
        "  The verification result stands, but it cannot prove this tree. "
        + proof["message"]
    )


def print_strict_evidence(report: dict[str, Any]) -> None:
    _print_input_notes(report.get("steps", []))
    if note := report.get("strict_note"):
        print(f"  [strict] {note}")
    for failure in report.get("actionable_failures", []):
        if failure["rule"].startswith("strict."):
            print(
                f"  [{failure['rule']}] {failure['path']} — {failure['message']}\n    {failure['fix']}"
            )


@private_list.with_report
def run_land_check(scan: private_list.WorkspaceScan, argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness land-check",
        description="Pre-landing safety check for path-scoped commits with Tree-SHA receipt reuse.",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Paths to verify (defaults to this thread's active Radar claims).",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    cli.add_argument(
        "--strict",
        action="store_true",
        help="Enforce a passing verification receipt (running verify if needed) plus all AST/leak/collision gates.",
    )
    cli.add_argument(
        "--no-receipt",
        action="store_true",
        help="Skip Tree-SHA verification receipt reuse and re-scan directly.",
    )
    cli.add_argument(
        "--skip-sensors",
        action="store_true",
        help="Skip architectural AST sensors (run collisions + leak scan only).",
    )
    cli.add_argument(
        "--require-visual",
        action="store_true",
        help="Require a fresh Tree-SHA Visual Proof Receipt covering all affected default UI routes.",
    )
    cli.add_argument(
        "--review-packet",
        action="store_true",
        help="Emit a context-rich, architecture-grounded review packet for cross-provider critique.",
    )
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    workspace_policy.validate(ws)
    workspace_policy.settled(ws)
    report = radar.land_check(
        config,
        ws,
        actor,
        _quick_files(ws, opts.paths, opts.json, explicit=opts.workspace is not None),
        scan=scan,
        include_sensors=not opts.skip_sensors,
        review_packet=opts.review_packet,
        strict=opts.strict,
        use_receipt=not opts.no_receipt,
        require_visual=opts.require_visual,
    )
    if opts.review_packet:
        print_strict_evidence(report)
        if not report["targets"]:
            print(
                "No target paths provided and no active Radar claims for this thread.",
            )
            return 2
        if report["comparison_errors"]:
            print("Refusing to emit review packet, because these files could not be compared:")  # fmt: skip
            print("".join(f"  {screen.line(one)}\n" for one in report["comparison_errors"]), end="")  # fmt: skip
            return 3
        try:
            print(radar.build_review_packet(ws, report, rules=scan.for_agents(ws)))
        except change_shown.Held as exc:
            print("Refusing to emit review packet while leak hits are present. Fix leaks first:")  # fmt: skip
            for hit in exc.hits[:10]:
                where = f"{screen.name(str(hit['path']))}:{hit['line']}" if hit["line"] else screen.name(str(hit["path"]))  # fmt: skip
                print(f"  {where} ({hit['pattern']})")
            return 3
        return 0 if report["ok"] else 3
    if opts.json:
        print(_json(report))
    else:
        targets = cast(list[str], report["targets"])
        collisions = cast(list[dict[str, Any]], report["collisions"])
        leaks = cast(list[dict[str, Any]], report["leak_hits"])
        arch_hits = cast(list[dict[str, Any]], report.get("sensor_findings", []))
        scratch = cast(list[dict[str, Any]], report["scratch_warnings"])
        rcpt = cast(dict[str, Any] | None, report.get("receipt"))
        if not targets:
            print(
                "No target paths provided and no active Radar claims for this thread. "
                "Pass paths explicitly: harness land-check <path> ..."
            )
            return 2
        status = (
            "UNVERIFIED"
            if report["comparison_errors"]
            else "OK"
            if report["ok"]
            else "BLOCKED"
        )
        rcpt_tag = (
            f", receipt={rcpt['receipt_id']}{'[cached]' if rcpt.get('cached') else ''}"
            if rcpt
            else ""
        )
        print(
            f"land-check: {status} ({len(targets)} path(s), "
            f"{len(collisions)} peer collision(s), {len(leaks)} leak hit(s), "
            f"{len(arch_hits)} arch sensor hit(s), "
            f"{report['unrelated_dirty_count']} unrelated dirty file(s){rcpt_tag})"
        )
        _print_comparison(report, opts.workspace)
        print_strict_evidence(report)
        if rcpt and rcpt.get("unselected_importers") is not None:
            print(
                f"  [receipt] {rcpt['unselected_importers']} importing Python test file(s) outside that selection"
            )
        for col in collisions:
            peers = ", ".join(p["thread_id"] for p in col["peers"])
            print(f"  [collision] {col['path']} is claimed by active peer: {peers}")
        for one in report["calls"]["broken"][:10]:
            what = screen.line(f"{one['method']} {one['call_path']}".strip())
            print(
                f"  [call] {screen.name(one['file'])}:{one['line']} calls {what}. With this change the server has no such address."
            )
        if (more := len(report["calls"]["broken"]) - 10) > 0:
            print(f"  [call] … and {more} more")
        if report["calls"]["unread"]:
            print(f"  [call] Not compared: {report['calls']['unread']}")
        for step in cast(list[dict[str, Any]], report.get("steps", [])):
            if not step.get("ok"):
                print(
                    f"  [verify-FAIL] {step['repo']} / {step['name']} ({step['duration_ms']}ms)"
                )
        for miss in cast(list[str], report["missing"])[:10]:
            print(f"  [missing] {miss}")
        if scratch:
            top = scratch[0]
            print(
                f"  [scratch] {top['path']} ({top['size_mb']} MB, {top['age_hours']}h old)"
            )
        if report.get("consult_suggestion"):
            print(f"  [consult] {report['consult_suggestion']}")
        vp = cast(dict[str, Any] | None, report.get("visual_proof"))
        if vp:
            for w in cast(list[str], vp.get("warnings", []))[:6]:
                print(f"  [visual] {w}")
            for r in cast(list[str], vp.get("reasons", []))[:6]:
                print(f"  [visual-BLOCK] {r}")
        if report["ok"] and report["safe_git_add"]:
            print(f"Safe path-scoped stage: {report['safe_git_add']}")
    return 0 if report["ok"] else 3


def run_sensors(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness sensors",
        description="Run fast architectural AST sensors with actionable remediation hints.",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Paths to scan (defaults to current thread's Radar claims).",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    actor = radar.current_actor()
    if opts.paths:
        targets = sorted(
            {
                p
                for raw in names_typed(ws, opts.paths, opts.workspace)
                if (p := radar.normalize_claim_path(ws, raw)) is not None
            }
        )
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = radar.owned_paths(claims, radar.actor_ids(actor))
    if not targets:
        print("No target paths provided and no active Radar claims for this thread.")
        return 2
    findings = sensors.scan_paths(ws, targets)
    if opts.json:
        print(
            json.dumps(
                {
                    "ok": not findings,
                    "workspace": str(ws),
                    "targets": targets,
                    "findings": [f.to_dict() for f in findings],
                }
            )
        )
    else:
        if not findings:
            print(f"sensors: OK ({len(targets)} path(s), 0 findings)")
        else:
            print(f"sensors: {len(findings)} finding(s) across {len(targets)} path(s):")
            for f in findings:
                print(f"  [{f.rule}] {f.path}:{f.line} — {f.message}")
                print(f"    fix: {f.fix}")
    return 0 if not findings else 3


def _print_import_gaps(gaps: dict[str, Any], disabled: bool) -> None:
    if not gaps["incomplete"] and not gaps["count"]:
        return
    if gaps["incomplete"]:
        print("  [incomplete] Could not inspect " + ", ".join(gaps["incomplete"]))
    elif gaps["sources"]:
        print(
            f"  {gaps['count']} distinct importing Python test file(s) outside this selection"
        )
    if disabled and gaps["sources"]:
        print("  Omit --no-tests to run mapped tests.")
    for source, row in gaps["sources"].items():
        if row["count"]:
            remaining = row["count"] - len(row["tests"])
            more = f" ({remaining} more in --json)" if remaining else ""
            print(
                f"  [not selected] {source} has {row['count']} importing test file(s){more}"
            )
            print(f"    [verify.mappings] entry  {row['mapping']}")
    print("  " + gaps["limitations"])


def run_verify_changed(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness verify-changed",
        description="Changed-files-only fast verification loop with Tree-SHA receipts (AST sensors + lint + typecheck + mapped tests).",
    )
    cli.add_argument(
        "paths",
        nargs="*",
        help="Paths to verify (defaults to current thread's Radar claims).",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument(
        "--no-tests",
        action="store_true",
        help="Skip mapped unit tests (lint/typecheck/sensors only).",
    )
    cli.add_argument(
        "--no-cache",
        action="store_true",
        help="Force re-running all checks instead of reusing a fresh Tree-SHA receipt.",
    )
    cli.add_argument(
        "--no-flaky-retry",
        action="store_true",
        help="Disable 1x quarantine retry for known-flaky test steps.",
    )
    cli.add_argument(
        "--unmapped",
        action="store_true",
        help="List all source files with no selected tests across the workspace, without running checks.",
    )
    cli.add_argument(
        "--fix",
        action="store_true",
        help="Delete the comments that arch.comment names, then auto-format only the target files.",
    )
    cli.add_argument(
        "--comments",
        type=int,
        default=0,
        metavar="N",
        help="With --fix: delete the comments only if they are exactly so many. Needed above 200.",
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(list(argv))
    if opts.comments and not opts.fix:
        cli.error("--comments needs --fix")
    config = paths.resolve()
    ws = _resolve_ws(opts.workspace, config)
    if opts.unmapped:
        if (
            opts.paths
            or opts.no_tests
            or opts.no_cache
            or opts.no_flaky_retry
            or opts.fix
        ):
            cli.error("--unmapped accepts only --workspace and --json")
        from harness_core import unmapped

        inventory = unmapped.inventory(ws)
        if opts.json:
            print(json.dumps(inventory))
        else:
            print(f"{inventory['count']} source file(s) with no selected tests")
            for name in inventory["unmapped"]:
                print(f"  {name}")
            for repo in inventory["unread"]:
                print(f"NOT READ: {repo}. Its files are missing here.")
            print(inventory["limitations"])
        return 0
    actor = radar.current_actor()
    targets = _quick_files(
        ws, opts.paths, opts.json, explicit=opts.workspace is not None
    )
    report = verify.verify_changed(
        config,
        ws,
        actor,
        targets,
        run_tests=not opts.no_tests,
        fix_format=opts.fix,
        comments_named=opts.comments,
        use_cache=not opts.no_cache,
        retry_flaky=not opts.no_flaky_retry,
    )
    from harness_core import watchdog

    watchdog.remember_target(config, ws, actor)
    if opts.json:
        print(_json(report))
    else:
        if not report["targets"]:
            print(str(report.get("hint", "No target paths to verify.")))
            return 2
        status = "OK" if report["ok"] else str(report["status"]).upper()
        steps = cast(list[dict[str, Any]], report["steps"])
        arch_hits = cast(list[dict[str, Any]], report["sensor_findings"])
        cache_tag = " [receipt cached]" if report.get("cached") else ""
        rcpt_tag = (
            f", receipt={report['receipt_id']}" if report.get("receipt_id") else ""
        )
        print(
            f"verify: {status}{cache_tag} status={report['status']} ({len(report['targets'])} path(s), "
            f"{len(steps)} step(s), {len(arch_hits)} arch finding(s), {report['duration_ms']}ms{rcpt_tag})"
        )
        proof = report.get("verification_proof")
        if proof and proof["grade"] is None:
            print_unproved(proof)
        elif proof and proof["grade"] == "surroundings":
            print("  " + proof["message"])
        _print_comparison(report, opts.workspace)
        _print_import_gaps(report["import_gaps"], opts.no_tests)
        for fw in cast(list[str], report.get("flaky_warnings", [])):
            print(f"  [FLAKY] {fw}")
        _print_input_notes(steps)
        _print_deleted(report)
        for step in steps:
            mark = step.get("status", "passed" if step["ok"] else "failed")
            runtime = f" {step['runtime']}" if step.get("runtime") else ""
            print(
                f"  [{mark}] {step['repo']} / {step['name']} ({step['duration_ms']}ms){runtime}"
            )
            if not step["ok"] and step["output"]:
                for ln in str(step["output"]).splitlines()[:15]:
                    print(f"    {ln}")
        if report["status"] == "untested" and not opts.no_tests and (said := needs.tests_of(ws, report["targets"])):  # fmt: skip
            print(f"  {said}")
    if not report["targets"]:
        return 2
    if report["status"] == "timeout":
        return 124
    return 0 if report["ok"] else 3


def run_gc(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness gc",
        description="Continuous workspace & state garbage collection (read-only by default; safe cleanup with --fix).",
    )
    cli.add_argument(
        "--workspace", type=Path, help="Workspace root (auto-detected by default)."
    )
    cli.add_argument(
        "--worktrees",
        action="store_true",
        help="Inspect (and with --fix, safely remove) clean fully-merged linked worktrees.",
    )
    cli.add_argument(
        "--branches",
        action="store_true",
        help="Inspect (and with --fix, safely delete by expected commit) merged non-protected local branches.",
    )
    cli.add_argument(
        "--fix",
        action="store_true",
        help="Safely remove expired claims, dead >24h git locks, and (with --worktrees/--branches) merged worktrees/branches.",
    )
    cli.add_argument(
        "--check",
        action="store_true",
        help="Also exit 3 on drift from the cached remote line.",
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    cli.add_argument(
        "--scratch",
        action="store_true",
        help="With --fix, remove only stale unused directories with this workspace’s scratch prefix.",
    )
    opts = cli.parse_args(list(argv))
    if opts.scratch and not opts.fix:
        cli.error("--scratch requires --fix")
    config = paths.resolve()
    ws = opts.workspace or _resolve_ws(None, config)
    report = gc.run_gc(
        config,
        ws,
        apply=opts.fix,
        include_worktrees=opts.worktrees,
        include_branches=opts.branches,
        check_parity=opts.check,
        scratch=opts.scratch,
    )
    if opts.json:
        if not opts.check:
            report["leftovers"] = parity.display_snapshot(report["leftovers"])
        print(json.dumps(report))
    else:
        print(gc.format_gc_text(report))
    return 3 if (opts.check and not report["ok"]) or report.get("repair_failed") else 0
