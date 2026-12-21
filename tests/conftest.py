"""Opt-in isolation for tests that exercise the user's Git and agent environment."""

import json
import os
from datetime import UTC, datetime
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


@pytest.fixture
def review_catalog(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Keep default-reviewer tests independent of the developer's installed providers."""
    root = tmp_path_factory.mktemp("review-catalog")
    (root / "userdata").mkdir()
    (root / "caches").mkdir()
    providers = {
        "codex": ("gpt-test-1", "reasoningEffort"),
        "claudeAgent": ("claude-test-1", "effort"),
        "antigravity": ("gemini-test-1", "thought_level"),
    }
    (root / "userdata/settings.json").write_text(
        json.dumps(
            {
                "providerInstances": {
                    key: {"enabled": True, "driver": key} for key in providers
                }
            }
        )
    )
    for instance, (slug, key) in providers.items():
        descriptor = {"id": key, "type": "select", "options": [{"id": "high"}]}
        model = {
            "slug": slug,
            "isDefault": True,
            "capabilities": {"optionDescriptors": [descriptor]},
        }
        (root / "caches" / f"{instance}.json").write_text(
            json.dumps(
                {
                    "instanceId": instance,
                    "driver": instance,
                    "enabled": True,
                    "installed": True,
                    "checkedAt": datetime.now(UTC).isoformat(),
                    "status": "ready",
                    "models": [model],
                }
            )
        )
    monkeypatch.setenv("T3CODE_HOME", str(root))
    return root
