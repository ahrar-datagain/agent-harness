"""An isolated file pair cannot reproduce a full project analyzer's environment."""

import json
from pathlib import Path

import pytest

import harness_cli


@pytest.mark.parametrize(
    ("tool", "source"),
    [("pyright", "sample.py"), ("oxlint", "sample.js"), ("eslint", "sample.js")],
)
def test_uncompared_project_diagnostics_still_block(
    tmp_path: Path,
    tool: str,
    source: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / source).write_text("value = 1\n")
    (repo / "pyproject.toml").write_text("[tool.pyright]\n")
    bin_dir = repo / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    check = bin_dir / tool
    check.write_text("#!/bin/sh\necho 'project diagnostic'\nexit 1\n")
    check.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir))
    args = ["verify", "--workspace", str(repo), "--no-tests", source]
    assert harness_cli.main([*args, "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    step = next(s for s in report["steps"] if s["name"] == tool)
    assert not report["ok"] and step["status"] == "failed"
    assert step["comparison"] == "not compared"
    assert harness_cli.main(args) == 3
    text = capsys.readouterr().out
    assert "not compared" in text and "project diagnostic" in text
