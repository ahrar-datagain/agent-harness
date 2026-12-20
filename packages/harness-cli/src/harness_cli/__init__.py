"""The harness command-line tool. A command receives only its own arguments."""

import sys
from collections.abc import Sequence
from importlib import import_module

from harness_core.errors import HarnessError, value_free_main

_CORE_COMMANDS = {
    "radar": ("harness_cli.radar", "run_radar"),
    "brief": ("harness_cli.radar", "run_brief"),
    "verify-changed": ("harness_cli.radar", "run_verify_changed"),
    "land-check": ("harness_cli.radar", "run_land_check"),
    "land": ("harness_cli.workflow", "run_land"),
    "lock": ("harness_cli.workflow", "run_lock"),
    "migration": ("harness_cli.workflow", "run_migration"),
    "sensors": ("harness_cli.radar", "run_sensors"),
    "gc": ("harness_cli.radar", "run_gc"),
    "task": ("harness_cli.workflow", "run_task"),
    "stats": ("harness_cli.workflow", "run_stats"),
    "eval": ("harness_cli.workflow", "run_eval"),
    "team": ("harness_cli.team", "run"),
    "t3-sync": ("harness_cli.t3_sync", "run"),
    "leak": ("harness_cli.leak", "run"),
    "creds": ("harness_cli.creds", "run"),
    "scale": ("harness_cli.scale", "run"),
    "skills": ("harness_cli.skills", "run"),
    "doctor": ("harness_cli.onboarding", "doctor_main"),
    "onboard": ("harness_cli.onboarding", "onboard_main"),
    "rules": ("harness_cli.rules", "run"),
}

_COMPAT_COMMANDS = {
    "board": ("harness_core.publication", "board_main"),
    "status": ("harness_cli.status", "run"),
    "check": ("harness_cli.check", "run"),
    "project": ("harness_cli.project", "run"),
    "release": ("harness_cli.release_check", "run"),
    "decision": ("harness_cli.decision_verify", "run"),
    "records": ("harness_cli.records", "run"),
    "tk": ("harness_tickets.cli", "run"),
    "ux": ("harness_cli.ux", "run"),
    "hooks": ("harness_cli.hooks", "run"),
    "guard": ("harness_cli.guard", "run"),
    "compact": ("harness_cli.compact", "run"),
}

_COMMANDS = {**_CORE_COMMANDS, **_COMPAT_COMMANDS}


def _usage() -> str:
    core = ",".join(_CORE_COMMANDS)
    compat = ",".join(_COMPAT_COMMANDS)
    return (
        f"usage: harness {{{core}}} ...\n"
        f"\n"
        f"Core autonomous workflow:\n"
        f"  radar           Live git-aware shared-checkout claims, collisions, and advisory hooks\n"
        f"  brief           Compact (<10-line) situational project brief for session start / handoff\n"
        f"  verify-changed  Changed-files-only fast backpressure (AST sensors + lint + typecheck + mapped tests)\n"
        f"  land-check      Pre-landing check (collisions, leaks, AST sensors, --review-packet, safe git add)\n"
        f"  land            Deterministic Lead landing pipeline for worktree branches (conflicts, Alembic re-chain, leaks)\n"
        f"  lock            Atomic cross-worktree singleton resource locks (e.g. qa-deploy)\n"
        f"  migration       Atomic cross-worktree Alembic revision slot allocator and ledger\n"
        f"  sensors         Fast architectural AST sensors with actionable fix hints\n"
        f"  gc              Continuous workspace hygiene audit and safe cleanup (--fix)\n"
        f"  task            Lightweight structured task graph (ready frontier, deps, atomic claims, verify proof)\n"
        f"  stats           Local scoreboard (AST whisper self-heal rate, verify latency, land-check & tasks)\n"
        f"  eval            Calibrate sensor/rubric evals and capture real bug fixes (--from-git-fix)\n"
        f"  team            Project coordination board, inbox, and auto-forwarding\n"
        f"  t3-sync         Verify or self-heal the T3 delivery bridge for the installed T3 version\n"
        f"  leak            Scan diffs, files, or ranges for secrets and private names\n"
        f"  creds           Scoped ephemeral sealed credentials vault\n"
        f"  scale           Advisory-only scale-architect reminders (zero PreToolUse blocks)\n"
        f"  skills          Validate and sync skills across Claude, Codex, and Antigravity\n"
        f"  doctor          Read-only environment, skills, and T3 delivery bridge health check\n"
        f"  onboard         Sync validated skills and team rules (--pin-checkout for any cwd)\n"
        f"  rules           Verify shared rule files\n"
        f"\n"
        f"Compatibility / opt-in: {{{compat}}}"
    )


def _dispatch(argv: Sequence[str]) -> int:
    if not argv or argv[0] not in _COMMANDS:
        help_requested = bool(argv and argv[0] in ("-h", "--help"))
        stream = sys.stdout if help_requested else sys.stderr
        print(
            _usage()
            if help_requested
            else "usage: harness {" + ",".join(_CORE_COMMANDS) + "} ...",
            file=stream,
        )
        return 0 if help_requested else 2
    module, function = _COMMANDS[argv[0]]
    if argv[0] == "tk" and len(argv) > 1 and argv[1] in ("refresh", "current"):
        module, function = "harness_guardd.ticket_gate", "command"
    if (
        argv[0] == "tk"
        and len(argv) > 1
        and argv[1]
        in (
            "brief",
            "handoff",
            "deadlines",
            "artifacts",
            "inbox",
            "progress",
            "coverage",
            "investigation",
        )
    ):
        module, function = "harness_guardd.ticket_share", "command"
    try:
        command = import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        raise HarnessError(argv[0] + "_unavailable") from None
    handler = getattr(command, function, None)
    if not callable(handler):
        raise HarnessError(argv[0] + "_unavailable")
    result = handler(argv[1:])
    if type(result) is not int:
        raise HarnessError("command_status_invalid")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    return value_free_main(lambda: _dispatch(sys.argv[1:] if argv is None else argv))
