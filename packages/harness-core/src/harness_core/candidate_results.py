"""Inspect current GitHub evidence without persisting an approval or run history."""

import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

from harness_core import candidate_github as github
from harness_core import leak, parity, work, workspace_policy
from harness_core.candidate_store import Row, Store
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan

DEFAULT_TIMEOUT = 10.0


def validate(section: object) -> list[str]:
    if not isinstance(section, dict):
        raise workspace_policy.invalid(".harness.toml", "candidate", "expected_table")
    data = cast(Row, section)
    for key in data:
        if key != "required_checks":
            raise workspace_policy.invalid(
                ".harness.toml", "candidate." + key, "unknown_key"
            )
    values: object = data.get("required_checks", [])
    if not isinstance(values, list) or any(
        not isinstance(v, str) or not v or v != v.strip() or not v.isprintable()
        for v in cast(list[object], values)
    ):
        raise workspace_policy.invalid(
            ".harness.toml", "candidate.required_checks", "expected_check_names"
        )
    return cast(list[str], values)


def approved(repo: Path, base: str) -> list[str]:
    """The settings belong to the published tree, even when a branch changes them."""
    entry = parity.read(repo, "ls-tree", "-z", base, "--", ".harness.toml")
    if not entry:
        return []
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise HarnessError("candidate_settings_invalid")
    doc = tomllib.loads(
        parity.read(repo, "cat-file", "blob", base + ":.harness.toml").decode()
    )
    return validate(doc.get("candidate", {}))


def _unconfirmed(exc: Exception, what: str) -> Row:
    result: Row = dict(
        state="unconfirmed", jobs=[], other=[], message=f"Could not verify {what}."
    )
    if isinstance(exc, work.LocalRefusal):
        result["message"] = exc.said
        if "http_status" in exc.detail:
            result["http_status"] = exc.detail["http_status"]
    return result


def _lookup(
    repo: Path,
    line: str,
    base: str,
    tips: dict[str, str],
    rules: leak.Ruleset,
    deadline: float,
) -> Row:
    start = time.monotonic()
    stage = "approved .harness.toml on the published line"
    try:
        extra = approved(repo, base)
        stage = "the GitHub repository and branch rules"
        slug = github.repository(repo, line)
        checks, limited = github.required(
            repo, slug, line, base, extra, rules, deadline
        )
    except (
        HarnessError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
    ) as exc:
        by_tip = {tip: _unconfirmed(exc, stage) for tip in tips.values()}
    else:
        by_tip = {}
        for tip in dict.fromkeys(tips.values()):
            try:
                result = github.read(repo, slug, tip, checks, rules, deadline)
                if time.monotonic() > deadline:
                    raise work.LocalRefusal(
                        "candidate_github_timeout",
                        f"Timed out waiting for checks for {tip[:12]}.",
                    )
                by_tip[tip] = dict(result, plan_limited=limited)
            except (
                HarnessError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
            ) as exc:
                by_tip[tip] = _unconfirmed(
                    exc, f"the latest GitHub checks for {tip[:12]}"
                )
    elapsed = round(time.monotonic() - start, 3)
    return {
        label: dict(by_tip[tip], elapsed_seconds=elapsed, tip=tip)
        for label, tip in tips.items()
    }


def overall(checks: Row) -> str:
    states = {item["state"] for item in checks.values()}
    if states == {"passed"}:
        return "passed"
    for state in ("failed", "unconfirmed", "running"):
        if state in states:
            return state
    return "incomplete"


def status(store: Store, record: Row, timeout: float) -> Row:
    start = time.monotonic()
    deadline = start + timeout
    labels = ("release", "testing")
    results: Row = {label: {} for label in labels}
    rules = WorkspaceScan(store.config).ruleset(store.workspace)
    # One task per participating repository. Queuing and every page share
    # one deadline. No database or candidate lock while awaiting GitHub.
    with ThreadPoolExecutor() as pool:
        tasks = {
            key: pool.submit(
                _lookup,
                store.repos[key],
                record["lines"][key],
                base,
                {label: record[label][key] for label in labels},
                rules,
                deadline,
            )
            for key, base in record["base"].items()
        }
        for key, future in tasks.items():
            for label, verdict in future.result().items():
                results[label][key] = verdict
    return dict(
        checks=results,
        github_seconds=round(time.monotonic() - start, 3),
        release_state=overall(results["release"]),
        testing_state=overall(results["testing"]),
    )
