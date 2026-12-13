"""Independent checks for input identity, result wording and command outcome."""

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from harness_cli import main, status
from harness_core.errors import HarnessError
from harness_evidence import run

from .test_check import TWO, approval
from .test_check_hooks import approve_hook_project, check_and_read
from .test_check_platform import terminal_command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


@pytest.mark.parametrize(
    ("filename", "registered"),
    [("sub.py", True), ("alternate.py", True), ("alternate.py", False)],
)
def test_removed_submodule_from_another_directory_is_still_seen(
    checkout: Repo, filename: str, registered: bool
) -> None:
    (checkout.root / "src/mypkg").mkdir(parents=True)
    checkout.add("src/mypkg/__init__.py", "")
    checkout.add("src/mypkg/sub.py", "answer=42\n")
    checkout.add(
        "test_demo.py",
        "from mypkg.sub import answer\ndef test_original():assert answer==42\n",
    )
    configure(checkout)
    assert terminal_command(checkout, "check", "approve", "--source", "src")[0] == 0
    assert "1 of 1 passed." in check_and_read(checkout, 0)
    other = checkout.home / filename
    other.write_text("answer=42\n")
    checkout.add("src/mypkg/sub.py", "answer=0\n")
    checkout.add(
        "test_demo.py",
        f"""import importlib.util,sys
def test_original():
    name='mypkg.sub'
    spec=importlib.util.spec_from_file_location(name,{str(other)!r})
    module=importlib.util.module_from_spec(spec)
    if {registered}: sys.modules[name]=module
    spec.loader.exec_module(module)
    if {registered}: del sys.modules[name]
    assert module.answer==42
""",
    )
    checkout.commit()
    assert "outside the checked copy" in check_and_read(checkout, 3)


def test_one_source_used_under_two_names(checkout: Repo) -> None:
    (checkout.root / "src").mkdir()
    checkout.add("src/unique_field.py", "class Item: pass\n")
    checkout.add(
        "test_demo.py",
        """import sys
from src import unique_field
def test_single_identity():
    assert 'unique_field' not in sys.modules
    import importlib.util
    assert importlib.util.find_spec('unique_field') is None
""",
    )
    approve_hook_project(checkout)
    assert "1 of 1 passed." in check_and_read(checkout, 0)


def test_uninstalled_module_is_not_added_silently(checkout: Repo) -> None:
    (checkout.root / "src").mkdir()
    checkout.add("src/local_value.py", "answer=42\n")
    checkout.add(
        "test_demo.py",
        "from local_value import answer\ndef test_one(): assert answer==42\n",
    )
    configure(checkout)
    checkout.env["PYTHONDONTWRITEBYTECODE"] = "1"
    assert (
        checkout.call(
            ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"], ok=None
        )[0]
        == 2
    )
    assert terminal_command(checkout, "check", "approve")[0] == 2


@pytest.mark.parametrize("directory", [False, True])
def test_invalid_ignored_file_requires_confirmation_but_not_its_execution(
    checkout: Repo,
    directory: bool,
) -> None:
    (checkout.root / "tests").mkdir()
    checkout.add("tests/test_one.py", "def test_ok(): pass\n")
    target = "tests/legacy" if directory else "tests/test_broken_legacy.py"
    if directory:
        (checkout.root / target).mkdir()
        checkout.add(target + "/test_old.py", "def test_legacy(): assert False\n")
    checkout.add(target + "/conftest.py" if directory else target, "def invalid(\n")
    checkout.add("pytest.ini", f"[pytest]\naddopts=--ignore={target}\n")
    output = approve_hook_project(checkout)
    assert (
        "1 folder" if directory else "1 file"
    ) + " could not be read as tests" in output
    assert target in output and "Approve only the selected tests?" in output
    assert "1 of 1 passed." in check_and_read(checkout, 0)


@pytest.mark.parametrize("mixed", [False, True])
def test_optional_skip_preserves_the_observation_boundary(
    checkout: Repo, mixed: bool
) -> None:
    checkout.add(
        "helper.py",
        "def test_alt(): pass\ndef test_two(): pass\n"
        "def test_skipped():\n    import pytest\n    pytest.skip('offline')\n",
    )
    checkout.add(
        "test_demo.py",
        "from helper import test_alt\n"
        + (
            "def test_two(): pass\ndef test_skipped():\n    import pytest\n    pytest.skip('offline')\n"
            if mixed
            else "from helper import test_two, test_skipped\n"
        ),
    )
    configure(checkout)
    rc, screen = terminal_command(checkout, "check", "approve", "--optional", "3=1")
    assert rc == 0, screen
    text = check_and_read(checkout, 0)
    assert text.count("1 skipped.") == 2 and text.count("1 approved skip") == 2
    if mixed:
        assert text.count("1 of 2 observed tests passed.") == 2
        assert text.count("1 reported passed without observation.") == 2
    else:
        assert text.count("2 of 3 reported passed without observation.") == 2


@pytest.mark.parametrize("added", [1, 2])
def test_additional_filtered_cases_explain_the_hold(checkout: Repo, added: int) -> None:
    checkout.add("pytest.ini", "[pytest]\nmarkers=slow\naddopts=-m 'not slow'\n")
    checkout.add(
        "test_one.py",
        """import pytest
def test_fast():pass
@pytest.mark.slow
def test_slow():pass
""",
    )
    approve_hook_project(checkout)
    for n in range(added):
        checkout.add(
            f"test_other_{n}.py",
            """import pytest
@pytest.mark.slow
def test_extra():pass
""",
        )
    checkout.commit()
    text = check_and_read(checkout, 3)
    assert (
        f"{added} more test{'s' if added != 1 else ''} left out than at approval."
        in text
    )
    assert "1 approved test recorded as passing." in text


@pytest.mark.parametrize(
    "source",
    [
        """def test_recursive(n=0):
    if n<2:test_recursive(n+1)
""",
        """def wrap(fn):
    def inner():return fn()
    return inner
@wrap
def test_a():pass
@wrap
def test_b():test_a()
""",
        """def build(fn):
    def case():return fn()
    return case
test_left=build(lambda:None)
test_right=build(test_left)
""",
    ],
    ids=["recursive", "shared-decorator", "shared-closure"],
)
def test_nested_calls_are_not_sequential_retries(checkout: Repo, source: str) -> None:
    checkout.add("test_demo.py", source)
    approve_hook_project(checkout)
    assert "passed." in check_and_read(checkout, 0)


def test_mixed_and_new_still_names_the_approved_count(checkout: Repo) -> None:
    checkout.add("test_extra.txt", ">>> 2+2\n4\n")
    checkout.add("test_demo.py", TWO)
    approve_hook_project(checkout)
    checkout.add("test_after.py", "def test_later(): pass\n")
    checkout.commit()
    text = check_and_read(checkout, 0)
    assert text.count("2 of 2 approved") == 2 and text.count("without observation") == 2
    assert text.count("1 new test passed") == 2


def test_saved_result_survives_private_display_refusal(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    capsys.readouterr()
    with patch.object(status, "screened", side_effect=HarnessError("project_private")):
        assert main(["check"]) == 3
    text = capsys.readouterr().out
    assert "Result saved." in text and "Nothing published" not in text
    assert main(["status"]) == 0 and "2 of 2 passed" in capsys.readouterr().out


def test_versions_and_short_env_help(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    actual = run.run_suite

    def changed(*args: Any, **kwargs: Any) -> run.Execution:
        measured = actual(*args, **kwargs)
        assert measured.report
        return replace(measured, report=replace(measured.report, version="99.0.0"))

    with patch.object(run, "run_suite", side_effect=changed):
        approval(checkout)
    text = capsys.readouterr().out
    assert "8.3, 9.0, 9.1, 9.2" in text
    assert main(["check", "--help"]) == 0
    assert "five characters" in capsys.readouterr().out


def test_outside_python_series_gets_a_visible_warning(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_evidence import pytest_events

    with patch.object(pytest_events, "TESTED_PYTHON", ("99.0",), create=True):
        approval(checkout)
    assert "outside the tested Python series" in capsys.readouterr().out
