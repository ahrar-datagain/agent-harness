"""Strict checks match test files to targets without observing calls to the changed code."""

from __future__ import annotations

import os
import shlex
from functools import cache
from pathlib import Path
from typing import Any, cast

from harness_core import (
    git_version,
    parity,
    paths,
    proof_plan,
    radar,
    receipts,
    unmapped,
    verify,
    verify_inputs,
    verify_plan,
    verify_policy,
)
from harness_core.errors import HarnessError


def _history_removals(repo: Path, unknown: set[str]) -> set[str]:
    """Match literal names in one walk, even after a removal reaches the line."""
    deleted = parity.read(
        repo,
        "log",
        "--format=",
        "--no-show-signature",
        "--no-diff-merges",
        "--no-renames",
        f"-O{os.devnull}",
        "--name-only",
        "--diff-filter=D",
        "-z",
        "HEAD",
        "--",
    )
    return unknown.intersection(
        os.fsdecode(name) for name in deleted.split(b"\0") if name
    )


def classify_missing(
    ws: Path, missing: list[str], repos: list[radar.RepoStatus]
) -> tuple[dict[Path, set[str]], list[dict[str, Any]]]:
    """One membership listing per checkout, including committed deletions."""
    statuses = {repo.path: repo for repo in repos}
    policy = verify_policy.load(ws)
    removed: dict[Path, set[str]] = {}
    failures: list[dict[str, Any]] = []
    for repo, names in verify.group_by_repo(ws, missing, include_missing=True).items():
        tracked: set[str] = set()
        hidden: dict[str, str] = {}
        message = "Git could not confirm this path as a deleted file."
        fix = "Check the spelling or restore the file. For a folder, name the individual deleted files."
        if repo in statuses:
            status = statuses[repo]
            try:
                missing_line = ""
                args: list[str] = []
                if not status.unborn:
                    # Keep the fork in the inventory so an unnamed, missing mapped
                    # test stays required even if it is gone from the index too.
                    base, missing_line = parity.deletion_base(ws, repo)
                    args.append("--with-tree=" + (base or "HEAD"))
                listing = parity.read(repo, "ls-files", "--cached", "-v", "-z", *args)
                for entry in listing.split(b"\0"):
                    if not entry:
                        continue
                    tag, _, raw = entry.partition(b" ")
                    name = os.fsdecode(raw)
                    tracked.add(name)
                    if tag.upper() == b"S":
                        hidden[name] = "skip-worktree"
                    elif tag.islower():
                        hidden[name] = "assume-unchanged"
                # Status also proves a staged deletion of a file first added on
                # this branch. Only trust it after listing the surviving tests.
                prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
                tracked.update(
                    d.path.removeprefix(prefix)
                    for d in status.dirty
                    if d.code.startswith("D")
                )
                if not status.unborn and (unknown := set(names) - tracked):
                    tracked.update(_history_removals(repo, unknown))
                    message = "No non-merge commit in this checkout's history removed this file."
                    if missing_line:
                        message += f" The configured landing line {missing_line!r} is missing locally."
                    if unknown - tracked and parity.history_cut(repo):
                        message = "This shallow checkout has incomplete history. Git could not confirm the removal."
                        fix = "Fetch the missing history and retry with the exact file path."
            except parity.Damaged as exc:
                message = "Could not confirm the deletion against the landing line."
                fix = f"{exc.way}. Then retry."
            except HarnessError as exc:
                if (
                    exc.code == "leak_git_failed"
                    and exc.detail.get("reason") == "timeout"
                ):
                    message = "Git did not answer in time to confirm the deletion."
                    fix = "Check repository performance and retry when the machine is less busy."
                else:
                    message = "Could not confirm the deletion in Git."
                    fix = "Check repository access and retry."
        for name in names:
            if name in tracked and name not in hidden:
                removed.setdefault(repo, set()).add(name)
                continue
            why, advice = message, fix
            if flag := hidden.get(name):
                why = f"Git still tracks this file with {flag} set."
                advice = "Restore the file or resolve the index flag so Git can see the deletion."
            failures.append(
                dict(
                    category="verify",
                    rule="strict.missing_target",
                    path=(repo / name).relative_to(ws).as_posix(),
                    line=1,
                    message=why,
                    fix=advice,
                    command="",
                )
            )
        if not (proven := removed.get(repo)):
            continue
        # A missing test outside the named removals may remain in the commit.
        # Use the same selector as proof replay before planning the live run.
        tracked.difference_update(proven)
        sources = sorted(proven)
        selected = verify.select_tests(
            ws, repo, sources, policy, inventory=tracked, deleted=proven
        )
        for test in sorted(set(selected.python + selected.node)):
            if (repo / test).is_file():
                continue
            rule = "strict.missing_test"
            why = "A mapped test is missing from this checkout but still listed by Git."
            advice = "Restore the test or include its deletion among the paths being checked."
            failures.append(
                dict(
                    category="verify",
                    rule=rule,
                    path=(repo / test).relative_to(ws).as_posix(),
                    line=1,
                    message=why,
                    fix=advice,
                    command="",
                )
            )
    return removed, failures


def can_name(test: str) -> bool:
    """Only conventional test names select themselves as explicit CLI targets."""
    return verify.is_test_file(Path(test))


def _observed(step: dict[str, Any], plan: verify_plan.Plan) -> set[str] | None:
    """Decode only this plan's final attempt. Missing legacy evidence needs a refresh."""
    data = step.get("execution")
    count = len(plan.tests)
    if not isinstance(data, dict) or not count:
        return None
    execution = cast(dict[str, Any], data)
    attempts = execution.get("attempts")
    command = step.get("command")
    if (
        step.get("repo") != plan.label
        or step.get("name") != plan.name
        or not plan.signature
        or step.get("plan_hash") != plan.signature
        or type(execution.get("schema")) is not int
        or execution["schema"] != 1
        or type(execution.get("selected_count")) is not int
        or execution["selected_count"] != count
        or not isinstance(command, list)
        or command[-count - 1 :] != ["--", *plan.tests]
        or not isinstance(attempts, list)
        or not attempts
        or not isinstance(attempts[-1], dict)
    ):
        return None
    attempt = cast(dict[str, Any], attempts[-1])
    if (
        attempt.get("status") != step.get("status")
        or attempt.get("stream_complete") is not True
    ):
        return None
    if "selected" in execution:
        return None  # Preflight only. No test command was observed.
    if attempt.get("complete") is True and "observed_indexes" not in attempt:
        return set(plan.tests)
    indexes = attempt.get("observed_indexes")
    if attempt.get("complete") is not False or not isinstance(indexes, list):
        return None
    positions = cast(list[object], indexes)
    if not all(type(i) is int and 0 <= i < count for i in positions):
        return None
    if len(positions) >= count:
        return None  # Incomplete evidence cannot claim the entire selection.
    return {plan.tests[i] for i in cast(list[int], positions)}


def _compared(plan: dict[str, Any], beside: list[str]) -> bool | None:
    """Whether what the tests read is what the tree has. None: nothing here says that it was compared.

    Only what a plan shows counts. A folder without Git has no tree to compare with. A run
    names its files there once the repositories are compared. An older build ended before that.
    They have to be those that this check names itself, in `beside`. A repository whose `.git`
    goes away during the run is none of them.
    """
    if plan.get("scope") == "unbound":
        return False
    if plan.get("scope") == "plain":
        left = (plan.get("paths"), plan.get("path_count"))
        same = beside and left == (beside[:3], len(beside))
        # An older build did not say what the settings of the repositories ask for.
        return True if same and "settings_issue" in plan else None
    return True if plan.get("members") and "reason" not in plan else None


class StrictCheck:
    def __init__(
        self,
        config: paths.HarnessPaths,
        ws: Path,
        targets: list[str],
        grouped: dict[Path, list[str]],
        *,
        deleted: dict[Path, set[str]],
        submit: bool,
    ) -> None:
        self.submit = submit
        self.ws = ws
        self.config = config
        self.grouped = grouped
        self.deleted = deleted
        self.policy = verify_policy.load(ws)
        choices: dict[str, set[str]] = {}
        self.plans, self.untested = verify.plan_tests(
            ws, grouped, self.policy, by_source=choices, deleted=deleted
        )
        self.expected = [plan for batch in self.plans.values() for plan in batch]
        declared = unmapped.declared_tests(self.policy)
        self.required: dict[str, set[str]] = {}
        for target in targets:
            explicit = can_name(target) or target in declared
            if (
                explicit
                or unmapped.is_source(Path(target), declared)
                or target in self.policy.mappings
            ):
                self.required[target] = (
                    {target} if explicit else choices.get(target, set())
                )
        self.note = ""
        for repo, removed in deleted.items():
            for name in removed:
                path = (repo / name).relative_to(ws).as_posix()
                if choices[path]:
                    self.required[path] = choices[path]
                else:
                    self.note = (
                        "A deletion without a surviving mapped test requires no test."
                    )
        if not self.required and not self.note:
            self.note = "The current strict rules require no test for these targets."
        self.beside = beside = self._without_git()
        if beside:
            more = f" and {len(beside) - 3} more" if len(beside) > 3 else ""
            self.note = (
                f"{self.note} Not compared with a commit, because the folder has no Git: "
                f"{', '.join(map(repr, beside[:3]))}{more}. The same goes for what tests there read."
            ).strip()
        self.failures = self._unseen()
        if self.failures:
            self.note = ""
        self.selected_imports: dict[str, set[str]] = {}
        self.satisfied = not self.required and not self.failures

    def _without_git(self) -> list[str]:
        """The files of this check that are in a folder without Git now."""
        return sorted(
            (repo / name).relative_to(self.ws).as_posix()
            for repo, names in self.grouped.items()
            if verify_inputs.without_git(repo)
            for name in names
        )

    def _unseen(self) -> list[dict[str, Any]]:
        """Refuse a file as one in a folder without Git if any `.git` stands between the two.

        A workspace knows the repositories right below it, and those only by a `.git` that leads
        somewhere. Nothing compares the files of any other.
        """
        clear = cache(verify_inputs.without_git)
        inside: dict[Path, list[str]] = {}
        for name in self.beside:
            for folder in (self.ws / name).parents:
                if folder in self.grouped:
                    break
                if not clear(folder):
                    inside.setdefault(folder, []).append(name)
                    break
        return [
            dict(
                category="verify",
                rule="strict.repository_unseen",
                path=names[0],
                line=1,
                message=(
                    f"{(folder / '.git').relative_to(self.ws).as_posix()!r} is there, but this "
                    "workspace does not see a repository in that folder. So nothing compares "
                    + (f"{len(names)} files" if len(names) > 1 else "this file")
                    + " with a commit."
                ),
                fix=(
                    "Run this check in that repository, with --workspace "
                    f"{shlex.quote(str(folder))}. If its .git is broken, repair it first."
                ),
                command=shlex.join(
                    [
                        *("harness", "land-check", "--strict"),
                        *("--workspace", str(folder), "--"),
                        *((self.ws / n).relative_to(folder).as_posix() for n in names),
                    ]
                ),
            )
            for folder, names in sorted(inside.items())
        ]

    def validate(
        self, receipt: dict[str, Any], gaps: dict[str, Any] | None = None
    ) -> bool:
        """Return False on an unusable cached step so the caller can refresh once."""
        if self.submit and proof_plan.settings_unproved(receipt):
            return False
        recorded = cast(dict[str, Any], receipt.get("proof_plan") or {})
        if gaps is None and _compared(recorded, self.beside) is None:
            return False
        valid = receipts.receipt_has_executed_tests(receipt)
        steps = [
            s
            for s in receipt["steps"]
            if s.get("name") in (verify_plan.PYTEST, verify_plan.NODE)
        ]
        if len(steps) != len(self.expected):
            return False
        observed: set[str] = set()
        for step, plan in zip(steps, self.expected, strict=True):
            matches = _observed(step, plan)
            if matches is None:
                valid = False
                continue
            if len(matches) != len(plan.tests):
                valid = False
            prefix = plan.repo.relative_to(self.ws)
            observed.update((prefix / path).as_posix() for path in matches)
        if gaps is None and not valid:
            return False
        self._assess(observed, gaps)
        self.satisfied = valid and not self.failures
        if self.satisfied and gaps is None:
            # A cache hit can establish coverage without proving the checked inputs.
            self.check_inputs(receipt.get("proof_plan") or {})
        if self.satisfied and self.required:
            self.note = (
                self.note
                + " For each target requiring a test, a selected test file ran and passed "
                "in the recorded attempt. A match by name, mapping or import does not show "
                "that the test called the changed code."
            ).strip()
        return True

    def check_inputs(self, plan: dict[str, Any]) -> bool:
        """Check the input binding after coverage and any missing requirement."""
        matched = _compared(plan, self.beside)
        if matched:
            return True
        unread = matched is None
        self.satisfied = False
        self.note = ""
        reason = proof_plan.GIT_UNAVAILABLE if unread else proof_plan.UNBOUND
        proof = proof_plan.describe(reason, {"proof_plan": plan})
        names = cast(list[str], proof["paths"])
        if unread:
            # A repository that has gone away since the start is the reason, not what was beside it.
            names = [n for n in self._without_git() if n not in self.beside] or names
            message = (
                "Git could not read the tree, so nothing shows that the tests read what is"
                " being checked."
            )
            # An old Git is a case of its own. That a part of the history is missing stays
            # beside it, because nothing shows which of the two it is.
            reason = "git_too_old" if git_version.older() else reason
            # The folder around a repository holds its files too, so the innermost one counts.
            repos = sorted(self.grouped, key=lambda r: len(r.parts), reverse=True)
            at = [self.ws / name for name in names[:1]]
            near = [r for r in repos if at and at[0].is_relative_to(r)]
            repo = next(iter([*near, *repos]), self.ws)
            fix = f"{parity.unreadable(repo)} Then run this check again."
        elif plan.get("batch_failed") or not names:
            message = proof["message"]
            fix = "Check file access and Git clean filters before trying again."
        else:
            message = "The tests used inputs that did not match the tree being checked."
            args = shlex.join(
                f"--files={name}" if self.submit else name for name in names
            )
            fix = f"Include {args} in this check, or commit or revert the edits."
            if proof["path_count"] > len(names):
                fix += f" Only {len(names)} of {proof['path_count']} inputs are shown."
        self.failures.append(
            dict(
                category="verify",
                rule=reason
                if self.submit
                else "strict." + reason.removeprefix("proof_"),
                path=names[0] if names else ".",
                line=1,
                message=message,
                fix=fix,
                command="",
            )
        )
        return False

    def gaps(self) -> dict[str, Any]:
        return unmapped.import_gaps(
            self.config,
            self.ws,
            self.grouped,
            self.plans,
            self.policy,
            selected_imports=self.selected_imports,
            read_only=self.submit,
        )

    def _assess(self, observed: set[str], gaps: dict[str, Any] | None) -> None:
        if all(not choices.isdisjoint(observed) for choices in self.required.values()):
            return
        if gaps is None:
            gaps = self.gaps()
        direct = {
            source
            for test in observed
            for source in self.selected_imports.get(test, ())
        }
        for source, chosen in self.required.items():
            if source in direct or not chosen.isdisjoint(observed):
                continue
            command = ""
            if chosen and source in chosen and not can_name(source):
                rule = "strict.not_observed"
                message = (
                    "This test was not observed. Its name does not select it directly."
                )
                fix = "Run it through its mapped source or use a recognized test filename."
            elif chosen:
                rule = "strict.not_observed"
                message = "No selected test file for this target was observed running."
                fix = (
                    "Check the runner, collection, filters and skips for "
                    + shlex.join(sorted(chosen))
                    + "."
                )
            else:
                rule = "strict.no_test"
                message = "No matching test file was observed running for this target."
                names = gaps["sources"].get(source, {}).get("tests", [])
                runnable: list[str] = []
                other: list[str] = []
                for test in names:
                    (runnable if can_name(test) else other).append(test)
                fix = "Add a mapping in [verify.mappings]."
                if runnable:
                    command = shlex.join(
                        [
                            "harness",
                            "land-check",
                            "--strict",
                            "--workspace",
                            ".",
                            "--",
                            source,
                            runnable[0],
                        ]
                    )
                    fix = (
                        "Pass one of these importing tests with the source: "
                        + shlex.join(runnable)
                        + ", or add a mapping in [verify.mappings]."
                    )
                if other:
                    fix += (
                        " These importer names require a mapping because the selector "
                        "does not recognize them as tests: " + shlex.join(other) + "."
                    )
            self.failures.append(
                dict(
                    category="verify",
                    rule=rule,
                    path=source,
                    line=1,
                    message=message,
                    fix=fix,
                    command=command,
                )
            )
