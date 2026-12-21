"""Read one versioned request from stdin and publish a single advisory result.

The receiver supplies --scope and (for formal use) --effect as JSON VersionRefs.
The offered section cannot choose the boundary, requirements, root or pin.
There is no authority provider at this file-only boundary.
"""

import argparse
import datetime as dt
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Never, cast

from harness_core import clock, leak, publication, skills
from harness_core import decisions as d
from harness_core.checks import intake
from harness_core.errors import HarnessError, value_free_main
from harness_core.skills import bundle

from .project import Administration, open_project

_FIELDS = {
    "schema",
    "actor",
    "role",
    "run",
    "target",
    "workflow",
    "policy_version",
    "runtime",
    "venue",
    "mode",
    "observations",
    "formal",
    "effect",
}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "error code=decision_usage see=harness-decision-read-help\n")


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(prog="harness decision", allow_abbrev=False)
    read = parser.add_subparsers(required=True).add_parser(
        "read",
        allow_abbrev=False,
        description="Read agent-harness/intake/1 JSON on stdin. Exit 0 to proceed, 3 on hold, 1 on error, 2 for usage and 130 on interruption.",
    )
    read.add_argument(
        "--boundary",
        required=True,
        choices=["start", "resume", "changed", "progress", "handoff", "acceptance"],
    )
    read.add_argument("--scope", required=True, metavar="VERSION_JSON")
    read.add_argument("--effect", metavar="VERSION_JSON")
    read.add_argument("--checkpoint-phase")
    read.add_argument("--require", action="append", choices=intake.SUBJECTS, default=[])
    read.add_argument("--state-dir")
    read.add_argument("--release-root", type=Path, required=True)
    read.add_argument("--releases-root", type=Path)
    read.add_argument("--ownership", type=Path)
    read.add_argument("--copy", action="store_true")
    read.add_argument("--pin", required=True)
    read.add_argument(
        "--home", required=True, action="append", metavar="PROVIDER=SKILLS_DIR"
    )
    read.add_argument("--skill", type=int, required=True)
    read.add_argument(
        "--event-id", required=True, help="Stable delivery ID to reuse on retry"
    )
    read.add_argument("--zone")
    read.add_argument("--denylist", type=Path)
    # A second selector must never turn a protected read into progress.
    selectors = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    singletons = [flag for flag in selectors if flag != "--require"]
    if len(singletons) != len(set(singletons)):
        parser.error("duplicate selection")
    args = parser.parse_args(argv)
    if args.boundary == "progress" and (args.require or args.effect):
        parser.error("progress cannot request an effect")
    if len(args.home) != 1 or not all(args.home[0].partition("=")) or args.skill < 0:
        parser.error("selection")
    return args


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise HarnessError("intake_invalid")
    return result


def _invalid_number(_: str) -> Never:
    raise HarnessError("intake_invalid")


def _decode(text: str) -> dict[str, object]:
    obj: object = json.loads(
        text,
        object_pairs_hook=_unique,
        parse_constant=_invalid_number,
        parse_float=_invalid_number,
    )
    if type(obj) is not dict:
        raise HarnessError("intake_invalid")
    return cast(dict[str, object], obj)


def _request(args: argparse.Namespace) -> intake.IntakeRequest:
    body = _decode(sys.stdin.read())
    if body.keys() != _FIELDS or body.pop("schema") != "agent-harness/intake/1":
        raise HarnessError("intake_invalid")
    scope = d.VersionRef.from_dict(_decode(args.scope))
    effect = (
        d.VersionRef.from_dict(_decode(args.effect))
        if args.effect is not None
        else None
    )
    if body["effect"] is not None and d.VersionRef.from_dict(body["effect"]) != effect:
        raise HarnessError("intake_invalid")
    return intake.IntakeRequest.from_dict(
        {
            **body,
            "scope": scope.to_dict(),
            "effect": effect.to_dict() if effect else None,
            "boundary": args.boundary,
            "checkpoint_phase": args.checkpoint_phase,
            "required": args.require,
            "release_id": args.pin,
            "home": 0,
            "skill": args.skill,
        }
    )


def _read(
    args: argparse.Namespace, request: intake.IntakeRequest, store: d.DecisionStore
) -> intake.IntakeResult:
    locations = store.paths
    if request.boundary == "progress":
        report = skills.Report(None, (), 0)
    else:
        provider, _, directory = args.home[0].partition("=")
        home = skills.Home(provider, Path(directory), "copy" if args.copy else "link")
        report = skills.check(
            args.release_root,
            [home],
            pin=args.pin,
            state_dir=bundle.records_dir(locations, args.release_root),
            releases_root=args.releases_root,
            ownership=args.ownership,
            repair=False,
        )
    return intake.read_intake(store, request, report)


def _main(argv: Sequence[str]) -> int:
    args = _parse(argv)
    try:
        try:
            tz = clock.zone(args.zone)
        except HarnessError:
            if args.zone is not None:
                raise
            tz = None
        # UTC permits a read on a misconfigured host. It cannot certify publication.
        request = _request(args)
        key = request.scope.ref.key
        try:
            store = open_project(
                admin=Administration(
                    "read",
                    key.tenant,
                    key.project,
                    args.denylist,
                    args.state_dir,
                    tz or dt.UTC,
                )
            )
        except HarnessError as exc:
            if exc.code != "decision_policy_missing":
                raise
            print(
                "error code=decision_policy_missing configure=--denylist",
                file=sys.stderr,
            )
            return 1
        rules = store.rules
        result = _read(args, request, store)
        if tz is None:
            unavailable = publication.PublicationStamp(
                args.event_id, "unavailable", None
            )
            stamp = publication.PublicationStamp.from_dict(unavailable.to_dict())
        else:
            stamp = publication.publication_stamp(
                zone=args.zone, event_id=args.event_id
            )
        if stamp.clock_status != "ok" and args.boundary != "progress":
            result = replace(
                result,
                verdict="hold",
                unmet=(*result.unmet, "clock"),
                corrective_step=result.corrective_step or "restore_clock",
            )
        data = {
            "schema": "agent-harness/intake-result/1",
            **asdict(result),
            "publication": stamp.to_dict(),
        }
        output = (
            json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n"
        )
        if not leak.scan_text(rules, output.encode()).ok:
            raise HarnessError("intake_output_denied")
    except HarnessError as exc:
        raise HarnessError(exc.code) from None
    except TypeError, ValueError, RecursionError:
        raise HarnessError("intake_invalid") from None
    sys.stdout.write(output)
    return 3 if result.verdict == "hold" else 0


def run(argv: Sequence[str]) -> int:
    return value_free_main(lambda: _main(argv))
