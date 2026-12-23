"""Collect an approved inventory or record one direct, offline command."""

import argparse
import fnmatch
import re
import shlex
import shutil
import sys
from collections import Counter
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Never

from harness_core import clock, files, terminal
from harness_core.errors import HarnessError
from harness_evidence import pytest_events, receipts, workspace
from harness_evidence import run as runner
from harness_evidence.pytest_events import PYTEST_SERIES, Report, tested

from . import status
from .project import OpenProject, open_project

DAY = 86400 * 10**9
_USAGE = "usage: harness check [approve [--env NAME] [--source DIR] [--timeout SECONDS] [--days DAYS] [--optional CASE=ALTERNATE] [--optional-days DAYS]]"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise HarnessError("check_usage")


def _options(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(prog="harness check approve", allow_abbrev=False)
    parser.add_argument("--source", action="append", default=[], metavar="DIR")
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
        fixed, _, parameters = s.partition("[")
        for value in secrets:
            if value in parameters or (
                value in fixed
                if len(value) >= 5
                else re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", fixed)
            ):
                return "private"
        return s or "private"

    cases = status.visible(p, report.selected)
    plugins: list[str] = []
    for item, title in zip(
        report.inventory, status.visible(p, report.plugins), strict=True
    ):
        name = label(title)
        release = " " + label(item.version) if item.version else ""
        hooks = ", ".join(label(v) for v in status.visible(p, item.hooks))
        plugins.append(f"{name}{release} ({hooks})")
    lines = [
        f"pytest {report.version}.",
        "Selection settings and filters: "
        + (
            ", ".join(label(v) for v in status.visible(p, report.settings))
            or "defaults"
        ),
        "Collection and execution plugins: " + (", ".join(plugins) or "built-ins"),
    ]
    for i, (case, kind) in enumerate(zip(cases, report.kinds, strict=True), 1):
        suffix = (
            " (reported only, definition outside this file)"
            if kind == "foreign-function"
            else ""
        )
        lines.append(f"{i}. {label(case)}{suffix}")
    try:
        earlier = book.previous()
    except HarnessError as exc:
        if exc.code not in ("check_key", "check_artifact", "check_shape"):
            raise
        earlier = None
        lines.append(
            "The earlier test list could not be read. Review the full list before approving."
        )
    if earlier and earlier.controls:
        new = set(map(book.archives.case, report.selected))
        old = set(earlier.cases)
        lines.append(
            f"Compared with the earlier approval, {len(new - old)} added and {len(old - new)} missing."
        )
        if old - new:
            lines.append("Review every missing test before replacing the list.")
        if report.controls != earlier.controls:
            lines.append("Selection, retry settings or hooks changed.")
    folders = ["."]
    for (_, reason), shown in zip(
        report.roots, status.visible(p, [r[0] for r in report.roots]), strict=True
    ):
        title = label(shown)
        source = {
            "person": "you selected it",
            "pytest": "pytest pythonpath",
            "build": "installed build of this project",
            "path": f"this environment imports from {title}",
            "editable": f"this environment imports from {title}",
        }[reason]
        folders.append(f"{title} ({source})")
    lines.insert(0, "Imports from the copy: " + ", ".join(folders))
    if report.unclear:
        shown_names = status.visible(p, [v for pair in report.unclear for v in pair])
        for i in range(0, len(shown_names), 2):
            title = label(shown_names[i])
            package = label(shown_names[i + 1])
            lines.extend(
                [
                    f"Ownership of {package} is uncertain. Use harness check approve --source {shlex.quote(title)} to take it from the copy.",
                    f"Without that option, the installed package keeps the name {package}.",
                ]
            )
    print(status.screened(p, lines))
    if report.unclear:
        _confirm("Keep the installed packages for these names?")


def _exceptions(
    report: Report | None, specs: Sequence[str], expires: str
) -> tuple[tuple[str, str, str, str], ...]:
    result: list[tuple[str, str, str, str]] = []
    pairs: dict[int, int] = {}
    for spec in specs:
        left, _, right = spec.partition("=")
        if report is None or not left.isdecimal() or not right.isdecimal():
            raise HarnessError("check_exception")
        try:
            index, alternate = int(left), int(right)
        except ValueError:
            raise HarnessError("check_exception") from None
        if (
            not (
                1 <= index <= len(report.selected)
                and 1 <= alternate <= len(report.selected)
            )
            or index == alternate
            or index in pairs
        ):
            raise HarnessError("check_exception")
        pairs[index] = alternate
    if pairs.keys() & set(pairs.values()):
        raise HarnessError("check_exception")
    if report is None:
        return ()
    for index, alternate in pairs.items():
        reason = _ask(f"Why may case {index} be skipped if case {alternate} passes? ")
        result.append(
            (
                report.selected[index - 1],
                report.selected[alternate - 1],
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


def _excluded_file(name: str, settings: list[str]) -> bool:
    for setting in settings:
        args = iter(shlex.split(setting.partition("=")[2]))
        for arg in args:
            option, sep, value = arg.partition("=")
            if option not in ("--ignore", "--ignore-glob"):
                continue
            path = (value if sep else next(args, "")).removeprefix("./").rstrip("/")
            if path and (
                fnmatch.fnmatchcase(name, path)
                if option == "--ignore-glob"
                else name == path or name.startswith(path + "/")
            ):
                return True
    return False


def _shared_suite(p: OpenProject) -> tuple[tuple[str, ...], bool]:
    """The command of the shared file, and whether its program is the one in the project's own `.venv`.

    That file can say only `python`, and many machines have no program of this name outside an environment.
    """
    try:
        return runner.resolve(p.argv), False
    except HarnessError as exc:
        if exc.code != "check_executable":
            raise
    own = str(p.repo.root / ".venv/bin/python")
    if not shutil.which(own):
        raise HarnessError("check_python")
    return runner.resolve((own, *p.argv[1:])), True


def approve(options: argparse.Namespace) -> int:
    p = open_project(approve=True)
    snap = workspace.snapshot(p.repo)
    if snap.dirty is not False:
        raise HarnessError("check_dirty")
    book = status.recorder(p)
    argv, own = (
        _shared_suite(p) if p.argv else (runner.resolve(_private_command()), False)
    )
    selected = bool(p.argv) and runner.direct(argv)
    names = tuple(options.env)
    runner.variables(names)
    sources = tuple(options.source)
    if sources and not selected:
        raise HarnessError("check_source")
    roots = workspace.source_roots(snap, sources)
    budget = int(options.timeout)
    expires = clock.utc_stamp(options.now + int(options.days) * DAY)
    optional_end = clock.utc_stamp(options.now + int(options.optional_days) * DAY)
    label = status.short(p, snap.commit)
    command = " ".join(p.argv) if p.argv else "a private command"
    shown = status.visible(p, (argv[0],))[0]
    if own:
        shown = shown or ".venv/bin/python in this project"
    lines = [
        f"Proposed local check on {label} with {command}.",
        *(["This terminal has no python on its path."] if own else []),
        f"Executable: {shown or 'private path'} (pinned locally).",
        f"Time budget: {budget} seconds. Change it with --timeout or the approval period with --days.",
        "Environment names: "
        + (", ".join(names) if names else "none. Use --env NAME to select one."),
    ]
    if selected:
        lines.append(
            "Pytest starts at the copied project root. Settings in parent folders are excluded."
        )
        if sources:
            lines.append(
                "Requested source folders: "
                + ", ".join(v or "private" for v in status.visible(p, sources))
            )
    elif runner.direct(argv):
        lines.append(
            "This command will be reported by its result only. For test counts, set the project's suite to pytest with harness project propose --suite pytest."
        )
    else:
        lines.append("Only the command exit can be recorded. Test count unknown.")
    print(status.screened(p, lines))
    report = None
    omitted_count = 0
    unreadable: list[str] = []
    folders: set[str] = set()
    if selected:
        _confirm("Collection runs project code in a clean copy. Collect now?")
        with _scratch(p) as root:
            with workspace.export_verified(p.repo, root, snap):
                trial = runner.run_suite(
                    argv,
                    root,
                    timeout=budget,
                    collect=True,
                    diagnostics=True,
                    checkout=p.repo.root,
                    roots=roots,
                    passthrough=names,
                )
        report = trial.report
        if trial.gap in ("check_working_import", "check_external_import"):
            if (
                report
                and report.external
                and (
                    report.external in roots.candidates
                    or any(
                        name.startswith(report.external + "/") for name in snap.files
                    )
                )
            ):
                root_hint = status.visible(p, (report.external,))[0]
                if root_hint:
                    print(
                        status.screened(
                            p,
                            [
                                f"The copied source folder {root_hint} did not supply the installed module."
                            ],
                        )
                    )
            raise HarnessError("check_install")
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
        if not tested(report.version):
            print(
                "This runner is outside the tested pytest versions ("
                + ", ".join(PYTEST_SERIES)
                + "). Coverage cannot be confirmed."
            )
        if report.python not in pytest_events.TESTED_PYTHON:
            print(
                "This project is outside the tested Python series ("
                + ", ".join(pytest_events.TESTED_PYTHON)
                + "). Check your interpreter before relying on these results."
            )
        _settings(p, report, names, book)
        kinds = Counter(report.kinds)
        kinds.pop("python", None)
        if kinds:
            if "legacy-python" in kinds:
                print(
                    "On Python 3.11 or earlier, observing test bodies can slow a run by about 40%. These results are reported by pytest alone."
                )
            for kind, n in sorted(kinds.items()):
                if kind == "foreign-function":
                    print(
                        f"{n} reported only. The function is defined elsewhere. Define it in its own test file or use functools.wraps on the decorator."
                    )
                elif kind != "legacy-python":
                    print(
                        f"{n} test{'s' if n != 1 else ''} of a kind this tool cannot observe: {kind}. These are reported by pytest alone."
                    )
            _confirm("Accept these reported results without body observation?")
        omitted_count = len(report.deselected)
        controls = [
            v for v in report.settings if v.startswith(("options=", "command="))
        ]
        if any("--ignore" in option for option in controls):
            with _scratch(p) as root:
                with workspace.export_verified(p.repo, root, snap):
                    inventory = runner.run_suite(
                        argv,
                        root,
                        timeout=budget,
                        collect=True,
                        full_collection=True,
                        diagnostics=True,
                        checkout=p.repo.root,
                        roots=roots,
                        passthrough=names,
                    )
            full = inventory.report
            # A failing conftest may identify its collection directory. Only
            # accept directories evidenced by the same committed manifest.
            if full and any(path not in snap.files for path in full.error_files):
                folders = {
                    str(parent)
                    for filename in snap.files
                    for parent in Path(filename).parents
                    if parent != Path(".")
                }
            if (
                inventory.gap
                or not full
                or inventory.cause != "exit"
                or inventory.status not in (0, 1, 2)
                or (inventory.status and not full.error_files)
                or not all(
                    (path in snap.files or path in folders)
                    and _excluded_file(path, controls)
                    for path in full.error_files
                )
                or not set(report.selected) <= set(full.discovered)
            ):
                raise HarnessError("check_inventory")
            omitted_count = len(set(full.discovered).difference(report.selected))
            unreadable = sorted(set(full.error_files))
        if omitted_count or unreadable:
            if not any(
                choice.startswith(("-m", "-k", "--ignore", "--deselect"))
                for option in controls
                for choice in shlex.split(option.partition("=")[2])
            ):
                raise HarnessError("check_inventory")
            if omitted_count:
                print(
                    f"{omitted_count} test{'s' if omitted_count != 1 else ''} left out by the selection settings above."
                )
            if unreadable:
                display = status.visible(p, unreadable)
                counts = Counter(
                    "folder" if path in folders else "file" for path in unreadable
                )
                labels = " and ".join(
                    f"{n} {kind}{'s' if n != 1 else ''}"
                    for kind, n in sorted(counts.items())
                )
                print(
                    status.screened(
                        p,
                        [
                            f"{labels} could not be read as tests.",
                            *(v or "private file" for v in display),
                        ],
                    )
                )
            _confirm("Approve only the selected tests?")
    if options.optional:
        print(
            f"Skip exceptions end on {status.when(optional_end)}. Those tests are required again afterwards."
        )
    exceptions = _exceptions(report, options.optional, optional_end)
    if report:
        count = len(report.selected)
        retry = "Retry settings detected." if report.retry else "No retries."
        optional = len(exceptions)
        omitted = (
            ("No optional tests." if omitted_count or unreadable else "No exclusions.")
            if not optional
            else "1 excluded when its substitute passes."
            if optional == 1
            else f"{optional} excluded when their substitutes pass."
        )
        print(
            f"{count} test{'s' if count != 1 else ''} found. {count - optional} required. {omitted} {retry}"
        )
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
            sources=sources,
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
                            "decision_gap",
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
                    roots=workspace.source_roots(snap, approval.sources),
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
        return result.status or 3
    if not direct:
        print(f"Started the command in a copy of {then}.")
    try:
        current = workspace.snapshot(p.repo)
    except OSError, ValueError, HarnessError:
        current = None
    saved = False
    accepted = False
    try:
        with p.writing():
            reading = book.finish(admission, result, created=changes.created)
            saved = True
            lines = [
                f"Recorded {status.when(result.finished)}. "
                + status.render_local(
                    reading, hook_message=status.hook_message(p, book, reading, current)
                )
            ]
            change = (
                status.drift(current, reading, then)
                if current
                else "File comparison incomplete."
            )
            if change:
                lines.append(change)
            if book.archives.recovered:
                lines.append(
                    "A damaged recovery marker was set aside. Earlier records were kept."
                )
            output = status.screened(p, lines)
        print(output)
        accepted = (
            reading.successful
            if direct
            else result.gap is None and result.cause == "exit"
        )
    except Exception as exc:
        if not saved:
            print("Result not saved. Earlier records keep their original dates.")
        if (
            saved
            and isinstance(exc, HarnessError)
            and exc.code in ("project_private", "check_private", "decision_private")
        ):
            print("Result saved. Private data prevented display.")
        elif isinstance(exc, HarnessError):
            if (
                exc.code == "decision_conflict"
                and clock.read_ns()
                >= clock.parse_utc_stamp(admission.approval.plan.expires)
            ):
                print(
                    "The approval ended during this run. Renew with harness check approve."
                )
            else:
                print(status.problem(exc))
        elif saved:
            print("Result saved. Use harness status to read it.")
    if book.archives.recovery_warning:
        print(status.RECOVERY_WARNING)
    return result.status or (0 if accepted else 3)


def run(argv: Sequence[str]) -> int:
    try:
        if not argv:
            return _execute(open_project())
        if list(argv) in (["-h"], ["--help"]):
            print(_USAGE)
            print(
                "Exit 0 for a saved result when all required and new tests pass and each optional test passes or has a current approved skip with a passing substitute. A successful saved result-only command also returns 0. Exit 3 if the command succeeded but the check is incomplete or unsaved, 2 if it did not start. Other command exits are preserved.\nRedirected pytest output masks --env values of five characters or more. Shorter values are visible."
            )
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
