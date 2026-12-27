"""The harness command-line tool. A command receives only its own arguments."""

import json
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from importlib import import_module
from io import TextIOWrapper

from harness_core import paths
from harness_core.errors import HarnessError, value_free_main

from . import gone

_PRIMARY_COMMANDS = {
    "brief": ("harness_cli.radar", "run_brief"),
    "radar": ("harness_cli.radar", "run_radar"),
    "work": ("harness_cli.workflow", "run_work"),
    "verify": ("harness_cli.radar", "run_verify_changed"),
    "land-check": ("harness_cli.radar", "run_land_check"),
    "lock": ("harness_cli.workflow", "run_lock"),
    "migration": ("harness_cli.workflow", "run_migration"),
    "doctor": ("harness_cli.onboarding", "doctor_main"),
}

_UTILITY_COMMANDS = {
    "older": ("harness_cli.older", "run"),
    "desk": ("harness_cli.desk", "run"),
    "readings": ("harness_cli.readings", "run"),
    "handed": ("harness_cli.handed", "run"),
    "ui": ("harness_cli.workflow", "run_ui"),
    "consult": ("harness_cli.workflow", "run_consult"),
    "roster": ("harness_cli.roster", "run"),
    "run": ("harness_cli.room", "run"),
    "live": ("harness_cli.live", "run"),
    "machines": ("harness_cli.room", "machines"),
    "disk": ("harness_cli.disk", "run"),
    "move": ("harness_cli.move", "run"),
    "copies": ("harness_cli.copies", "run"),
    "where": ("harness_cli.where", "run"),
    "reach": ("harness_cli.reach", "run"),
    "bench": ("harness_cli.bench", "run"),
    "numbers": ("harness_cli.numbers", "run"),
    "routes": ("harness_cli.workflow", "run_routes"),
    "stats": ("harness_cli.workflow", "run_stats"),
    "eval": ("harness_cli.workflow", "run_eval"),
    "vault": ("harness_cli.vault", "run"),
    "creds": ("harness_cli.creds", "run"),
    "leak": ("harness_cli.leak", "run"),
    "scale": ("harness_cli.scale", "run"),
    "skills": ("harness_cli.skills", "run"),
    "gc": ("harness_cli.radar", "run_gc"),
    "sensors": ("harness_cli.radar", "run_sensors"),
    "onboard": ("harness_cli.onboarding", "onboard_main"),
    "rules": ("harness_cli.rules", "main"),
    "history": ("harness_cli.history", "run"),
    "commits": ("harness_cli.commits", "run"),
    "ways": ("harness_cli.ways", "run"),
    "tickets": ("harness_cli.tickets", "run"),
    "listener": ("harness_cli.listener", "run"),
    "reader": ("harness_cli.reader", "run"),
    "memory": ("harness_cli.memory", "run"),
}

_CORE_COMMANDS = {**_PRIMARY_COMMANDS, **_UTILITY_COMMANDS}

_COMPAT_COMMANDS = {
    "verify-changed": ("harness_cli.radar", "run_verify_changed"),
    "tk": ("harness_tickets.cli", "run"),
    "project": ("harness_cli.project", "run"),
    "release": ("harness_cli.version_out", "run"),
    "hooks": ("harness_cli.hooks", "run"),
    "compact": ("harness_cli.compact", "run"),
}

# Nobody types these. Another machine of the same owner starts them over ssh.
_BETWEEN_MACHINES = {
    "neighbours": ("harness_core.neighbours_meet", "serve"),
    "handed-there": ("harness_core.handed", "serve"),
    "places-there": ("harness_core.places_trip", "serve"),
    "rules-there": ("harness_cli.rules_bring", "serve"),
}

_COMMANDS = {**_CORE_COMMANDS, **_COMPAT_COMMANDS, **_BETWEEN_MACHINES}


def _usage() -> str:
    primary = ",".join(_PRIMARY_COMMANDS)
    compat = ",".join(_COMPAT_COMMANDS)
    return (
        f"usage: harness {{{primary},...}} ...\n"
        f"\n"
        f"Core autonomous workflow:\n"
        f"  brief       Compact (<10-line) situational project brief for session start\n"
        f"  radar       Live git-aware cross-worktree claims, collisions, and advisory hooks\n"
        f"  work        Unified Colophon work-item lifecycle (start, show, status, verify, submit, done, sync)\n"
        f"  verify      Changed-files verification with deterministic Tree-SHA receipts (alias: verify-changed)\n"
        f"  land-check  Whether changed files can go onto the line: rules, secrets, clashes and what has not been run\n"
        f"  lock        Atomic cross-worktree singleton resource locks (status/list, acquire, release, prune)\n"
        f"  migration   Atomic cross-worktree Alembic revision allocator (status/list, next, release, mark-landed)\n"
        f"  doctor      Environment, skills, T3, and workspace readiness audit (--workspace, --fix)\n"
        f"\n"
        f"Utilities & inspection:\n"
        f"  older       Known faults by ticket (KEY, group, no, mended, add)\n"
        f"  desk        One line for each unit on the desk of its lead, and what cannot wait (say, answer, take, close), and who reads what is ready (plan, stop), and what became of the words of the owner (open, note)\n"
        f"  readings    How long hand-ins waited until a reader looked at them, what for, and which wait now\n"
        f"  handed      Start a command here or on another machine, and its end comes back by itself (run, stop, show)\n"
        f"  ui          Put a finished walk on Colophon (publish, status), and pages, pictures and verdicts for a reader (routes, attach, record)\n"
        f"  consult     Pick an opposite-provider reviewer target (`delegate_task` JSON) & architecture-grounded review brief\n"
        f"  roster      List T3 model lines and usage or resolve a line to a delegate_task target\n"
        f"  run         Wait for room on this machine, then run a command in a service that ends all of it\n"
        f"  live        What of this project is live, what is ready, what is on its way, and what went back and why (go, yes, no)\n"
        f"  machines    Who has room on this machine, who waits, and what is idle\n"
        f"  disk        Who has taken the disk of this machine, and in how many days it is full (look, hourly)\n"
        f"  move        Take a thread or a project to another machine, or see what stands where and what is on its way\n"
        f"  copies      Keep all unfinished work of this machine as text that anyone can open, with a list of what is missing\n"
        f"  commits     Every commit goes to one place by itself: what is there, and send it now (status, send)\n"
        f"  ways        Go the main ways of this project on the old and on the new version, and say what is different (run)\n"
        f"  tickets     What a ticket would show now of the work on it, and what hasn't arrived there (show, leave, take)\n"
        f"  listener    What our own checks cost for each step of an agent, and what each of our texts costs and changes (status, texts)\n"
        f"  reader      Ends of turns that a fresh model has read in the person's place, what it cost and what came of it\n"
        f"  where       Show the places of a program that a few words are about, with their code (--show FILE:NAME, --parts)\n"
        f"  reach       Show the places most like those that a piece of work has changed, so that no door is forgotten\n"
        f"  bench       Try a change of the harness on work that really happened, before any agent gets it (collect, label, try, check-the-judge, halves)\n"
        f"  numbers     Whether each project gets better, in four numbers of all machines, and which version made one worse (why, did)\n"
        f"  routes      Zero-boot pure AST route & prefix map (FastAPI, Next.js, Express/Hono; supports --ref)\n"
        f"  stats       Telemetry scoreboard (per-rule AST self-heal, p50/p95 verify, receipts, watchdog, work)\n"
        f"  eval        Calibrate sensor/rubric evals and capture real git fixes (--from-git-fix [--commit])\n"
        f"  sensors     Fast architectural AST sensors with actionable fix hints\n"
        f"  gc          Workspace & state hygiene audit and safe cleanup (--fix)\n"
        f"  leak        Scan diffs, files, or ranges for secrets and private names\n"
        f"  vault       What a person has given once: passwords, keys and facts, used by name on every machine and never shown\n"
        f"  creds       The store of this machine behind the vault\n"
        f"  scale       Advisory-only scale-architect hooks (zero PreToolUse blocks)\n"
        f"  skills      Validate and sync skills across Claude, Codex, and Antigravity\n"
        f"  onboard     Sync validated skills (--pin-checkout, --workspace)\n"
        f"  rules       The person's general rules, one source for all providers and machines (say, why, show, back, bring, night)\n"
        f"  history     Find what was said in T3, Codex and Claude, kept as plain text every night (find, status, write, forget, nightly)\n"
        f"  memory      Find dated notes by asking, record and retire them (find, status, add, retire)\n"
        f"\n"
        f"Compatibility / opt-in: {{{compat}}}\n"
        f"Which version this is: harness --version"
    )


def _called(argv: Sequence[str]) -> None:
    """Somebody needs this command. The time of its file is that of the last call, to the hour. `since` is when it began."""
    from harness_core import files, paths

    with suppress(HarnessError, OSError):
        if (its := paths.resolve().state / "called").parent.is_dir() and {*argv[:1]} & _COMMANDS.keys() and not {"-h", "--help", "--dry-run"} & {*argv}:  # fmt: skip
            if not its.is_dir():
                files.ensure_private_dir(its, base=its.parent)
                (its / "since").touch()
            last = its / argv[0]
            if not last.is_file() or time.time() - last.stat().st_mtime > 3_600:
                last.touch()


def _dispatch(argv: Sequence[str]) -> int:
    if list(argv) == ["--version"]:
        from harness_core import installation, paths

        print("harness " + installation.version_said(paths.resolve()))
        return 0
    if list(argv[:2]) == ["land", "check"]:
        argv = ["land-check", *argv[2:]]
    if argv and argv[0] in gone.FIRST and (now := gone.said(argv)):
        if gone.for_a_hook():
            return 0
        print(now, file=sys.stderr)
        return 2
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
        module, function = "harness_guardd.ticket_read", "command"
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
    if module in {
        "harness_cli.radar",
        "harness_cli.workflow",
        "harness_cli.onboarding",
        "harness_cli.leak",
    }:
        from harness_core import workspace_policy

        with workspace_policy.command_scope():
            try:
                result = handler(argv[1:])
            except workspace_policy.InDoubt as exc:
                told = {"ok": False, "code": exc.code, "folder": exc.name}
                print(
                    json.dumps({**told, "message": exc.said})
                    if "--json" in argv
                    else f"{argv[0]}: BLOCKED ({exc.code}). {exc.said}"
                )
                return 3
    else:
        result = handler(argv[1:])
    if type(result) is not int:
        raise HarnessError("command_status_invalid")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    if argv is None:
        given = sys.argv[1:]
        # Without a home folder the command itself says so.
        with suppress(HarnessError):
            paths.look_as_an_agent()
    else:
        given = argv
    for stream in (sys.stdout, sys.stderr):
        # The name of a file need not be UTF-8, and printing it must not end the command.
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    status = value_free_main(lambda: _dispatch(given))
    if status != 2:
        _called(given)
    # 2 is a command that does not exist like this. And these two say it themselves.
    says_it = {"doctor", "onboard"}.intersection(given[:1])
    if status not in (0, 2, 130) and not says_it:
        value_free_main(_name_an_old_git)
    return status


def _name_an_old_git() -> None:
    """A call to Git can fail far below, where nobody asks which one it is."""
    from harness_core import git_version

    if old := git_version.too_old():
        print("harness: " + old, file=sys.stderr)
