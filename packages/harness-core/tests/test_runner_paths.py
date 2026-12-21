"""The runner must not lose a test when a fixture changes the process directory."""

import sys
from pathlib import Path

import pytest

from harness_core.mapped_runner import run_pytest


@pytest.mark.parametrize("restore", [True, False])
def test_mapped_file_identity_survives_chdir(tmp_path: Path, restore: bool) -> None:
    project = tmp_path / "project"
    tests = project / "tests"
    tests.mkdir(parents=True)
    (tests / "pytest.ini").touch()  # pytest root differs from the invocation directory.
    target = tests / "test_directory.py"
    change = "monkeypatch.chdir(tmp_path)" if restore else "os.chdir(tmp_path)"
    target.write_text(
        "import os\nimport pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def change_directory(tmp_path, monkeypatch):\n"
        f"    {change}\n\n"
        "def test_location(tmp_path):\n"
        "    assert os.path.samefile(os.getcwd(), tmp_path)\n"
    )
    result = run_pytest(
        project,
        "project",
        [sys.executable, "-m", "pytest"],
        ["tests/test_directory.py"],
        30,
    )
    assert result.status == "passed", result
    assert "1 passed" in result.output
