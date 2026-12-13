"""Collect an approved inventory or record one direct, offline command."""

import argparse
import shlex
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Never

from harness_core import clock, files, terminal
from harness_core.errors import HarnessError
from harness_evidence import receipts, workspace
from harness_evidence import run as runner
from harness_evidence.pytest_events import TESTED_PYTEST, Report

from . import status
from .project import OpenProject, open_project

DAY = 86400 * 10**9
_USAGE = "usage: harness check [approve [--env NAME] [--timeout SECONDS] [--days DAYS] [--optional CASE=ALTERNATE] [--optional-days DAYS]]"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise HarnessError("check_usage")


def _options(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(prog="harness check approve", allow_abbrev=False)
    parser.add_argument("--env", action="append", default=[], metavar="NAME")
    parser.add_argument(
        "--optional", action="append", default=[], metavar="CASE=ALTERNATE"
    )
    parser.add_argument("--days", default="90")
    parser.add_argument("--optional-days")
    parser.add_argument("--timeout", default="3600", metavar="SECONDS")
    for option in ("--timeout", "--days", "--optional-days"):
        if sum(item.partition("=")[0] == option for item in argv) > 1:
            parser.error("repeated")
    args = parser.parse_args(argv)
    args.now = clock.read_ns()
    available = clock.parse_utc_stamp("9999-12-31T23:59:59.999Z") - args.now

    def period(option: str, value: str, limit: int) -> int:
        try:
            number = int(value)
        except ValueError:
            number = 0
        if not value.isascii() or not value.isdecimal() or not 1 <= number <= limit:
            parser.exit(
                2,
                f"usage: harness check approve. {option} needs a positive whole number. The maximum is {limit}.\n",
            )
        return number

    args.days = period("--days", args.days, available // DAY)
    args.timeout = period("--timeout", args.timeout, available // 10**9)
    if args.optional_days is not None:
        if not args.optional:
            parser.error("orphaned option")
        args.optional_days = period("--optional-days", args.optional_days, args.days)
    else:
        args.optional_days = min(7, args.days)
    return args


def _ask(prompt: str) -> str:
    if terminal.refusal():
        raise HarnessError("project_declined")
    try:
        return input(prompt).strip()
    except EOFError:
        raise HarnessError("project_declined") from None


def _confirm(prompt: str) -> None:
    if _ask(prompt + " [y/N] ").casefold() not in ("yes", "y"):
        raise HarnessError("project_declined")


def _private_command() -> tuple[str, ...]:
    raw = _ask("Private command to run directly (no shell or secrets): ")
    try:
        args = tuple(shlex.split(raw))
    except ValueError:
        raise HarnessError("check_command") from None
    if not args or any(a in ("|", "&&", ";", "||", ">", "<", "&") for a in args):
        raise HarnessError("check_command")
    return args


def _settings(
    p: OpenProject, report: Report, names: tuple[str, ...], book: receipts.Recorder
) -> None:
    # Names can contain data-derived parameters. Never echo a supplied value.
    secrets = tuple(v for v in runner.variables(names).values() if v)

    def label(s: str) -> str:
        return "private" if not s or any(v in s for v in secrets) else s

    cases = status.visible(p, report.discovered)
    lines = [
        f"pytest {report.version}.",
        "Selection settings and filters: "
        + (
            ", ".join(label(v) for v in status.visible(p, report.settings))
            or "defaults"
        ),
        "Collection and execution plugins: "
        + (
            ", ".join(label(v) for v in status.visible(p, report.plugins))
            or "built-ins"
        ),
    ]
    lines.extend(f"{i}. {label(case)}" for i, case in enumerate(cases, 1))
    earlier = book.previous()
    if earlier and earlier.controls:
        new = set(map(book.archives.case, report.discovered))
        old = set(earlier.cases)
        lines.append(
            f"Compared with the earlier approval, {len(new - old)} added and {len(old - new)} missing."
        )
        if old - new:
            lines.append("Review every missing test before replacing the list.")
        if report.controls != earlier.controls:
            lines.append("Selection or retry settings changed.")
    print(status.screened(p, lines))


def _exceptions(
    report: Report | None, specs: Sequence[str], expires: str
) -> tuple[tuple[str, str, str, str], ...]:
    result: list[tuple[str, str, str, str]] = []
    for spec in specs:
        left, _, right = spec.partition("=")
        if report is None or not left.isdecimal() or not right.isdecimal():
            raise HarnessError("check_exception")
        index, alternate = int(left), int(right)
        if (
            not (
                1 <= index <= len(report.discovered)
                and 1 <= alternate <= len(report.discovered)
            )
            or index == alternate
        ):
            raise HarnessError("check_exception")
        reason = _ask(f"Why may case {index} be skipped if case {alternate} passes? ")
        result.append(
            (
                report.discovered[index - 1],
                report.discovered[alternate - 1],
                reason,
                expires,
            )
        )
    return tuple(result)


@contextmanager
def _scratch(p: OpenProject) -> Generator[Path]:
    base = Path(gettempdir()).resolve()
    if base.is_relative_to(p.repo.root):
        base = p.paths.cache
        if base.resolve().is_relative_to(p.repo.root):
            raise HarnessError("check_export")
        files.ensure_private_dir(base)
    with TemporaryDirectory(dir=base) as folder:
        # Stop ancestor configuration discovery outside the copy. A real
        # config in the commit always takes precedence over this empty parent.
        parent = Path(folder).resolve()
        if p.argv:
            (parent / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        yield parent / "source"


def approve(options: argparse.Namespace) -> int:
    p = open_project(approve=True)
    snap = workspace.snapshot(p.repo)
    if snap.dirty is not False:
        raise HarnessError("check_dirty")
    book = status.recorder(p)
    argv = runner.resolve(p.argv or _private_command())
    selected = bool(p.argv) and runner.direct(argv)
    names = tuple(options.env)
    runner.variables(names)
    roots = workspace.source_roots(snap)
    budget = int(options.timeout)
    expires = clock.utc_stamp(options.now + int(options.days) * DAY)
    optional_end = clock.utc_stamp(options.now + int(options.optional_days) * DAY)
    label = status.short(p, snap.commit)
    command = " ".join(p.argv) if p.argv else "a private command"
    shown = status.visible(p, (argv[0],))[0]
    lines = [
        f"Proposed local check on {label} with {command}.",
        f"Executable: {shown or 'private path'} (pinned locally).",
        f"Time budget: {budget} seconds. Change it with --timeout or the approval period with --days.",
        "Environment names: "
        + (", ".join(names) if names else "none. Use --env NAME to select one."),
    ]
    if selected:
        safe_roots = status.visible(p, roots)
        lines.append(
            "Pytest starts at the copied project root. Settings in parent folders are excluded."
        )
        lines.append(
            "Import from the copy first: "
            + ", ".join([".", *(r or "private source folder" for r in safe_roots)])
        )
    elif runner.direct(argv):
        lines.append(
            "This command will be reported by its result only. For test counts, set the project's suite to pytest with harness project propose --suite pytest."
        )
    else:
        lines.append("Only the command exit can be recorded. Test count unknown.")
    print(status.screened(p, lines))
    report = None
    if selected:
        _confirm("Collection runs project code in a clean copy. Collect now?")
        with _scratch(p) as root:
            with workspace.export_verified(p.repo, root, snap):
                trial = runner.run_suite(
                    argv,
                    root,
                    timeout=budget,
                    collect=True,
                    checkout=p.repo.root,
                    roots=roots,
                    passthrough=names,
                )
        report = trial.report
        if trial.gap:
            raise HarnessError(trial.gap)
        if (
            trial.cause != "exit"
            or trial.status
            or not report
            or not report.discovered
            or report.errors
        ):
            raise HarnessError("check_inventory")
        if report.version not in TESTED_PYTEST:
            print(
                "This runner is outside the tested pytest versions ("
                + ", ".join(TESTED_PYTEST)
                + "). Coverage cannot be confirmed."
            )
        _settings(p, report, names, book)
        if report.deselected:
            raise HarnessError("check_inventory")
        count = len(report.discovered)
        retry = "Retry settings detected." if report.retry else "No retries."
        print(
            f"{count} test{'s' if count != 1 else ''} found. {count - len(options.optional)} required. No exclusions. {retry}"
        )
    if options.optional:
        print(
            f"Skip exceptions end on {status.when(optional_end)}. Those tests are required again afterwards."
        )
    exceptions = _exceptions(report, options.optional, optional_end)
    if not p.confirm_privacy():
        raise HarnessError("project_declined")
    _confirm(f"Record this suite here through {status.when(expires)}?")
    # An approval must refer to the commit the person actually reviewed.
    if workspace.snapshot(p.repo) != snap:
        raise HarnessError("check_race")
    with p.enroll():
        book.approve(
            argv,
            snap,
            report,
            timeout=budget,
            expires=expires,
            names=names,
            exceptions=exceptions,
        )
    print("Approved locally. Run harness check when ready.")
    return 0


def _execute(p: OpenProject) -> int:
    book = status.recorder(p)
    snap = workspace.snapshot(p.repo)
    then = status.short(p, snap.commit)
    result: runner.Execution | None = None
    direct = False
    admission: receipts.Start | None = None
    changes = workspace.Changes()
    with _scratch(p) as root:
        try:
            with workspace.export_verified(p.repo, root, snap) as changes:
                with p.writing():
                    try:
                        admission = book.begin(snap)
                        approval = admission.approval
                    except HarnessError as exc:
                        if exc.code not in (
                            "state_lock_busy",
                            "file_no_space",
                            "file_io_error",
                            "decision_sqlite_version",
                        ):
                            raise
                        approval = book.permission()
                direct = approval.plan.controls is not None
                if notice := status.renewal(approval.plan.expires):
                    print(notice)
                if snap.dirty is None:
                    print("File comparison incomplete.")
                if direct:
                    print(
                        f"Uncommitted files are excluded. Checking only {then}."
                        if snap.dirty
                        else f"Checking {then} in a clean copy.",
                        flush=True,
                    )
                elif snap.dirty:
                    print("Uncommitted files are excluded.")

                @contextmanager
                def before() -> Generator[None]:
                    with p.writing():
                        if admission is not None:
                            book.current(admission)
                        elif book.permission() != approval:
                            raise HarnessError("project_changed")
                        yield

                result = runner.run_suite(
                    approval.argv,
                    root,
                    timeout=approval.plan.timeout,
                    before=before,
                    checkout=p.repo.root,
                    roots=workspace.source_roots(snap),
                    passthrough=approval.names,
                    diagnostics=True,
                    exit_only=not direct,
                )
        except HarnessError as exc:
            if result is None:
                raise
            result = replace(result, gap=exc.code)
    if admission is None:
        print(
            f"Exit {result.status}. Result not saved. Earlier records keep their original dates."
        )
        return result.status
    if not direct:
        print(f"Started the command in a copy of {then}.")
    try:
        current = workspace.snapshot(p.repo)
    except OSError, ValueError, HarnessError:
        current = None
    saved = False
    try:
        with p.writing():
            reading = book.finish(admission, result, created=changes.created)
            saved = True
            lines = [
                f"Recorded {status.when(result.finished)}. "
                + status.render_local(reading)
            ]
            change = (
                status.drift(current, reading, then)
                if current
                else "File comparison incomplete."
            )
            if change:
                lines.append(change)
            output = status.screened(p, lines)
        print(output)
    except Exception as exc:
        if not saved:
            print("Result not saved. Earlier records keep their original dates.")
        if isinstance(exc, HarnessError):
            print(status.problem(exc))
        elif saved:
            print("Result saved. Use harness status to read it.")
    return result.status


def run(argv: Sequence[str]) -> int:
    try:
        if not argv:
            return _execute(open_project())
        if list(argv) in (["-h"], ["--help"]):
            print(_USAGE)
            return 0
        if argv[0] != "approve":
            raise HarnessError("check_usage")
        return approve(_options(argv[1:]))
    except SystemExit as exc:
        return int(str(exc.code))
    except KeyboardInterrupt:
        print("Check cancelled. Coverage incomplete.")
        return 130
    except HarnessError as exc:
        if exc.code == "check_usage":
            print(_USAGE, file=sys.stderr)
        else:
            print(status.problem(exc))
        return 2
    except Exception:
        print(
            "Could not confirm the command result. Run harness status to check the record."
        )
        return 1
