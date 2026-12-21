"""Opt-in isolation for tests that exercise the user's Git and agent environment."""

import os
from pathlib import Path

import pytest


@pytest.fixture
def isolated_agent_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith(
            ("XDG_", "T3CODE_", "CODEX_", "CLAUDE_", "ANTIGRAVITY_", "HARNESS_", "GIT_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
