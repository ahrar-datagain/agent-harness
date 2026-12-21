"""Mapped verification must not dirty a clean project with Python bytecode."""

import sys
from pathlib import Path

import pytest

from harness_core import paths, radar, verify
from harness_core.leak.repository import git


def test_mapped_pytest_leaves_clean_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "test@example.org")
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "pytest.ini").touch()
    (repo / "service.py").write_text("value = 1\n")
    (repo / "test_service.py").write_text(
        "import service\n\n\ndef test_contract():\n    assert service.value == 1\n"
    )
    git(repo, "add", "--", "service.py", "test_service.py", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    cfg, actor = paths.resolve(), radar.current_actor()
    assert git(repo, "status", "--porcelain") == b""
    result = verify.verify_changed(cfg, repo, actor, ["service.py"])
    assert result["ok"] and not result["cached"]
    assert result["receipt"]["run_tests"]
    assert git(repo, "status", "--porcelain") == b""
    assert verify.verify_changed(cfg, repo, actor, ["service.py"])["cached"]
