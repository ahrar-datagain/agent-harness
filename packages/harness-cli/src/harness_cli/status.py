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
    "check_attributes": "Git attributes changed or omitted files during export. No verified copy could be made.",
    "check_changed": "The checked copy changed during the run. Coverage unknown.",
    "check_pointer": "The commit contains a file pointer whose contents are unavailable.",
    "check_race": "The files or the recorded run changed during this read. Try again.",
    "check_unmerged": "File comparison incomplete.",
    "check_working_import": "Code was loaded from the working folder, not from the checked copy.",
    "check_unobserved_import": "Could not confirm that code from the checked copy ran.",
    "check_clock": "This machine could not confirm the timing of the run.",
    "check_runtime": "The test environment changed. Check again.",
    "check_exit": "The report disagrees with the command exit. Coverage unknown.",
    "check_incomplete": "The test report ended early. Coverage unknown.",
    "check_pytest_version": "This pytest version is outside the tested set. Coverage unknown.",
    "check_dirty": "Review a clean commit before approving these checks.",
    "check_inventory": "No complete test list was collected. Review the selection and try again.",
    "check_exception": "Review the selected case, alternate test and expiry.",
    "check_env_name": "Choose a distinct application variable. The runner reserves its own settings.",
    "check_env_missing": "An approved environment variable is missing. No tests started.",
    "check_pinned_missing": "The approved executable is missing. Run harness check approve.",
    "check_executable": "The proposed executable could not be found.",
    "check_command": "Enter one offline command without shell operators.",
    "check_ownership": "This machine could not confirm process ownership. No tests started.",
    "check_timeout": "Choose a positive time budget.",
    "decision_sqlite_version": "Decisions require SQLite 3.51.3 or later.",
    "decision_format": "This decision history requires format 2. Open it with its original reader.",
}
_UNPROVED = "This result cannot support a claim. Check the source or run again."
_UNAVAILABLE = "Records unavailable. Try harness decision verify."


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
    if m.controls != reading.plan.controls:
        parts.append(
            "The suite changed. Review the changes before accepting a new baseline."
        )
    if any(a.number > 1 for a in m.attempts):
        parts.append(
            "A retry hid a failure. Review the first attempt."
            if "retry-hidden" in outcome.issues
            else "Repeated test attempts. Coverage incomplete."
        )
    if not m.attempts:
        parts.append("No tests ran. Check the selection.")
    elif reading.approved_pass:
        qualifier = " approved tests" if reading.extra else ""
        parts.append(f"{total} of {total}{qualifier} passed.")
    elif old["xpass"]:
        parts.append(
            f"{old['passed']} of {total} passed as planned. {old['xpass']} unexpected pass{'es' if old['xpass'] != 1 else ''}."
        )
    elif old["failed"] or old["error"]:
        parts.append(f"{old['failed'] + old['error']} of {total} failed.")
    elif old["passed"] < total:
        parts.append(f"{old['passed']} of {total} passed.")
    if old["skipped"]:
        parts.append(f"{old['skipped']} skipped.")
    if old["xfail"]:
        parts.append(f"{old['xfail']} failed as expected.")
    if omitted:
        parts.append(f"{omitted} deselected.")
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
    details.extend(
        [
            f"Exit {m.status}.",
            "Recorded by an earlier version. This version has not judged it again.",
        ]
    )
    return " ".join(details)


def render_local(reading: receipts.Reading, *, status: bool = False) -> str:
    m = reading.result
    if m is None:
        return "No finish recorded for the last check."
    words = _earlier(reading, m) if reading.earlier else _counts(reading)
    if not reading.earlier and (not status or reading.outcome is None):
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
        elif outcome.reason == "xpass":
            hints.append("Review the expected failure.")
        elif set(reading.plan.cases).difference(m.discovered):
            hints.append("Restore the missing test or ask for a suite review.")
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
    current = workspace.snapshot(p.repo)
    stamp = when(clock.utc_stamp(clock.read_ns()))
    here = short(p, current.commit)
    state = {
        None: "File comparison incomplete.",
        True: "Uncommitted files are excluded.",
        False: "Tracked files match. No new files seen.",
    }[current.dirty]
    lines = [f"Here at {stamp}", f"Written   {here}. {state}"]
    if reading is None:
        lines.append(
            "Checked   No recorded check here. Run harness check to record one."
        )
    elif reading.result is None:
        lines.append("Checked   No finish recorded for the last check.")
    else:
        m = reading.result
        then = short(p, m.inputs.commit)
        title = (
            "Last recorded"
            if reading.plan.controls
            else "Last command started in a copy"
        )
        lines.append(
            f"Checked   {title} on {then} at {when(m.finished)}. "
            + render_local(reading, status=True)
        )
        if change := drift(current, reading, then):
            lines.append(change)
        try:
            argv, _ = book.archives.command(reading.plan.command)
            if runner.runtime(argv) != m.inputs.runtime:
                lines.append(_PROBLEMS["check_runtime"])
        except HarnessError, OSError, ValueError:
            lines.append("The earlier test environment could not be confirmed.")
        lines.append("Source    Local terminal. No verified agent link.")
        if files:
            lines.extend(_files(p, m))
    plan = reading.plan if reading and not reading.dated else book.previous()
    if plan and plan.generation == p.generation and (notice := renewal(plan.expires)):
        lines.append(notice)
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
            if exc.code == "project_unapproved":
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
