"""Inspect a private decision history and report only screened diagnostics."""

import argparse
import datetime as dt
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Never

from harness_core import leak, paths, publication
from harness_core.decisions import DecisionStore
from harness_core.errors import HarnessError, value_free_main


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "error code=decision_usage see=harness-decision-verify-help\n")


def _next_step(reason: str) -> str:
    if reason == "missing_history_index":
        return "The required decision history index is missing. Reconcile this store before use."
    if reason == "incomplete_history":
        return "Check private storage and the last confirmed position before retrying."
    if reason == "decision_generation":
        return "Use a reader that understands this payload or withdraw the affected version."
    if reason in ("decision_parent", "decision_pins"):
        return (
            "Check the parent versions and issue new evidence against current parents."
        )
    return "Review the evidence, withdraw an unusable head and record a new generation."


def _main(argv: Sequence[str]) -> int:
    parser = _Parser(prog="harness decision", allow_abbrev=False)
    check = parser.add_subparsers(required=True).add_parser(
        "verify",
        allow_abbrev=False,
        description=(
            "Normal reads verify selected facts and rely on append-only history for the rest, "
            "so use verify to detect damage elsewhere, including missing intermediate records. "
            "Exit 3 if any record needs attention."
        ),
    )
    check.add_argument("--state-dir")
    check.add_argument("--tenant", required=True)
    check.add_argument("--project", required=True)
    check.add_argument("--denylist", required=True, type=Path)
    selectors = [item.partition("=")[0] for item in argv if item.startswith("--")]
    if len(set(selectors)) != len(selectors):
        parser.error("duplicate selection")
    args = parser.parse_args(argv)
    try:
        deny = leak.Denylist.load(args.denylist)
    except OSError, HarnessError:
        raise HarnessError("decision_policy_missing") from None
    store = DecisionStore(
        paths.resolve(state_dir=args.state_dir),
        args.tenant,
        args.project,
        denylist=deny,
        stamp_codec=publication.PublicationStamp,
        tz=dt.UTC,
    )
    report = store.verify()
    data = {
        "examined": report.examined,
        "through": report.through,
        "pages": report.pages,
        "problems": [
            dict(asdict(p), next_step=_next_step(p.reason)) for p in report.problems
        ],
    }
    output = json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
    if (
        not store.rules.has_denylist
        or not leak.scan_text(store.rules, output.encode()).ok
    ):
        raise HarnessError("decision_output_denied")
    print(output, end="")
    return 3 if report.problems else 0


def run(argv: Sequence[str]) -> int:
    return value_free_main(lambda: _main(argv))
