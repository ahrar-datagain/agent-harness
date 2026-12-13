"""Explicit selection, supported plugins, and the final local consent boundary."""

from unittest.mock import patch

import pytest

from harness_cli import main, status
from harness_cli.project import OpenProject, open_project

from .test_check import TWO, approval
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


def test_instance_reporter_can_be_used(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        """class Reporter:
    def pytest_runtest_logreport(self, report): pass

def pytest_configure(config):
    config.pluginmanager.register(Reporter(), 'example-reporter')
""",
    )
    approval(checkout)
    assert main(["check"]) == 0
    assert "2 of 2 passed." in capsys.readouterr().out


def test_worker_split_is_declined_before_launch(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("pytest.ini", "[pytest]\naddopts = -n 2\n")
    checkout.add("test_demo.py", TWO)
    configure(checkout)
    assert main(["check", "approve"]) == 2
    text = capsys.readouterr().out
    assert (
        "multiple workers" in text
        and "result-only" in text
        and "ended early" not in text
    )


@pytest.mark.parametrize(
    "selection",
    [
        "-m 'not slow'",
        "-k one",
        "--deselect=test_other.py::test_two",
        "--ignore=test_other.py",
    ],
)
def test_explicit_filters_leave_an_approved_selection(
    checkout: Repo, capsys: pytest.CaptureFixture[str], selection: str
) -> None:
    settings = "[pytest]\nmarkers = slow\naddopts = "
    checkout.add("test_demo.py", "def test_one(): pass\n")
    checkout.add(
        "test_other.py",
        """import pytest
@pytest.mark.slow
def test_two(): pass
""",
    )
    checkout.add("pytest.ini", settings + selection + "\n")
    configure(checkout)
    assert main(["check", "approve"]) == 0
    shown = capsys.readouterr().out
    assert "1 test left out" in shown and selection.split()[0] in shown
    book = status.recorder(open_project())
    plan = book.previous()
    assert plan and len(plan.cases) == 1
    assert main(["check"]) == 0
    assert "1 of 1 passed." in capsys.readouterr().out
    checkout.add("pytest.ini", settings + "-k two\n")
    checkout.commit()
    assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "The suite changed." in out and "1 deselected." in out


def test_two_token_presentation_changes_do_not_change_permissions(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "pytest.ini",
        "[pytest]\naddopts=--tb short --color no --durations 2 --verbosity 1\n",
    )
    approval(checkout)
    checkout.add(
        "pytest.ini",
        "[pytest]\naddopts=--tb long --color auto --durations 1 --verbosity 0\n",
    )
    checkout.commit()
    assert main(["check"]) == 0
    assert "2 of 2 passed." in capsys.readouterr().out


def test_minor_series_accepts_patch_but_not_untested_series(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace
    from typing import Any

    from harness_evidence import run

    actual = run.run_suite
    version = "8.3.5"

    def other(*args: Any, **kwargs: Any) -> run.Execution:
        response = actual(*args, **kwargs)
        assert response.report is not None
        return replace(response, report=replace(response.report, version=version))

    with patch.object(run, "run_suite", side_effect=other):
        approval(checkout)
        assert "outside the tested" not in capsys.readouterr().out
        for version in ("8.3.5", "9.0.4", "9.1.2", "9.2.1"):
            assert main(["check"]) == 0
            assert "2 of 2 passed." in capsys.readouterr().out
        for version in ("8.4.0", "9.3.0", "9.2.0rc1"):
            assert main(["check"]) == 3
            assert "outside the tested" in capsys.readouterr().out


def test_consent_ends_between_read_and_display(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    assert main(["check"]) == 0
    capsys.readouterr()
    read = status.read_latest

    def revoked(p: OpenProject, *, files: bool) -> list[str]:
        lines = read(p, files=files)
        assert "2 of 2 passed" in " ".join(lines)
        assert main(["project", "off"]) == 0
        return lines

    with patch.object(status, "read_latest", side_effect=revoked):
        assert main(["status", "--files"]) == 0
    text = capsys.readouterr().out
    assert "Local checks off" in text
    assert "2 of 2 passed" not in text and "test_demo.py" not in text


def test_empty_approval_at_day_91_points_to_renewal(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import clock

    approval(checkout)
    start = clock.read_ns()
    capsys.readouterr()
    with patch.object(
        clock.SystemClock, "now_ns", return_value=start + 91 * 86400 * 10**9
    ):
        assert main(["status"]) == 0
        shown = capsys.readouterr().out
        assert main(["check"]) == 2
    assert "approval has ended" in shown and "harness check approve" in shown
    assert "Run harness check to record one." not in shown


def test_clock_back_sixty_seconds_keeps_recorded_counts(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import clock

    approval(checkout)
    assert main(["check"]) == 0
    record = status.recorder(open_project()).latest()
    assert record and record.result
    moment = clock.parse_utc_stamp(record.result.finished)
    capsys.readouterr()
    with patch.object(clock.SystemClock, "now_ns", return_value=moment - 60 * 10**9):
        assert main(["status"]) == 0
    text = capsys.readouterr().out
    assert "Last recorded on" in text and "clock" in text
    assert "2 recorded passes" in text and "2 of 2 passed" not in text
    assert (
        status.when(clock.utc_stamp(moment)) in text
        and status.when(clock.utc_stamp(moment - 60 * 10**9)) in text
    )


def test_unknown_plugin_has_its_own_message(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        """class Generated:
    __module__='absent'
    def pytest_runtest_setup(self,item):pass
def pytest_configure(config):
    config.pluginmanager.register(Generated(),'generated')
""",
    )
    checkout.add("test_demo.py", TWO)
    configure(checkout)
    assert main(["check", "approve"]) == 2
    text = capsys.readouterr().out
    assert "cannot identify a test plugin" in text
    assert "ended early" not in text


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_project_off_still_wins_with_an_uncommitted_marker(
    checkout: Repo, change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_project_resolution import MARKER

    approval(checkout)
    assert main(["project", "off"]) == 0
    marker = checkout.root / MARKER
    if change == "edited":
        marker.write_text("invalid\n")
    else:
        marker.unlink()
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "Local checks are off here." in capsys.readouterr().out


def test_inactive_project_setting_is_visible_until_registered(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("pyproject.toml", "[tool.pytest.ini_options]\nreruns=2\n")
    approval(checkout)
    assert "reruns (declared but not in effect)" in capsys.readouterr().out
    assert main(["check"]) == 0
    checkout.add(
        "conftest.py",
        "def pytest_addoption(parser):parser.addini('reruns','retry setting')\n",
    )
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 3
    assert "The suite changed." in capsys.readouterr().out


def test_expiry_between_admission_and_finish_preserves_the_earlier_date(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import Any

    from harness_core import clock
    from harness_evidence import run

    day = 86400 * 10**9
    import time

    approval(checkout)
    plan = status.recorder(open_project()).previous()
    assert plan
    then = clock.parse_utc_stamp(plan.expires) - 90 * day

    def early(self: object) -> int:
        return time.time_ns() + 84 * day

    with patch.object(clock.SystemClock, "now_ns", early):
        assert main(["check"]) == 0
    prior = status.recorder(open_project()).latest()
    assert prior and prior.result
    stamp = status.when(prior.result.finished)
    capsys.readouterr()
    # Keep launch comfortably inside the grant. Move past expiry only once
    # the real child has run, independently of how long admission took.
    expires = clock.parse_utc_stamp(plan.expires)
    moment = expires - day

    def fixed(self: object) -> int:
        return moment

    monkeypatch.setattr(clock.SystemClock, "now_ns", fixed)
    actual = run.run_suite

    def crosses(*args: Any, **kwargs: Any) -> run.Execution:
        nonlocal moment
        begin = time.monotonic_ns()

        def elapsed(self: object) -> int:
            return moment + time.monotonic_ns() - begin

        with patch.object(clock.SystemClock, "now_ns", elapsed):
            measured = actual(*args, **kwargs)
        assert measured.code == 0 and not measured.gap
        moment = expires + 1_000_000
        from dataclasses import replace

        return replace(measured, finished=clock.utc_stamp(moment))

    with patch.object(run, "run_suite", side_effect=crosses):
        code = main(["check"])
    text = capsys.readouterr().out
    assert (
        code == 3
        and "approval ended during" in text
        and "Records unavailable." not in text
    )
    for moment in (then + 90 * day + 10**9, then + 91 * day):
        assert main(["status"]) == 0
        text = capsys.readouterr().out
        assert stamp in text and "The earlier approval has ended." in text
        assert "No finish recorded" in text and "2 recorded passes." in text
        assert "2 of 2 passed." not in text
    assert main(["check"]) == 2
