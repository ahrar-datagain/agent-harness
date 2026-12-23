"""Dated local observations. Never contact an application or run project code here."""

import sys
from collections import Counter
from collections.abc import Sequence

from harness_core import clock, leak, paths
from harness_core.errors import HarnessError
from harness_core.project import resolve_project
from harness_evidence import receipts, workspace
from harness_evidence import run as runner

from .project import OpenProject, open_project, project_message

_PROBLEMS = {
    "check_link": "This repository tracks a symbolic link. No verified copy could be made.",
    "check_submodule": "This repository tracks a submodule. No verified copy could be made.",
    "check_attributes": "Git attributes changed or omitted files during export. Check line endings and substitutions. No verified copy could be made.",
    "check_changed": "The checked copy changed during the run. Coverage unknown.",
    "check_pointer": "The commit contains a file pointer whose contents are unavailable.",
    "check_race": "The files or the recorded run changed during this read. Try again.",
    "check_unmerged": "File comparison incomplete.",
    "check_outside_call": "A test body ran outside its recorded attempt. Coverage incomplete.",
    "check_kind": "Test observation changed. Review the suite before accepting that change.",
    "check_repeated": "A test body started more than once. Review the hidden retry.",
    "check_uncalled": "A test reported as passing did not start under observation.",
    "check_unreturned": "A test reported as passing did not return under observation.",
    "check_source": "Choose a committed Python source folder inside the project with --source DIR.",
    "check_install": "This installation loads project code outside the copy. Approve with --source DIR for the source folder inside the project, or choose result-only mode.",
    "check_external_import": "Project code was loaded outside the checked copy. Review the source folder with harness check approve --source DIR.",
    "check_working_import": "Code was loaded from the working folder, not from the checked copy. Review the import and use harness check approve --source DIR to name the copied source folder.",
    "check_unobserved_import": "Could not confirm that code from the checked copy ran.",
    "check_clock": "This machine could not confirm the timing of the run.",
    "check_runtime": "The test environment changed. Check again.",
    "check_exit": "The report disagrees with the command exit. Coverage unknown.",
    "check_startup": "Pytest stopped before reporting any tests. Check the import folders and pytest settings.",
    "check_unmapped_install": "An installed build of this project has no matching source in the copy. Run harness check approve --source DIR to name the source folder.",
    "check_incomplete": "The test report ended early. Coverage unknown.",
    "check_pytest_version": "This pytest version is outside the tested set. Coverage unknown.",
    "check_dirty": "Review a clean commit before approving these checks. If Git reports a clean checkout, check line endings.",
    "check_workers": "This check cannot observe multiple workers. Choose the private result-only mode or run with one process.",
    "check_changed_plugins": "The pytest plugins changed during the run. Coverage unknown.",
    "check_plugin": "The check cannot identify a test plugin. Use a known plugin or choose result-only mode.",
    "check_inventory": "No complete test list was collected. Review the selection and try again.",
    "check_exception": "Review the selected case, alternate test and expiry.",
    "check_env_name": "Choose a distinct application variable. The runner reserves its own settings.",
    "check_env_missing": "An approved environment variable is missing. No tests started.",
    "check_pinned_missing": "The approved executable is missing. Run harness check approve.",
    "check_executable": "The proposed executable could not be found.",
    "check_python": "This terminal has no python on its path, and this project has no working one in .venv/bin. Create or activate the project's environment, then run harness check approve again.",
    "check_command": "Enter one offline command without shell operators.",
    "check_ownership": "This machine could not confirm process ownership. No tests started.",
    "check_timeout": "Choose a positive time budget.",
    "decision_sqlite_version": "Decisions require SQLite 3.51.3 or later.",
    "decision_format": "This decision history requires format 2. Open it with its original reader.",
}
_UNPROVED = "This result cannot support a claim. Check the source or run again."
_UNAVAILABLE = "Records unavailable. Try harness decision verify."
RECOVERY_WARNING = "The previous finish reference could not be maintained. Earlier results may be unavailable after expiry."


def problem(error: HarnessError) -> str:
    code = error.code
    if code.startswith("project_") or code == "leak_denylist_missing":
        return project_message(error)
    if code in _PROBLEMS:
        return _PROBLEMS[code]
    if code in ("check_export", "check_path", "leak_git_failed", "leak_bad_object_id"):
        return "No verified copy could be made. No tests started."
    if code in ("decision_private", "check_private"):
        return "Private data detected. Nothing published."
    if code.startswith(("decision_", "state_", "file_")) or code == "check_store":
        return _UNAVAILABLE
    return _UNPROVED


def recorder(project: OpenProject) -> receipts.Recorder:
    return receipts.Recorder(
        project.store,
        project.common_id,
        project.worktree_id,
        project.descriptor_digest,
        project.generation,
    )


def when(stamp: str) -> str:
    clock.parse_utc_stamp(stamp)
    return stamp[:16].replace("T", " ") + " UTC"


def renewal(expires: str) -> str | None:
    left = clock.parse_utc_stamp(expires) - clock.read_ns()
    if 0 < left <= 7 * 86400 * 10**9:
        return f"Approval ends on {when(expires)}. Renew with harness check approve."
    return None


def short(project: OpenProject, commit: str) -> str:
    try:
        display = (
            project.repo.run("rev-parse", "--short=7", commit).decode("ascii").strip()
        )
        if len(display) >= 7 and commit.startswith(display):
            return display
    except OSError, ValueError, HarnessError:
        pass
    return commit


def screened(project: OpenProject, lines: Sequence[str]) -> str:
    text = "\n".join(lines)
    if not leak.scan_text(project.rules, text).ok:
        raise HarnessError("project_private")
    return text


def visible(project: OpenProject, names: Sequence[str]) -> list[str]:
    hits = leak.scan_fields(project.rules, names, path="items").hits
    hidden = {hit.path for hit in hits}
    return [
        s
        if s.isprintable()
        and not project.rules.path_hits(s.split("::", 1)[0])
        and f"items/{n}" not in hidden
        else ""
        for n, s in enumerate(names)
    ]


def _extra(rows: Counter[str]) -> list[str]:
    values: list[str] = []
    for outcome, word in (
        ("passed", "passed"),
        ("failed", "failed"),
        ("error", "had an error"),
        ("skipped", "skipped"),
        ("xfail", "failed as expected"),
        ("xpass", "passed unexpectedly"),
    ):
        n = rows[outcome]
        if n:
            values.append(f"{n} new test{'s' if n != 1 else ''} {word}.")
    if values:
        values[-1] = values[-1][:-1] + ", not yet in the approved list."
        if not rows["failed"] and not rows["error"]:
            values.append("Run harness check approve to add them.")
    return values


def _counts(reading: receipts.Reading) -> str:
    m = reading.result
    assert m is not None
    outcome = reading.outcome
    if m.cause == "cancelled":
        return "Check cancelled. Coverage incomplete."
    if m.cause == "timeout":
        return "Check timed out. Coverage incomplete."
    if m.cause == "signal":
        return f"Command stopped by signal {-m.code}. Coverage incomplete."
    if m.gap:
        return _PROBLEMS.get(m.gap, _UNPROVED)
    if outcome is None:
        return "Test count unknown."
    total = len(reading.plan.cases)
    floor = set(reading.plan.cases)
    old = Counter(a.outcome for a in m.attempts if a.case_id in floor)
    new = Counter(a.outcome for a in m.attempts if a.case_id not in floor)
    missing = len(floor.difference(m.discovered))
    omitted = len(floor.intersection(m.deselected))
    parts: list[str] = []
    if m.errors:
        parts.append(f"{m.errors} collection error{'s' if m.errors != 1 else ''}.")
    if (
        m.controls != reading.plan.controls
        and reading.plan.hook_files is not None
        and m.hook_files == reading.plan.hook_files
    ):
        parts.append(
            "The suite changed. Review the changes before accepting a new baseline."
        )
    if any(a.number > 1 for a in m.attempts):
        parts.append(
            "A retry hid a failure. Review the first attempt."
            if "retry-hidden" in outcome.issues
            else "Repeated test attempts. Coverage incomplete."
        )
    qualifier = (
        (" approved test" if total == 1 else " approved tests") if reading.extra else ""
    )
    if not m.attempts:
        parts.append("No tests ran. Check the selection.")
    elif reading.accepted or reading.successful:
        observed_cases = {
            case
            for case, kind in zip(reading.plan.cases, reading.plan.kinds, strict=True)
            if kind == "python"
        }
        observed = len(observed_cases)
        passed = old["passed"]
        if observed == total:
            parts.append(f"{passed} of {total}{qualifier} passed.")
        elif not observed:
            parts.append(
                f"{passed} of {total}{qualifier} reported passed without observation."
            )
        else:
            confirmed = sum(
                a.outcome == "passed" and a.case_id in observed_cases
                for a in m.attempts
            )
            parts.append(
                f"{confirmed} of {observed}{' approved' if reading.extra else ''} observed tests passed."
            )
            if passed > confirmed:
                parts.append(
                    f"{passed - confirmed} reported passed without observation."
                )
    elif old["failed"] or old["error"]:
        parts.append(f"{old['failed'] + old['error']} of {total}{qualifier} failed.")
    elif old["xpass"]:
        parts.append(f"{old['passed']} of {total}{qualifier} passed as planned.")
    elif old["passed"] < total:
        parts.append(f"{old['passed']} of {total}{qualifier} passed.")
    elif reading.extra:
        parts.append(
            f"{old['passed']} approved test{'s' if old['passed'] != 1 else ''} recorded as passing."
        )
    if old["xpass"]:
        parts.append(
            f"{old['xpass']} unexpected pass{'es' if old['xpass'] != 1 else ''}."
        )
    if old["skipped"]:
        parts.append(f"{old['skipped']} skipped.")
    if old["xfail"]:
        expected = set(reading.plan.xfails)
        unmarked = floor - expected
        unexpected = sum(
            a.outcome == "xfail" and a.case_id in unmarked for a in m.attempts
        )
        if old["xfail"] > unexpected:
            parts.append(f"{old['xfail'] - unexpected} failed as expected.")
        if unexpected:
            parts.append(
                f"{unexpected} failed as expected, not expected at approval. Review the mark."
            )
    if omitted:
        parts.append(f"{omitted} deselected.")
    extra_dropped = len(m.deselected) - omitted
    if extra_dropped and m.controls == reading.plan.controls:
        parts.append(
            f"{extra_dropped} more test{'s' if extra_dropped != 1 else ''} left out than at approval."
        )
    if missing:
        parts.append(f"{missing} missing.")
    parts.extend(_extra(new))
    if outcome.verdict != "allow" and reading.extra:
        parts.append("Whole suite not verified.")
    if not parts:
        parts.append("Coverage incomplete.")
    return " ".join(parts)


def _earlier(reading: receipts.Reading, m: receipts.Measurement) -> str:
    approved = set(reading.plan.cases)
    counts = Counter(a.outcome for a in m.attempts if a.case_id in approved)
    details: list[str] = []
    if m.report_exit is not None:
        n = counts["passed"]
        details.append(f"{n} recorded pass" + ("es" if n != 1 else "") + ".")
        for value, label in (
            ("skipped", "skipped"),
            ("failed", "failed"),
            ("error", "errored"),
            ("xfail", "expected failures"),
            ("xpass", "unexpected passes"),
        ):
            if counts[value]:
                details.append(f"{counts[value]} {label}.")
        missing = len(set(reading.plan.cases) - set(m.discovered))
        if missing:
            details.append(f"{missing} missing.")
        if m.deselected:
            details.append(f"{len(m.deselected)} deselected.")
        extra = reading.extra
        details.extend(
            _extra(Counter(a.outcome for a in m.attempts if a.case_id in extra))
        )
    else:
        details.append("Test count unknown.")
    if m.gap:
        details.append(_PROBLEMS.get(m.gap, _UNPROVED))
    details.append(f"Exit {m.status}.")
    if reading.earlier:
        details.append(
            "Recorded by an earlier version. This version has not judged it again."
        )
    if reading.clock_reversed:
        details.append(
            "The local clock is earlier than the recorded finish. Check the time before relying on this result."
        )
    return " ".join(details)


def hook_message(
    p: OpenProject,
    book: receipts.Recorder,
    reading: receipts.Reading,
    current: workspace.Snapshot | None,
) -> str | None:
    plan = reading.plan
    m = reading.result
    if (
        not m
        or reading.earlier
        or reading.previous_finish
        or reading.clock_reversed
        or m.hook_files is None
    ):
        return None
    if plan.hook_files is None:
        return "The suite changed. Review the project hooks with harness check approve."
    if plan.hook_files == m.hook_files:
        return None
    old = {item.key: item for item in plan.hook_files}
    new = {item.key: item for item in m.hook_files}
    labels: list[str] = []
    need: set[str] = set()
    for key in old.keys() | new.keys():
        before = old.get(key)
        after = new.get(key)
        if before and after and before.content == after.content:
            continue
        pin = after or before
        assert pin
        if pin.local:
            need.add(key)
            continue
        if pin.distribution:
            versions = " to ".join(
                x.version for x in (before, after) if x and x.version
            )
            labels.append(f"{pin.distribution} {versions}".strip())
        else:
            labels.append("private plugin")
    # Resolve relative names only on a change, at most one Git listing for
    # each of the measured and approved commits. Never trust a child path.
    for commit in dict.fromkeys((m.inputs.commit, plan.approved_commit)):
        if not need or not commit:
            break
        try:
            files = (
                current.files
                if current and current.commit == commit
                else workspace.manifest(p.repo, commit)[1]
            )
        except HarnessError, OSError, ValueError:
            continue
        for path in files:
            if not need:
                break
            key = book.hook_key(path)
            if key in need:
                need.remove(key)
                labels.append(path)
    if need:
        labels.append(f"{len(need)} unavailable")
    shown = visible(p, sorted(labels))
    return (
        "The suite changed. Review the project hooks with harness check approve. Changed hooks in "
        + ", ".join(name or "private file" for name in shown)
        + "."
    )


def render_local(
    reading: receipts.Reading, *, status: bool = False, hook_message: str | None = None
) -> str:
    m = reading.result
    if m is None:
        return "No finish recorded for the last check."
    historical = reading.earlier or reading.clock_reversed or reading.previous_finish
    words = _earlier(reading, m) if historical else _counts(reading)
    if hook_message:
        words = hook_message + " " + words
    if not historical and (not status or reading.outcome is None or m.status != 0):
        if reading.outcome is None and not m.gap and m.cause == "exit":
            words = f"Exit {m.status}. Test count unknown."
        else:
            words += f" Exit {m.status}."
    hints: list[str] = []
    if m.created:
        hints.append(
            f"{m.created} new file{'s' if m.created != 1 else ''} outside committed ignore rules."
        )
    if not m.cleanup:
        hints.append("Clean-up could not be verified.")
    elif m.remaining:
        hints.append(
            f"Clean-up found {m.remaining} remaining process{'es' if m.remaining != 1 else ''}."
        )
    elif m.left_count:
        hints.append(
            f"Clean-up found and removed {m.left_count} leftover process{'es' if m.left_count != 1 else ''}."
        )
    if reading.dated:
        hints.append("The earlier approval has ended.")
    outcome = reading.outcome
    if outcome and not m.gap and m.cause == "exit":
        if outcome.waived:
            used = Counter(
                w.expires for w in outcome.waivers if w.case_id in outcome.waived
            )
            for expiry, n in sorted(used.items()):
                hints.append(
                    f"{n} approved skip{'s' if n != 1 else ''} through {when(expiry)}."
                )
                if clock.read_ns() >= clock.parse_utc_stamp(expiry):
                    hints.append(
                        "The skip exception has since ended."
                        if n == 1
                        else "These skip exceptions have since ended."
                    )
        if outcome.reason == "mixed-skip" and set(reading.plan.cases).intersection(
            outcome.skipped
        ):
            hints.append(
                "Incomplete."
                if status
                else "Coverage incomplete. Run the skipped test and check again."
            )
        elif outcome.reason == "all-skipped":
            hints.append("Coverage incomplete. All tests were skipped.")
        elif outcome.reason in ("invalid-waiver", "expired-waiver"):
            hints.append("Coverage incomplete. The skip exception did not apply.")
        elif outcome.reason == "xpass":
            hints.append("Review the expected failure.")
        elif set(reading.plan.cases).difference(m.discovered):
            hints.append("Restore the missing test or ask for a suite review.")
        elif (
            outcome.verdict != "allow"
            and not m.code
            and not reading.approved_pass
            and "Coverage incomplete." not in words
        ):
            hints.append("Coverage incomplete. Review the test selection and result.")
    return (" " if status else "\n").join([words, *hints])


def _files(p: OpenProject, m: receipts.Measurement) -> list[str]:
    try:
        names = workspace.checked_files(p.repo, m.inputs.commit, m.inputs.manifest)
        shown = [v for v in visible(p, names) if v]
        hidden = m.inputs.files - len(shown)
        if hidden:
            shown.append(f"{hidden} file{'s' if hidden != 1 else ''} not listed.")
        return shown
    except HarnessError, ValueError, OSError:
        return ["The checked file list is unavailable."]


def drift(
    current: workspace.Snapshot, reading: receipts.Reading, then: str
) -> str | None:
    m = reading.result
    if not m or current.dirty is None or m.inputs.working is None:
        return "File comparison incomplete."
    if current.commit == m.inputs.commit and current.working == m.inputs.working:
        return None
    if current.tree == m.inputs.tree and current.working == m.inputs.working:
        return f"The commit changed. This result belongs to {then}."
    if reading.plan.controls and not m.gap:
        return f"Files have changed since that check. Only {then} was tested."
    return f"Files have changed since that command on {then}."


def read_latest(p: OpenProject, *, files: bool) -> list[str]:
    book = recorder(p)
    try:
        reading = book.latest()
    except receipts.UnreadableFormat as exc:
        return [
            f"Last recorded at {when(exc.stamp)}. This version cannot read this record format. Coverage unknown."
        ]
    stamp = when(clock.utc_stamp(clock.read_ns()))
    try:
        current = workspace.snapshot(p.repo)
    except HarnessError as exc:
        current = None
        written = problem(exc)
    else:
        state = {
            None: "File comparison incomplete.",
            True: "Uncommitted files are excluded.",
            False: "Tracked files match. No new files seen.",
        }[current.dirty]
        written = f"{short(p, current.commit)}. {state}"
    lines = [f"Here at {stamp}", f"Written   {written}"]
    plan = reading.plan if reading and not reading.dated else book.previous()
    if (
        reading is None
        and plan
        and clock.read_ns() >= clock.parse_utc_stamp(plan.expires)
    ):
        lines.append(
            "Checked   No recorded check here. The approval has ended. Run harness check approve."
        )
    elif reading is None:
        lines.append(
            "Checked   No recorded check here. Run harness check to record one."
        )
    elif reading.result is None:
        lines.append("Checked   No finish recorded for the last check.")
        if reading.dated:
            lines.append("The earlier approval has ended.")
    else:
        if reading.previous_finish:
            lines.append("Checked   No finish recorded for the last check.")
        m = reading.result
        then = short(p, m.inputs.commit)
        title = (
            "Previous finish"
            if reading.previous_finish
            else "Last recorded"
            if reading.plan.controls
            else "Last command started in a copy"
        )
        lines.append(
            f"Checked   {title} on {then} at {when(m.finished)}. "
            + render_local(
                reading,
                status=True,
                hook_message=hook_message(p, book, reading, current),
            )
        )
        if current and (change := drift(current, reading, then)):
            lines.append(change)
        try:
            argv, _, _ = book.archives.command(reading.plan.command)
            if runner.runtime(argv) != m.inputs.runtime:
                lines.append(_PROBLEMS["check_runtime"])
        except HarnessError, OSError, ValueError:
            lines.append("The earlier test environment could not be confirmed.")
        lines.append("Source    Local terminal. No verified agent link.")
        if files:
            lines.extend(_files(p, m))
    if plan and plan.generation == p.generation and (notice := renewal(plan.expires)):
        lines.append(notice)
    if book.archives.recovery_warning:
        lines.append(RECOVERY_WARNING)
    lines.extend(["Reviewed  No evidence here.", "Live      No current reading."])
    return lines


def run(argv: Sequence[str]) -> int:
    if list(argv) in (["--help"], ["-h"]):
        print("usage: harness status [--files]")
        return 0
    if list(argv) not in ([], ["--files"]):
        print("usage: harness status [--files]", file=sys.stderr)
        return 2
    try:
        try:
            project = open_project()
        except HarnessError as exc:
            if exc.code in (
                "project_unapproved",
                "project_uncommitted",
                "project_missing",
                "project_conflict",
                "project_invalid",
            ):
                # Inspect only the current enrollment. Turning checks off
                # does not authorize even a read of the previous history.
                local = resolve_project(paths.resolve(), purpose="off").enrollment
                if local is not None and not local.enabled:
                    print(
                        "Local checks are off here. Earlier records are kept. Run harness decision verify to inspect the history or harness check approve to turn checks on again."
                    )
                    return 0
            raise
        result = screened(project, read_latest(project, files=bool(argv)))
        with project.writing():
            print(result)
    except HarnessError as exc:
        print(problem(exc))
    except Exception:
        print(_UNAVAILABLE)
    return 0
