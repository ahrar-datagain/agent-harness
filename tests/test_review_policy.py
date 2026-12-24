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


def test_doctor_roster_source_and_option_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from unittest.mock import patch

    import harness_cli
    from harness_cli import onboarding
    from harness_cli.probes import Check

    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))

    def doctor() -> str:
        with (
            patch.object(onboarding, "inspect", return_value=onboarding.Inspection()),
            patch.object(
                onboarding.guard,
                "note",
                return_value=Check("agents", "guard", "ok", "guard"),
            ),
            patch.object(onboarding.hooks, "inspect", return_value=([], [])),
            patch.object(onboarding.ticket_hooks, "inspect_all", return_value=([], [])),
            patch.object(
                onboarding.review_hooks, "inspect_runtime_hooks", return_value=([], [])
            ),
        ):
            assert harness_cli.main(["doctor", "--json"]) == 0
        checks = json.loads(capsys.readouterr().out)["checks"]
        found = [
            row["message"] for row in checks if row["code"] == "workspace.review_policy"
        ]
        assert len(found) == 1
        return str(found[0])

    default = doctor()
    assert "source=default" in default
    for model in consult.DEFAULT_ALLOWED_MODELS:
        assert model.line == "default" and not model.model
        assert f"{model.providerInstanceId}/default effort=high" in default
    config = tmp_path / ".harness.toml"
    config.write_text('[review]\nhigh_risk_paths=["special"]\n')
    assert doctor() == default
    config.write_text("""
[[review.allowed_models]]
provider="codex"
providerInstanceId="custom"
model="custom-reviewer"
options={reasoningEffort="high", other="private value"}
""")
    assert (
        doctor()
        == "Reviewers source=.harness.toml custom/custom-reviewer reasoningEffort=high"
    )
    config.write_text("""
[[review.allowed_models]]
provider="codex"
line="default"
effort="unrecognized-private-value"
""")
    assert doctor() == "Reviewers source=.harness.toml codex/default effort=configured"


@pytest.mark.parametrize("provider", ["", "unknown", "unlisted-host"])
def test_unknown_author_blocks_consult_not_land_check(
    roster: Path,
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    from unittest.mock import patch

    import harness_cli
    from harness_core import receipts

    monkeypatch.setenv("HOME", str(roster / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(roster / "state"))
    for var in (
        "T3CODE_THREAD_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDECODE",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    args = ["--workspace", str(roster), "--json", "auth/change.txt"]
    explicit = ["--author-provider", provider] if provider else []
    with patch.object(receipts, "create_review_dispatch") as dispatch:
        assert harness_cli.main(["consult", *explicit, *args]) == 1
        out = capsys.readouterr()
        assert "consult_unknown_author" in out.err and "delegate_task" not in out.out
        dispatch.assert_not_called()
    assert harness_cli.main(["land-check", *args]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["consult_target"] is None
    assert "--author-provider" in report["consult_suggestion"]


def test_directory_and_member_relative_exclusions(roster: Path) -> None:
    for root in ("api", "web"):
        (roster / root / ".git").mkdir(parents=True)
    policy = roster / ".harness.toml"
    policy.write_text(policy.read_text().replace("restricted/", "api/restricted/"))
    for start, path in (
        (roster / "api", "restricted/index.py"),
        (roster, "api/restricted"),
        (roster, "src"),
    ):
        picked = consult.pick_reviewer_target(
            start, author_provider="codex", target_paths=[path]
        )
        assert picked["reviewer_provider"] == "antigravity"
        assert not picked["alternates"]


def test_work_scope_cannot_be_narrowed_by_cli_paths(roster: Path) -> None:
    from harness_core import paths, radar, work

    actor = radar.Actor("writer", "codex", True)
    cfg = paths.resolve(
        {"HOME": str(roster / "home"), "XDG_STATE_HOME": str(roster / "state")}
    )
    item = work.start_work(
        cfg,
        roster,
        actor,
        title="scope",
        raw_files=["restricted/item.txt"],
        offline=True,
    )["item"]
    packet = consult.build_consult_packet(
        cfg,
        roster,
        actor,
        author_provider="codex",
        raw_paths=["public.txt"],
        work_id=item["id"],
        mode="second-opinion",
    )
    assert packet["selection"]["reviewer_provider"] == "antigravity"
    assert packet["targets"] == ["public.txt"]
    assert "claude-fixture" not in packet["brief"]


def test_disallowed_paths_leave_no_advisory_fallback(roster: Path) -> None:
    from harness_core import paths, radar

    config = roster / ".harness.toml"
    config.write_text(
        '[[review.allowed_models]]\nprovider="claude"\nmodel="claude-fixture"\nexclude_paths=["restricted/"]'
    )
    cfg = paths.resolve(
        {"HOME": str(roster / "home"), "XDG_STATE_HOME": str(roster / "state")}
    )
    actor = radar.Actor("writer", "codex", True)
    with pytest.raises(HarnessError, match="consult_no_eligible_target"):
        consult.build_consult_packet(
            cfg,
            roster,
            actor,
            author_provider="codex",
            raw_paths=["restricted/item.py"],
        )
    result = radar.land_check(cfg, roster, actor, ["restricted/item.py"])
    assert result["ok"] and result["consult_target"] is None
    assert "review.allowed_models" in result["consult_suggestion"]
