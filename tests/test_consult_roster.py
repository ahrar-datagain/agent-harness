"""Resolve once per review and bind the chosen model through the whole packet."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    catalog,
    consult,
    files,
    paths,
    radar,
    receipts,
    version_files,
    workspace_policy,
)
from harness_core.errors import HarnessError


def policy(root: Path, *entries: str) -> None:
    (root / ".harness.toml").write_text(
        "".join(f"[[review.allowed_models]]\n{entry}\n" for entry in entries)
    )


def change(home: Path, instance: str, **changes: Any) -> None:
    path = home / "caches" / f"{instance}.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))


def test_default_tracks_upgrades_and_reports_age_and_ceiling(
    tmp_path: Path, review_catalog: Path
) -> None:
    def pick() -> dict[str, Any]:
        return consult.pick_reviewer_target(tmp_path, author_provider="codex")

    old = pick()
    assert old["target"] == {
        "providerInstanceId": "claudeAgent",
        "model": "claude-test-1",
        "options": {"effort": "high"},
    }
    assert old["resolution"]["matched_via"] == "default"
    assert old["resolution"]["age_seconds"] >= 0
    change(
        review_catalog,
        "claudeAgent",
        checkedAt=(datetime.now(UTC) - timedelta(days=2)).isoformat(),
        models=[
            {
                "slug": "claude-next-2",
                "isDefault": True,
                "capabilities": {
                    "optionDescriptors": [
                        {
                            "id": "new_key",
                            "role": "reasoning",
                            "type": "select",
                            "options": [{"id": "medium"}],
                        }
                    ]
                },
            }
        ],
    )
    new = pick()
    assert new["target"] == {
        "providerInstanceId": "claudeAgent",
        "model": "claude-next-2",
        "options": {"new_key": "medium"},
    }
    assert new["resolution"]["requested_effort"] == "high"
    assert new["resolution"]["applied_effort"] == "medium"
    assert all(
        t in new["warning"]
        for t in ("stale", "48h", "lowered", "claudeAgent", "Refresh provider status")
    )


def test_pins_are_unchanged_without_t3(tmp_path: Path) -> None:
    policy(
        tmp_path,
        'provider="claude"\nproviderInstanceId="custom"\nmodel="claude-old"\noptions={flag=true, old="high"}',
    )
    with patch.object(
        catalog, "Catalog", side_effect=AssertionError("unexpected T3 read")
    ):
        result = consult.pick_reviewer_target(tmp_path, author_provider="codex")
    assert result["target"] == {
        "providerInstanceId": "custom",
        "model": "claude-old",
        "options": {"flag": True, "old": "high"},
    }
    policy(tmp_path, 'provider="claude"\nmodel="default"')
    spec = consult.load_policy(tmp_path).allowed_models[0]
    assert spec.model == "default" and not spec.line


@pytest.mark.parametrize(
    "fields",
    [
        'model="pin"\nline="default"',
        'model="pin"\neffort="high"',
        'line="default"\noptions={}',
        'line=""',
        'line="../bad"',
        'line="sky"\neffort=1',
        'line="sky"\neffort="bad tier"',
    ],
)
def test_bad_entry_fails_preflight_before_any_catalog_read(
    tmp_path: Path, fields: str
) -> None:
    policy(tmp_path, 'provider="codex"\n' + fields)
    with patch.object(
        catalog, "Catalog", side_effect=AssertionError("unexpected T3 read")
    ):
        with pytest.raises(HarnessError, match="workspace_policy_invalid"):
            workspace_policy.validate(tmp_path)


def test_partial_resolution_and_explicit_failure(
    tmp_path: Path, review_catalog: Path
) -> None:
    policy(
        tmp_path,
        'providerInstanceId="claudeAgent"\nline="vanished"',
        'provider="antigravity"\nline="gemini-test"',
    )
    picked = consult.pick_reviewer_target(tmp_path, author_provider="codex")
    assert picked["target"] == {
        "providerInstanceId": "antigravity",
        "model": "gemini-test-1",
    }
    assert (
        "line_not_found" in picked["warning"]
        and "claudeAgent/vanished" in picked["warning"]
    )
    assert not picked["alternates"]
    with pytest.raises(HarnessError, match="consult_target_unresolved"):
        consult.pick_reviewer_target(
            tmp_path, author_provider="codex", prefer_provider="claudeAgent"
        )
    with pytest.raises(HarnessError, match="consult_no_eligible_target"):
        consult.pick_reviewer_target(
            tmp_path, author_provider="codex", excluded_families=frozenset({"google"})
        )


def test_unavailable_pool_never_dispatches_and_advice_is_nonblocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "absent"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_THREAD_ID", "writer")
    with patch.object(receipts, "create_review_dispatch") as dispatch:
        assert (
            harness_cli.main(
                [
                    "consult",
                    "--workspace",
                    str(tmp_path),
                    "--author-provider",
                    "codex",
                    "--json",
                ]
            )
            == 1
        )
        failure = json.loads(capsys.readouterr().out)
        assert (
            failure["code"] == "consult_no_eligible_target"
            and "settings_missing" in failure["hint"]
        )
        assert "delegate_task" not in failure
        dispatch.assert_not_called()
    target, hint = consult.reviewer_suggestion(
        tmp_path, radar.Actor("writer", "codex", True), ["a.py"]
    )
    assert target is None and "settings_missing" in hint


def test_one_snapshot_for_routing_and_review_packet(
    tmp_path: Path, review_catalog: Path
) -> None:
    ws = tmp_path / "work"
    ws.mkdir()
    (ws / "app.py").write_text("value=1")
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )
    with patch.object(files, "read_bytes", wraps=files.read_bytes) as read:
        packet = consult.build_consult_packet(
            cfg,
            ws,
            radar.Actor("writer", "codex", True),
            raw_paths=["app.py"],
            author_provider="codex",
            include_visual=False,
        )
    # What this machine records of model versions is switched off, and then nobody reads it.
    in_use = version_files.places()
    reads = [
        path
        for path in (Path(c.args[0]) for c in read.call_args_list)
        if path.is_relative_to(review_catalog) or path in in_use
    ]
    # T3's settings and three lists.
    assert len(set(reads)) == len(reads) == 4
    assert packet["delegate_task"]["target"] == packet["selection"]["target"]
    assert (
        packet["dispatch"]["target_model"]
        == packet["selection"]["reviewer_model"]
        == "claude-test-1"
    )
    assert packet["dispatch_id"]


@pytest.mark.parametrize("size", [1, 1000])
def test_one_read_per_instance_for_many_lines(
    tmp_path: Path, review_catalog: Path, size: int
) -> None:
    models = [{"slug": f"claude-x{i}-1"} for i in range(size)]
    change(review_catalog, "claudeAgent", models=models)
    policy(
        tmp_path,
        *(f'providerInstanceId="claudeAgent"\nline="claude-x{i}"' for i in range(size)),
    )
    with patch.object(files, "read_bytes", wraps=files.read_bytes) as read:
        result = consult.pick_reviewer_target(tmp_path, author_provider="codex")
    assert (
        result["target"]["model"] == "claude-x0-1"
        and len(result["alternates"]) == size - 1
    )
    in_use = version_files.places()
    assert [
        path.name
        for path in (Path(c.args[0]) for c in read.call_args_list)
        if path.is_relative_to(review_catalog) or path in in_use
    ] == ["settings.json", "claudeAgent.json"]


def test_converging_selectors_do_not_bypass_exclusions(
    tmp_path: Path, review_catalog: Path
) -> None:
    policy(
        tmp_path,
        'provider="claude"\nline="default"\nexclude_paths=["restricted/"]',
        'provider="claude"\nmodel="claude-test-1"',
    )
    with pytest.raises(HarnessError, match="consult_duplicate_target"):
        consult.pick_reviewer_target(
            tmp_path, author_provider="codex", target_paths=["restricted/file"]
        )
    target, hint = consult.reviewer_suggestion(
        tmp_path, radar.Actor("writer", "codex", True), ["restricted/file"]
    )
    assert target is None and "same target" in hint


def test_instance_preference_within_one_host_and_scope_exclusions(
    tmp_path: Path, review_catalog: Path
) -> None:
    settings = review_catalog / "userdata/settings.json"
    document = json.loads(settings.read_text())
    document["providerInstances"]["secondary"] = {
        "driver": "claudeAgent",
        "enabled": True,
    }
    settings.write_text(json.dumps(document))
    root = review_catalog / "caches"
    (root / "secondary.json").write_bytes((root / "claudeAgent.json").read_bytes())
    change(review_catalog, "secondary", instanceId="secondary")
    policy(
        tmp_path,
        'provider="claude"\nline="default"',
        'providerInstanceId="secondary"\nline="default"\nexclude_paths=["private/"]',
    )

    def pick(*files: str) -> dict[str, Any]:
        return consult.pick_reviewer_target(
            tmp_path,
            author_provider="codex",
            prefer_provider="secondary",
            target_paths=files,
        )

    assert pick()["target"]["providerInstanceId"] == "secondary"
    assert pick("private/file")["target"]["providerInstanceId"] == "claudeAgent"
    (root / "secondary.json").unlink()
    with pytest.raises(HarnessError, match="consult_target_unresolved"):
        pick()
    assert pick("private/file")["target"]["providerInstanceId"] == "claudeAgent"


def test_reviewer_diagnostics_for_legacy_json_and_cli(
    tmp_path: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    ws = tmp_path / "app"
    ws.mkdir()
    (ws / ".harness-review.json").write_text(
        json.dumps(
            {
                "allowed_models": [
                    {"provider": "claude", "line": "default", "effort": "max"}
                ]
            }
        )
    )
    args = [
        "consult",
        "--workspace",
        str(ws),
        "--mode",
        "second-opinion",
        "--author-provider",
        "codex",
    ]
    assert harness_cli.main(args) == 0
    message = capsys.readouterr().out
    assert (
        "claude-test-1" in message and "via default" in message and "lowered" in message
    )
    assert harness_cli.main([*args, "--json"]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["selection"]["resolution"]["matched_via"] == "default"
    assert response["selection"]["policy_source"] == ".harness-review.json"
    assert set(response["delegate_task"]["target"]) == {
        "providerInstanceId",
        "model",
        "options",
    }


def test_dynamic_entry_honors_excluded_families_and_host_identity(
    tmp_path: Path, review_catalog: Path
) -> None:
    policy(
        tmp_path,
        'provider="antigravity"\nline="default"',
        'provider="claude"\nline="default"',
    )
    first = consult.pick_reviewer_target(
        tmp_path, author_provider="codex", excluded_families=frozenset({"anthropic"})
    )
    assert first["reviewer_provider"] == "antigravity" and first["alternates"] == []
    change(
        review_catalog,
        "antigravity",
        models=[{"slug": "claude-other-2", "isDefault": True}],
    )
    with pytest.raises(HarnessError, match="consult_no_eligible_target"):
        consult.pick_reviewer_target(
            tmp_path,
            author_provider="codex",
            excluded_families=frozenset({"anthropic"}),
        )
    policy(
        tmp_path, 'provider="codex"\nproviderInstanceId="claudeAgent"\nline="default"'
    )
    with pytest.raises(consult.ReviewerUnavailable) as failure:
        consult.pick_reviewer_target(tmp_path, author_provider="antigravity")
    assert "provider_mismatch" in failure.value.hint
