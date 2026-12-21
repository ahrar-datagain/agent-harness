"""Reviewer candidates must satisfy every path and provenance constraint."""

from pathlib import Path

import pytest

from harness_core import consult
from harness_core.errors import HarnessError


@pytest.fixture
def roster(tmp_path: Path) -> Path:
    (tmp_path / ".harness.toml").write_text(
        """
[[review.allowed_models]]
provider = "codex"
model = "gpt-fixture"

[[review.allowed_models]]
provider = "claude"
model = "claude-fixture"
exclude_paths = ["restricted/", "src/private.py"]

[[review.allowed_models]]
provider = "antigravity"
model = "gemini-fixture"

[[review.allowed_models]]
provider = "unverified-router"
model = "default"
"""
    )
    return tmp_path


def test_family_filter_applies_before_preference_and_alternates(roster: Path) -> None:
    result = consult.pick_reviewer_target(
        roster,
        author_provider="codex",
        prefer_provider="claude",
        excluded_families=frozenset({"anthropic"}),
    )
    assert result["reviewer_provider"] == "antigravity"
    assert result["alternates"] == []
    with pytest.raises(HarnessError) as error:
        consult.pick_reviewer_target(
            roster,
            author_provider="codex",
            excluded_families=frozenset({"google", "anthropic"}),
        )
    assert error.value.code == "consult_no_eligible_target"


@pytest.mark.parametrize("size", [1, 1000])
def test_path_and_family_constraints_compose(roster: Path, size: int) -> None:
    paths = [f"public/{i}.py" for i in range(size - 1)] + ["restricted/a.py"]
    result = consult.pick_reviewer_target(
        roster,
        author_provider="codex",
        prefer_provider="claude",
        target_paths=paths,
    )
    assert result["reviewer_provider"] == "antigravity"
    assert not result["alternates"]
    with pytest.raises(HarnessError) as error:
        consult.pick_reviewer_target(
            roster,
            author_provider="codex",
            target_paths=paths,
            excluded_families=frozenset({"google"}),
        )
    assert error.value.code == "consult_no_eligible_target"
    control = consult.pick_reviewer_target(
        roster,
        author_provider="codex",
        target_paths=["restricted-copy/a.py"],
    )
    assert control["reviewer_provider"] == "claudeAgent"
    assert "exclude_paths" not in control["target"]


@pytest.mark.parametrize(
    "value", ['"src/"', '["../outside"]', '["/root"]', "[false]", '[""]']
)
def test_bad_path_policy_is_rejected(roster: Path, value: str) -> None:
    config = roster / ".harness.toml"
    config.write_text(
        config.read_text().replace('["restricted/", "src/private.py"]', value)
    )
    with pytest.raises(HarnessError) as error:
        consult.pick_reviewer_target(roster, author_provider="codex")
    assert error.value.code == "workspace_policy_invalid"
    assert error.value.detail["key"] == "review.allowed_models.exclude_paths"


def test_packet_selection_uses_normalized_targets(roster: Path, tmp_path: Path) -> None:
    from harness_core import paths, radar

    config = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )
    (roster / "src").mkdir()
    (roster / "src" / "private.py").write_text("value = 1\n")
    packet = consult.build_consult_packet(
        config,
        roster,
        radar.Actor("writer", "codex", True),
        mode="second-opinion",
        raw_paths=["./src/private.py"],
        author_provider="codex",
        prefer_provider="claude",
        include_visual=False,
    )
    assert packet["ok"]
    assert packet["delegate_task"]["target"]["providerInstanceId"] == "antigravity"
    assert packet["selection"]["alternates"] == []
