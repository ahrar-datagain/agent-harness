"""Inspect a private decision history and report only screened diagnostics."""

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Never

from harness_core import leak
from harness_core.errors import HarnessError, value_free_main

from .project import Administration, open_project


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "error code=decision_usage see=harness-decision-verify-help\n")


_GENERATION = (
    "Long intervals across different decision meanings need revalidation, "
    "so use the matching reader until revalidation is available."
)


def _next_step(reason: str) -> str:
    if reason == "decision_sqlite_version":
        return "Use SQLite 3.51.3 or later."
    if reason == "decision_format":
        return (
            "This history needs its matching reader. No format conversion is available."
        )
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
            "Exit 3 if any record needs attention. " + _GENERATION
        ),
    )
    check.add_argument("--state-dir")
    check.add_argument("--tenant", help="required outside an enrolled checkout")
    check.add_argument("--project", help="required outside an enrolled checkout")
    check.add_argument(
        "--denylist", type=Path, help="required outside an enrolled checkout"
    )
    selectors = [item.partition("=")[0] for item in argv if item.startswith("--")]
    if len(set(selectors)) != len(selectors):
        parser.error("duplicate selection")
    args = parser.parse_args(argv)
    try:
        store = open_project(
            admin=Administration(
                "verify", args.tenant, args.project, args.denylist, args.state_dir
            )
        )
    except HarnessError as exc:
        if exc.code == "decision_usage":
            parser.error("incomplete selection")
        raise
    report = store.verify()
    data: dict[str, object] = {
        "examined": report.examined,
        "through": report.through,
        "pages": report.pages,
        "problems": [
            dict(asdict(p), next_step=_next_step(p.reason)) for p in report.problems
        ],
    }
    if report.other_meaning:
        data["notice"] = _GENERATION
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
