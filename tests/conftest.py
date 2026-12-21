"""Synthetic provider catalogs for integration tests."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest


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
