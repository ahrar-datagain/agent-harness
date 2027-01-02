import argparse
import json
import time
from pathlib import Path
from typing import Final

from harness_core import neighbours, neighbours_place, paths
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS

from . import radar as radar_cli

ABOUT: Final = (
    "Ask this before you open a thread: who already changes these files or has the ticket, which machine has room, which"
    " model the roster gives this work, and the finished call. It starts nothing and keeps nothing."
)
_SAID: Final = {
    "place_no_list": "The list of who works where is not there yet. The next edit or turn of a T3 thread on this machine makes it.",
    "place_no_project": "There is no repository with a commit here. Ask from the folder of the project, or name it with --workspace.",
}


def _kind(said: str) -> str:
    from harness_core.roster_advice import READING

    if said in READING:
        raise argparse.ArgumentTypeError("a review follows the project's review policy, so ask `harness consult` for it")
    if said not in KINDS:
        raise argparse.ArgumentTypeError(f"choose from {', '.join(one for one in KINDS if one not in READING)}")
    return said


def arguments(cli: argparse.ArgumentParser) -> None:
    cli.add_argument("what", help="the title, or the outcome in one sentence")
    cli.add_argument(
        "--needs-vault",
        action="store_true",
        help="check only the current caller's local vault policy, without choosing a machine or preparing a launch",
    )
    cli.add_argument("--ticket", default="", help="such as PROJECT-12")
    cli.add_argument(
        "--files",
        nargs="+",
        action="extend",
        default=[],
        metavar="PATH",
        help="files or folders it will change, as far as you know, also with commas. Without them nobody can say much",
    )
    cli.add_argument(
        "--kind",
        type=_kind,
        help="the kind of work, such as hard_change or docs, for the order of models."
        " Without it hard_change if a file matches review.high_risk_paths, else writer",
    )


def vault_check(as_json: bool) -> int:
    from harness_core import vault_rules
    from harness_core.memory import stores

    try:
        allowed = vault_rules.may(paths.resolve(), stores.caller())
    except HarnessError, OSError, ValueError, TypeError, RecursionError:
        allowed = None

    if allowed is None:
        result = "unavailable"
        detail = "The local vault policy could not be checked."
    elif allowed:
        result = "passed"
        detail = "The local policy check passed. This applies only to the current caller here."
    else:
        result = "denied"
        detail = "Local policy denies vault access to the current caller here."
    message = f"T3 access does not grant vault access. {detail} No project or entry was checked."
    print(json.dumps({"local_vault_policy": result, "message": message, "start": {}}) if as_json else message)
    return 0 if allowed else 2


def run(opts: argparse.Namespace, ws: Path, as_json: bool, named: Path | None = None) -> int:
    files = [one for said in opts.files for one in said.split(",") if one.strip()]
    files = radar_cli.names_typed(ws, files, named)
    asked = {"what": opts.what, "ticket": opts.ticket, "files": files, "kind": opts.kind or ""}
    try:
        answer = neighbours_place.ask(paths.resolve(), ws, asked)
    except neighbours.broken() as exc:
        code = exc.code if isinstance(exc, HarnessError) else "place_list_unreadable"
        if isinstance(exc, HarnessError) and code not in _SAID:
            raise
        text = _SAID.get(code) or neighbours.why(exc)
        said = {"ok": False, "code": code, "message": text}
        print(json.dumps(said) if as_json else text)
        return 2
    if as_json:
        print(json.dumps(answer))
    else:
        print(neighbours_place.render(answer, time.time()))
    return 0
