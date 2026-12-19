"""The harness command-line tool. A command receives only its own arguments."""

import sys
from collections.abc import Sequence
from importlib import import_module

from harness_core.errors import HarnessError, value_free_main

_COMMANDS = {
    "doctor": ("harness_cli.onboarding", "doctor_main"),
    "onboard": ("harness_cli.onboarding", "onboard_main"),
    "rules": ("harness_cli.rules", "run"),
    "skills": ("harness_cli.skills", "run"),
    "leak": ("harness_cli.leak", "run"),
    "guard": ("harness_cli.guard", "run"),
    "hooks": ("harness_cli.hooks", "run"),
    "scale": ("harness_cli.scale", "run"),
    "ux": ("harness_cli.ux", "run"),
    "compact": ("harness_cli.compact", "run"),
    "board": ("harness_core.publication", "board_main"),
    "team": ("harness_cli.team", "run"),
    "creds": ("harness_cli.creds", "run"),
    "decision": ("harness_cli.decision_verify", "run"),
    "project": ("harness_cli.project", "run"),
    "release": ("harness_cli.release_check", "run"),
    "check": ("harness_cli.check", "run"),
    "status": ("harness_cli.status", "run"),
    "records": ("harness_cli.records", "run"),
    "tk": ("harness_tickets.cli", "run"),
}


def _dispatch(argv: Sequence[str]) -> int:
    if not argv or argv[0] not in _COMMANDS:
        help_requested = bool(argv and argv[0] in ("-h", "--help"))
        print(
            "usage: harness {" + ",".join(_COMMANDS) + "} ...",
            file=sys.stdout if help_requested else sys.stderr,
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
