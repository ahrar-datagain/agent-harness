"""Path arguments must not silently narrow the scope of a quick check."""

import json
import subprocess
from pathlib import Path

import pytest

import harness_cli


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, timeout=10, capture_output=True
    )


@pytest.mark.parametrize("command", ["verify-changed", "land-check"])
def test_directories_are_never_silent(
    tmp_path: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    git(tmp_path, "init", "-q")
    folder = tmp_path / "src"
    folder.mkdir()
    target = folder / "example.py"
    target.write_text(
        "def load(db, rows):\n    for row in rows:\n        db.execute(row)\n"
    )
    git(tmp_path, "add", "--", "src/example.py")
    opts = [command, "--workspace", str(tmp_path), "--json"]
    if command == "land-check":
        opts.append("--no-receipt")
    assert harness_cli.main([*opts, "src/example.py"]) == 3
    assert len(json.loads(capsys.readouterr().out)["sensor_findings"]) == 1
    for args in (["src"], ["src/example.py", "src"], ["."]):
        assert harness_cli.main([*opts, *args]) == 2
        report = json.loads(capsys.readouterr().out)
        assert not report["ok"] and report["status"] == "usage_error"
        assert "folder" in report["hint"] and "file" in report["hint"]
