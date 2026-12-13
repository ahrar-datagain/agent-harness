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
    approval(
        checkout,
        "def test_main():\n    import example_source\n    assert example_source.answer in (41,42)\n",
    )
    assert main(["check"]) == 0
    assert "1 of 1 passed." in capsys.readouterr().out
    checkout.add(
        "test_demo.py",
        f"def test_main():\n    import sys\n    sys.path.insert(0,{str(checkout.root / 'src')!r})\n    import example_source\n    assert example_source.answer==42\n",
    )
    checkout.commit()
    (checkout.root / "src" / "example_source.py").write_text("answer=42\n")
    assert main(["check"]) == 0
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
    later = clock.read_ns() + 8 * 86400 * 10**9
    with patch.object(clock.SystemClock, "now_ns", return_value=later):
        assert main(["check"]) != 0
        assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "Local approval is missing or ended." in output
    assert "The earlier approval has ended." in output
    assert "Local checks are off here." not in output
