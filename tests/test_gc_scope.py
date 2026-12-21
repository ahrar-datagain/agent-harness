"""Synthetic files only. No user home, installed settings or shared scratch area."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import gc, paths, radar
from harness_core.leak.repository import git

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "writer@example.org")
    git(repo, "commit", "--allow-empty", "-qm", "root")
    return repo


def test_gc_report_only(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (workspace / "AGENTS.md").write_text("one\n" * 300)
    args = ["gc", "--workspace", str(workspace), "--json"]
    assert harness_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["rule_bloat"]
    assert harness_cli.main([*args, "--check"]) == 3
    assert harness_cli.main([*args, "--fix"]) == 0
    assert harness_cli.main([*args, "--check", "--fix"]) == 3


def test_scratch_requires_explicit_scope(workspace: Path, tmp_path: Path) -> None:
    config = paths.resolve()
    shm = tmp_path / "scratch"
    owned = shm / f"harness-{radar.workspace_id(workspace)}-one"
    other = shm / "parked"
    for folder in (owned, other):
        folder.mkdir(parents=True)
        with (folder / "keep").open("xb") as f:
            f.truncate(51 * 1024 * 1024)
        os.utime(folder, (1000, 1000))
    with patch.object(gc, "_open_paths_under", return_value=set()):
        record = gc.run_gc(config, workspace, apply=True, shm_root=shm)
        assert owned.exists() and other.exists(), record
        assert not record["ok"] and not record["repair_failed"]
        record = gc.run_gc(config, workspace, apply=True, scratch=True, shm_root=shm)
    assert not owned.exists() and (other / "keep").exists(), record
    assert not record["repair_failed"]
