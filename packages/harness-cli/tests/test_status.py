"""Status can say what is known here without running any project code."""

from unittest.mock import patch

import pytest

from harness_cli import main

from .test_check import approval, command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout


def test_status_is_local_and_dated(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    assert main(["status"]) == 0
    assert "No recorded check here" in capsys.readouterr().out
    assert main(["check"]) == 0
    capsys.readouterr()
    (checkout.root / "test_demo.py").write_text("raise RuntimeError('never run')\n")
    with patch("harness_evidence.run.run_suite", side_effect=AssertionError()):
        assert main(["status"]) == 0
    out = capsys.readouterr().out
    for part in (
        "Written",
        "Last recorded",
        "UTC",
        "Files have changed since that check",
        "Local terminal. No verified agent link.",
        "Reviewed  No evidence here.",
        "Live      No current reading.",
    ):
        assert part in out
    assert "never run" not in out
    assert main(["check"]) == 0
    assert "Uncommitted files are excluded." in capsys.readouterr().out


def test_private_names_never_reach_files_listing(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    name = ".en" + "v"
    checkout.add(name, "synthetic\n")
    approval(checkout)
    assert main(["check"]) == 0
    capsys.readouterr()
    assert main(["status", "--files"]) == 0
    out = capsys.readouterr().out
    assert "test_demo.py" in out and "1 file not listed" in out and name not in out


def test_other_command_cannot_claim_a_pass(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "run.py",
        "from pathlib import Path\nPath('note').write_text('x')\nraise SystemExit(4)\n",
    )
    assert command(checkout, "python run.py") == 0
    assert main(["check"]) == 4
    (checkout.root / "run.py").unlink()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.count("Exit 4. Test count unknown.") == 2
    assert "1 new file" in out and "tests passed" not in out


@pytest.mark.parametrize(
    "args",
    [
        ["check", "unknown"],
        ["status", "--private-value"],
        ["check", "approve", "--timeout", "0"],
    ],
)
def test_bad_flags_are_value_free(
    checkout: Repo, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(args) == 2
    output = capsys.readouterr()
    assert "private-value" not in output.out + output.err
    assert "usage: harness " + args[0] in output.err


@pytest.mark.parametrize("build", ["judge_version", "run.adapter_version"])
def test_earlier_build_keeps_counts_and_time_without_rejudging(
    checkout: Repo, capsys: pytest.CaptureFixture[str], build: str
) -> None:
    from harness_cli.project import open_project
    from harness_cli.status import recorder
    from harness_core.checks import coverage

    approval(checkout)
    assert main(["check"]) == 0
    record = recorder(open_project()).latest()
    assert record and record.result
    when = record.result.finished[:16].replace("T", " ")
    capsys.readouterr()
    with (
        patch("harness_evidence.receipts." + build, return_value="a" * 64),
        patch.object(coverage, "check_coverage", side_effect=AssertionError) as judge,
    ):
        assert main(["status"]) == 0
        judge.assert_not_called()
    output = capsys.readouterr().out
    assert "Recorded by an earlier version." in output and when in output
    assert "2 recorded passes" in output and "2 of 2 passed" not in output
    assert "This version has not judged it again." in output


def test_unknown_measurement_format_keeps_its_date(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import Any

    from harness_cli.project import open_project
    from harness_cli.status import recorder
    from harness_core.errors import HarnessError
    from harness_evidence.artifacts import Archives
    from harness_evidence.receipts import Measurement

    checkout.add("run.py", "pass\n")
    assert command(checkout, "python run.py") == 0
    assert main(["check"]) == 0
    record = recorder(open_project()).latest()
    assert record and record.result
    stamp = record.result.finished[:16].replace("T", " ")
    original = Archives.load

    def newer(self: Archives, key: str, cls: Any) -> Any:
        if cls is Measurement:
            raise HarnessError("check_shape")
        return original(self, key, cls)

    capsys.readouterr()
    with patch.object(Archives, "load", newer):
        assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert stamp in out and "cannot read this record format" in out


def test_working_import_gets_its_own_warning(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    (checkout.root / "src").mkdir()
    checkout.add("src/example_source.py", "answer=41\n")
    from .test_project_resolution import configure

    checkout.add(
        "test_demo.py",
        "def test_main():\n    import example_source\n    assert example_source.answer in (41,42)\n",
    )
    configure(checkout)
    assert main(["check", "approve", "--source", "src"]) == 0
    assert main(["check"]) == 0
    assert "1 of 1 passed." in capsys.readouterr().out
    checkout.add(
        "test_demo.py",
        f"def test_main():\n    import sys\n    sys.path.insert(0,{str(checkout.root / 'src')!r})\n    import example_source\n    assert example_source.answer==42\n",
    )
    checkout.commit()
    (checkout.root / "src" / "example_source.py").write_text("answer=42\n")
    assert main(["check"]) == 3
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert (
        "Code was loaded from the working folder" in out and "1 of 1 passed" not in out
    )


def test_file_race_during_run_is_visible_immediately(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import Any

    from harness_evidence import run

    approval(checkout)
    capsys.readouterr()
    original = run.run_suite

    def changed(*args: Any, **kwargs: Any) -> run.Execution:
        result = original(*args, **kwargs)
        (checkout.root / "application.py").write_text("x=3\n")
        return result

    with patch.object(run, "run_suite", side_effect=changed):
        assert main(["check"]) == 0
    assert "Files have changed since that check." in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["check", "status"])
def test_help_can_be_read_before_enrollment(
    checkout: Repo, cmd: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([cmd, "--help"]) == 0
    assert "usage: harness " + cmd in capsys.readouterr().out


def test_off_and_missing_approval_are_different(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import decisions

    from .test_project_resolution import configure

    configure(checkout)
    assert main(["status"]) == 0
    assert "Local approval is missing or ended." in capsys.readouterr().out
    checkout.add("test_demo.py", "def test_example(): pass\n")
    checkout.commit()
    assert main(["check", "approve"]) == 0
    assert main(["project", "off"]) == 0
    capsys.readouterr()
    with patch.object(
        decisions.DecisionStore, "read_family", side_effect=AssertionError
    ):
        assert main(["status"]) == 0
    assert capsys.readouterr().out.strip() == (
        "Local checks are off here. Earlier records are kept. "
        "Run harness decision verify to inspect the history or harness check approve to turn checks on again."
    )


def test_expired_is_not_an_explicit_off(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import clock

    checkout.add("run.py", "pass\n")
    assert command(checkout, "python run.py") == 0
    assert main(["check"]) == 0
    capsys.readouterr()
    later = clock.read_ns() + 91 * 86400 * 10**9
    with patch.object(clock.SystemClock, "now_ns", return_value=later):
        assert main(["check"]) != 0
        assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "Local approval is missing or ended." in output
    assert "The earlier approval has ended." in output
    assert "Local checks are off here." not in output


def test_day_eight_keeps_approval_then_warns_in_the_last_week(
    checkout: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from harness_core import clock

    checkout.add("run.py", "pass\n")
    assert command(checkout, "python run.py") == 0
    capsys.readouterr()
    elapsed = 0

    def now(self: object) -> int:
        return time.time_ns() + elapsed * 86400 * 10**9

    monkeypatch.setattr(clock.SystemClock, "now_ns", now)
    for elapsed in (8, 82, 83, 89):
        assert main(["check"]) == 0
        assert main(["status"]) == 0
        text = capsys.readouterr().out
        assert text.count("Approval ends on ") == (2 if elapsed >= 83 else 0)
        if elapsed >= 83:
            assert text.count("Renew with harness check approve.") == 2
    elapsed = 90
    assert main(["check"]) == 2
    assert "approval is missing or ended" in capsys.readouterr().out


@pytest.mark.parametrize(("days", "custom"), [(3, None), (90, None), (90, 2)])
def test_visible_optional_period_and_dated_history(
    checkout: Repo,
    capsys: pytest.CaptureFixture[str],
    days: int,
    custom: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from harness_cli.project import open_project
    from harness_cli.status import recorder, when
    from harness_core import clock

    from .test_project_resolution import configure

    checkout.add(
        "test_demo.py",
        "import pytest\ndef test_alt(): pass\ndef test_skipped(): pytest.skip('reason')\n",
    )
    configure(checkout)
    args = ["check", "approve", "--days", str(days), "--optional", "2=1"]
    if custom is not None:
        args.extend(["--optional-days", str(custom)])
    assert main(args) == 0
    assert main(["check"]) == 3
    read = recorder(open_project()).latest()
    assert read is not None
    end = read.plan.exceptions[0].expires
    assert end <= read.plan.expires
    assert (clock.parse_utc_stamp(end) - time.time_ns()) // (86400 * 10**9) == min(
        days, custom or 7
    ) - 1
    original = capsys.readouterr().out
    assert "1 of 2 passed. 1 skipped." in original
    assert "1 approved skip through " + when(end) in original
    assert "Coverage incomplete" not in original

    def later(self: object) -> int:
        return time.time_ns() + 8 * 86400 * 10**9

    monkeypatch.setattr(clock.SystemClock, "now_ns", later)
    assert main(["status"]) == 0
    old = capsys.readouterr().out
    assert (
        "1 of 2 passed. 1 skipped." in old
        and "The skip exception has since ended." in old
    )
    if days == 3:
        assert "The earlier approval has ended." in old
    else:
        assert main(["check"]) == 3
        assert "Coverage incomplete" in capsys.readouterr().out


@pytest.mark.parametrize("reason", ["decision_format", "decision_sqlite_version"])
def test_store_reader_reason_reaches_both_commands(
    checkout: Repo,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3
    from contextlib import closing

    from harness_cli.project import open_project

    checkout.add("run.py", "pass\n")
    assert command(checkout, "python run.py") == 0
    assert main(["check"]) == 0
    p = open_project()
    if reason == "decision_format":
        with closing(
            sqlite3.connect(p.store.root / "history", autocommit=True)
        ) as conn:
            conn.execute("PRAGMA user_version=1")
        expected = (
            "This decision history requires format 2. Open it with its original reader."
        )
    else:
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 51, 2))
        expected = "Decisions require SQLite 3.51.3 or later."
    capsys.readouterr()
    assert main(["check"]) != 0
    assert main(["status"]) == 0
    assert capsys.readouterr().out.splitlines() == [expected, expected]


def test_finished_check_uses_start_as_marker_only(checkout: Repo) -> None:
    from harness_cli.project import open_project
    from harness_cli.status import recorder

    approval(checkout)
    assert main(["check"]) == 0
    book = recorder(open_project())
    slot = book.slot
    marker = book.store.read_family(slot.unit, slot.action, slot.kind, slot.record_id)
    assert marker.version
    fate = book.store.check_current(marker.version).fate
    assert fate and fate.interruption and fate.interruption.cause == "failed"
    assert fate.interruption.version == marker.version
    reading = book.latest()
    assert reading and reading.approved_pass


@pytest.mark.parametrize("inside", [True, False])
def test_parent_pytest_configuration_cannot_capture_the_export(
    checkout: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inside: bool,
) -> None:
    import tempfile

    top = checkout.root if inside else checkout.home
    scratch = top / "scratch"
    scratch.mkdir()
    checkout.add(".gitignore", "/pytest.ini\n/scratch/\n")
    (top / "pytest.ini").write_text("[pytest]\naddopts = -v\n")
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    approval(checkout)
    capsys.readouterr()
    assert main(["check"]) == 0
    text = capsys.readouterr().out
    assert "2 of 2 passed." in text and "missing" not in text
