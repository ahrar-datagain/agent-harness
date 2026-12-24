"""Ordinary commands through the installed dispatcher and the project opener."""

import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_cli import main

from .test_leak_cli import Repo
from .test_project_resolution import CONFIG, configure
from .test_project_resolution import checkout as checkout

TWO = "def test_one(): pass\ndef test_two(): pass\n"
COLLECT = "Collection runs project code in a clean copy. Collect now? [y/N] "
PRIVATE = CONFIG.replace('"python -m pytest -q"', "")


def approval(repo: Repo, contents: str = TWO) -> None:
    repo.add("test_demo.py", contents)
    configure(repo)
    assert main(["check", "approve"]) == 0


def command(repo: Repo, argv: str, *options: str) -> int:
    configure(repo, PRIVATE)

    def answer(question: str) -> str:
        return argv if "Private command" in question else "y"

    with patch("builtins.input", side_effect=answer):
        return main(["check", "approve", *options])


@pytest.mark.parametrize(
    ("updated", "message"),
    [
        (
            """import pytest
def test_one():pass
@pytest.mark.skip
def test_two():pass
""",
            "1 of 2 passed. 1 skipped. Exit 0.",
        ),
        (
            """import pytest
def test_one():pass
@pytest.mark.xfail(strict=False)
def test_two():pass
""",
            "1 of 2 passed as planned. 1 unexpected pass.",
        ),
        ("def test_one():pass\n", "1 of 2 passed. 1 missing."),
        ("def test_one():pass\ndef test_other():pass\n", "1 missing."),
    ],
    ids=["required-skip", "unexpected-pass", "deleted", "rename"],
)
def test_misleading_success(
    checkout: Repo, capsys: pytest.CaptureFixture[str], updated: str, message: str
) -> None:
    approval(checkout)
    checkout.add("test_demo.py", updated)
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert message in out and "2 of 2 passed" not in out
    assert main(["status"]) == 0
    dated = capsys.readouterr().out
    assert "2 of 2 passed" not in dated and "Last recorded" in dated


@pytest.mark.parametrize(
    ("extra", "words", "exitcode"),
    [
        ("def test_new(): pass", "1 new test passed", 0),
        ("@pytest.mark.skip\ndef test_new(): pass", "1 new test skipped", 3),
        (
            "@pytest.mark.xfail\ndef test_new(): assert False",
            "1 new test failed as expected",
            3,
        ),
        ("def test_new(): assert False", "1 new test failed", 1),
    ],
    ids=["pass", "skip", "xfail", "failure"],
)
def test_new_tests_never_silently_change_approval(
    checkout: Repo,
    capsys: pytest.CaptureFixture[str],
    extra: str,
    words: str,
    exitcode: int,
) -> None:
    approval(checkout)
    checkout.add("test_more.py", "import pytest\n" + extra + "\n")
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == exitcode
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.count(words) == 2 and "3 of 3" not in out
    if exitcode in (0, 3):
        assert out.count("2 of 2 approved tests passed.") == 2
        if "mark" in extra:
            assert "Whole suite not verified." in out
    else:
        assert "Exit 1." in out and "approved tests passed" not in out


def test_private_command_receives_only_named_variables(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EXAMPLE_SETTING", "local")
    monkeypatch.setenv("UNKNOWN_SETTING", "other")
    checkout.add(
        "task.py",
        "import os\nassert 'UNKNOWN_SETTING' not in os.environ\nassert os.environ['EXAMPLE_SETTING']=='changed-at-launch'\nprint(os.environ['EXAMPLE_SETTING'])\n",
    )
    assert command(checkout, "python task.py", "--env", "EXAMPLE_SETTING") == 0
    preview = capsys.readouterr().out
    assert (
        "EXAMPLE_SETTING" in preview
        and "harness project propose --suite pytest" not in preview
    )
    monkeypatch.setenv("EXAMPLE_SETTING", "changed-at-launch")
    assert main(["check"]) == 0
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Started the command in a copy of" in out
    assert (
        out.count("Exit 0. Test count unknown.") == 2 and "changed-at-launch" not in out
    )
    monkeypatch.delenv("EXAMPLE_SETTING")
    assert main(["check"]) != 0
    assert "approved environment variable is missing" in capsys.readouterr().out
    assert all(
        b"changed-at-launch" not in f.read_bytes()
        for f in checkout.home.rglob("*")
        if f.is_file()
    )


def test_unapproved_or_unsafe_recipe(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check"]) != 0
    assert "harness project propose" in capsys.readouterr().out
    configure(checkout)
    assert main(["check"]) != 0
    assert "harness check approve" in capsys.readouterr().out
    with patch("builtins.input", return_value="n"):
        assert main(["check", "approve"]) != 0
    assert "No approval saved." in capsys.readouterr().out


def test_redirection_is_not_consent(checkout: Repo) -> None:
    configure(checkout)
    result, text = checkout.call(
        [sys.executable, "-m", "harness_cli", "check", "approve"],
        ok=None,
        data=b"y\n" * 5,
    )
    assert result != 0 and "No approval saved." in text
    assert not list(checkout.home.rglob("history"))


def test_week_of_edits(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import time

    from harness_core import clock

    from .test_check_hooks import install_plugin
    from .test_check_imports import runtime

    runtime(checkout)
    install_plugin(checkout, "1.0")
    monkeypatch.setenv("PATH", checkout.env["PATH"])
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    approvals = 0

    def answer(prompt: str) -> str:
        nonlocal approvals
        if prompt.startswith("Record this suite"):
            approvals += 1
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    checkout.add("requirements.lock", "example==1.0\n")
    approval(checkout)
    capsys.readouterr()
    assert main(["check"]) == 0
    assert "2 of 2 passed" in capsys.readouterr().out
    for name, value in (
        ("app.py", "x=1"),
        ("test_more.py", "def test_three(): pass"),
        ("requirements.lock", "example==1.1"),
        ("app.py", "x=2"),
    ):
        if name == "requirements.lock":
            monkeypatch.setattr(
                "harness_evidence.receipts.judge_version", lambda: "4" * 64
            )
            assert main(["status"]) == 0
            old_summary = capsys.readouterr().out
            assert (
                "earlier version" in old_summary and "2 recorded passes" in old_summary
            )
        checkout.add(name, value + "\n")
        checkout.commit()
        assert main(["check"]) == 0
        assert "2 of 2" in capsys.readouterr().out
    # Reapply the same final change to a fresh parent in this synthetic Git history.
    old = checkout.git("rev-parse", "HEAD")
    before = checkout.git("rev-parse", "HEAD^")
    base = checkout.git(
        "commit-tree", "HEAD~1^{tree}", "-p", before, "-m", "new parent"
    )
    rebased = checkout.git("commit-tree", "HEAD^{tree}", "-p", base, "-m", "reapplied")
    checkout.git("update-ref", "HEAD", rebased, old)
    assert checkout.git("rev-parse", "HEAD^{tree}") == checkout.git(
        "rev-parse", old + "^{tree}"
    )
    monkeypatch.setenv(
        "PATH",
        str(Path(checkout.git("--exec-path")).parent) + os.pathsep + "/usr/bin:/bin",
    )
    assert main(["check"]) == 0
    assert "2 of 2 approved tests passed." in capsys.readouterr().out

    def day_eight(self: object) -> int:
        return time.time_ns() + 8 * 86400 * 10**9

    monkeypatch.setattr(clock.SystemClock, "now_ns", day_eight)
    assert main(["check"]) == 0
    assert "2 of 2 approved tests passed." in capsys.readouterr().out
    assert approvals == 1
    install_plugin(checkout, "1.1")
    assert main(["check"]) == 3
    changed = capsys.readouterr().out
    assert "example-reporter" in changed and "1.0 to 1.1" in changed
    monkeypatch.setenv("PATH", checkout.env["PATH"])
    assert main(["check", "approve"]) == 0
    assert main(["check"]) == 0
    assert "3 of 3 passed." in capsys.readouterr().out
    checkout.add("pytest.ini", "[pytest]\naddopts = -k one\n")
    checkout.commit()
    assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "The suite changed." in out and "3 of 3" not in out
    assert approvals == 2


def test_output_only_options_are_observations(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    checkout.add("pytest.ini", "[pytest]\naddopts = -q -ra --color=no\n")
    checkout.commit()
    assert main(["check"]) == 0
    assert "2 of 2 passed." in capsys.readouterr().out


def test_prelaunch_recording_failure_keeps_authorized_command(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import decisions
    from harness_core.errors import HarnessError

    checkout.add("task.py", "raise SystemExit(4)\n")
    assert command(checkout, "python task.py") == 0
    with patch.object(
        decisions.DecisionStore, "append", side_effect=HarnessError("state_lock_busy")
    ):
        assert main(["check"]) == 4
    out = capsys.readouterr().out
    assert "Result not saved." in out and "Recorded " not in out


def test_changed_environment_selection_and_positive_neighbor(
    checkout: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    approval(checkout)
    capsys.readouterr()
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "The suite changed." in out and "2 of 2" not in out
    monkeypatch.delenv("PYTEST_ADDOPTS")
    assert main(["check"]) == 0
    assert "2 of 2 passed" in capsys.readouterr().out


def test_commit_stays_pinned_after_environment_switch(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    local = checkout.home / "tools"
    local.mkdir()
    program = local / "app"
    program.symlink_to(sys.executable)
    checkout.add("task.py", "pass\n")
    assert command(checkout, f"{program} task.py") == 0
    capsys.readouterr()
    program.unlink()
    assert main(["check"]) != 0
    assert "The approved executable is missing." in capsys.readouterr().out


@pytest.fixture
def no_python(checkout: Repo, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """A terminal as many machines have it: Git is on its path, and no program called `python`."""
    tools = checkout.home / "tools"
    tools.mkdir()
    git = shutil.which("git")
    assert git
    (tools / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(tools))
    checkout.add("test_demo.py", TWO)
    configure(checkout)
    # As the tools that make such an environment do it.
    (checkout.root / ".git/info").mkdir(exist_ok=True)
    (checkout.root / ".git/info/exclude").write_text(".venv\n")
    return checkout


def test_without_python_on_the_path_the_environment_of_the_project_is_proposed(
    no_python: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (no_python.root / ".venv").symlink_to(sys.prefix)
    own = no_python.root / ".venv/bin/python"
    seen: list[tuple[str, str]] = []

    def answer(question: str) -> str:
        seen.append((question, capsys.readouterr().out))
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert main(["check", "approve"]) == 0
    # Its whole place stands there before anything of the project runs, and before anything is recorded.
    before = "".join(out for _, out in seen[: [q for q, _ in seen].index(COLLECT) + 1])
    assert f"This terminal has no python on its path.\nExecutable: {own} " in before
    capsys.readouterr()
    assert main(["check"]) == 0
    assert "2 of 2 passed" in capsys.readouterr().out


def test_nothing_of_the_environment_runs_without_a_yes(
    no_python: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = no_python.home / "ran"
    own = no_python.root / ".venv/bin/python"
    own.parent.mkdir(parents=True)
    own.write_text(f"#!/bin/sh\necho x > '{ran}'\n")
    own.chmod(0o755)

    def answer(question: str) -> str:
        return "n" if question == COLLECT else "y"

    monkeypatch.setattr("builtins.input", answer)
    assert main(["check", "approve"]) == 2
    assert not ran.exists()
    assert main(["check"]) == 2


def test_python_on_the_path_comes_before_the_environment_of_the_project(
    no_python: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    (no_python.root / ".venv").symlink_to(sys.prefix)
    on_path = no_python.home / "tools/python"
    on_path.write_text(f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n")
    on_path.chmod(0o755)
    assert main(["check", "approve"]) == 0
    out = capsys.readouterr().out
    assert f"Executable: {on_path} " in out and "no python on its path" not in out


def nowhere(own: Path) -> None:
    own.symlink_to(own.with_name("gone"))


def not_a_program(own: Path) -> None:
    own.write_text("text")


@pytest.mark.parametrize("made", [None, nowhere, not_a_program, Path.mkdir])
def test_without_any_python_the_way_on_is_named(
    no_python: Repo,
    capsys: pytest.CaptureFixture[str],
    made: Callable[[Path], None] | None,
) -> None:
    # The one of a folder above is not this project's.
    above = no_python.root.parent / ".venv"
    above.symlink_to(sys.prefix)
    if made:
        own = no_python.root / ".venv/bin/python"
        own.parent.mkdir(parents=True)
        made(own)
    assert main(["check", "approve"]) == 2
    out = capsys.readouterr().out
    assert "This terminal has no python on its path" in out
    assert "activate the project's environment" in out and "Executable" not in out


def test_a_place_that_may_not_be_shown_is_named_inside_the_project(
    no_python: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    (no_python.root / ".venv").symlink_to(sys.prefix)
    no_python.names("an example")
    assert main(["check", "approve"]) == 0
    out = capsys.readouterr().out
    assert "Executable: .venv/bin/python in this project " in out
    assert str(no_python.root) not in out


def test_discovery_cannot_hide_a_required_case(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    checkout.add(
        "conftest.py", "def pytest_collection_modifyitems(items):\n    items.pop()\n"
    )
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 3
    out = capsys.readouterr().out
    assert "2 of 2 passed" not in out
    assert "Coverage unknown." in out or "The suite changed." in out


def test_same_settings_repeated_then_person_adds_cases(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    checkout.add("additions.py", "def extra(): pass\n")
    checkout.add("test_extra.py", "def test_more(): pass\n")
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 0
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert out.count("2 of 2 approved tests passed.") == 2
    assert main(["check", "approve"]) == 0
    assert "1 added and 0 missing." in capsys.readouterr().out
    assert main(["check"]) == 0
    assert "3 of 3 passed." in capsys.readouterr().out


def test_before_discovery_can_hide_only_unapproved_cases(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        "import os\ndef pytest_ignore_collect(collection_path, config):\n    if collection_path.name == os.getenv('EXAMPLE_OMIT'):\n        return True\n    return None\n",
    )
    checkout.add("test_left.py", "def test_left(): pass\n")
    checkout.add("test_right.py", "def test_right(): pass\n")
    configure(checkout)
    monkeypatch.setenv("EXAMPLE_OMIT", "unused")
    assert main(["check", "approve", "--env", "EXAMPLE_OMIT"]) == 0
    checkout.add("test_extra.py", "def test_hidden(): assert False\n")
    checkout.commit()
    capsys.readouterr()
    monkeypatch.setenv("EXAMPLE_OMIT", "test_extra.py")
    assert main(["check"]) == 0
    assert "2 of 2 passed." in capsys.readouterr().out
    monkeypatch.setenv("EXAMPLE_OMIT", "test_right.py")
    assert main(["check"]) == 1
    out = capsys.readouterr().out
    assert "1 missing." in out and "1 new test failed" in out and "2 of 2" not in out


def test_private_selection_stays_exit_only_even_for_pytest(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("test_demo.py", TWO)
    assert command(checkout, "python -m pytest -q") == 0
    out = capsys.readouterr().out
    assert (
        "For test counts, set the project's suite to pytest with harness project propose --suite pytest."
        in out
    )
    assert "tests found" not in out
    assert main(["check"]) == 0
    assert "Exit 0. Test count unknown." in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--days", "--timeout"])
def test_periods_beyond_calendar_are_usage_errors(
    checkout: Repo, option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import clock

    configure(checkout, PRIVATE)
    last = clock.parse_utc_stamp("9999-12-31T23:59:59.999Z")
    before = clock.read_ns()
    divisor = (86400 if option == "--days" else 1) * 10**9
    with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
        assert main(["check", "approve", option, "9" * 40]) == 2
    after = clock.read_ns()
    text = capsys.readouterr().err
    assert option in text and "maximum" in text
    assert any(str((last - now) // divisor) in text for now in (before, after))


def test_calendar_and_exception_boundaries(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import clock

    last = clock.parse_utc_stamp("9999-12-31T23:59:59.999Z")
    moment = clock.read_ns()
    seconds = (last - moment) // 10**9
    days = seconds // 86400
    with patch.object(clock.SystemClock, "now_ns", return_value=moment):
        assert (
            command(
                checkout,
                "python run.py",
                "--timeout",
                str(seconds),
                "--days",
                str(days),
            )
            == 0
        )
        for option, end in (("--days", days), ("--timeout", seconds)):
            assert main(["check", "approve", option, str(end + 1)]) == 2
            assert f"The maximum is {end}." in capsys.readouterr().err
        assert (
            main(
                [
                    "check",
                    "approve",
                    "--days",
                    "2",
                    "--optional",
                    "2=1",
                    "--optional-days",
                    "3",
                ]
            )
            == 2
        )
        assert "The maximum is 2." in capsys.readouterr().err
        assert main(["check", "approve", "--optional-days", "1"]) == 2


def test_observer_settings_only_show_explicit_choices(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("pytest.ini", "[pytest]\ntestpaths = tests\n")
    (checkout.root / "tests").mkdir()
    checkout.add("tests/test_demo.py", TWO)
    configure(checkout)
    assert main(["check", "approve"]) == 0
    shown = capsys.readouterr().out
    assert "testpaths=" in shown
    assert (
        "Pytest starts at the copied project root. Settings in parent folders are excluded."
        in shown
    )
    for default in (
        "python_files=",
        "python_classes=",
        "python_functions=",
        "norecursedirs=",
        "importmode=prepend",
    ):
        assert default not in shown


def test_approval_names_untested_pytest(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace
    from typing import Any

    from harness_evidence import run

    actual = run.run_suite

    def newer(*args: Any, **kwargs: Any) -> run.Execution:
        response = actual(*args, **kwargs)
        assert response.report is not None
        return replace(response, report=replace(response.report, version="99.0.0"))

    with patch.object(run, "run_suite", side_effect=newer):
        approval(checkout)
        assert "outside the tested pytest versions" in capsys.readouterr().out
        assert main(["check"]) == 3
        assert "2 of 2 passed" not in capsys.readouterr().out
