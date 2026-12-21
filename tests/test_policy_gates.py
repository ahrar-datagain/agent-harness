"""Gates validate the complete effective file before side effects. Hooks stay advisory."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import paths, radar, work


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("CODEX_THREAD_ID", "policy-writer")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.mark.parametrize(
    "command",
    [
        "work submit",
        "work done",
        "work land",
        "land unused",
        "land check",
        "land-check",
        "consult",
        "consult --record-verdict pass",
        "ui status",
        "ui routes",
    ],
)
def test_gate_rejects_bad_policy_before_action(
    workspace: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    config = workspace / ".harness.toml"
    for policy, detail in (
        ("[ui]\nrequire_walkthrough=true\n[broken", "line=3"),
        (
            '[review]\ncross_provider_review="hidden-value"',
            "key=review.cross_provider_review",
        ),
        ("[ui]\nrequire_walkthroug=true", "key=ui.require_walkthroug"),
        ("[tickets]\nproject=123", "key=tickets.project"),
        ("[handoff]\nobserved_events=0", "key=handoff.observed_events"),
        ("[parity]\nwrong=true", "key=parity.wrong"),
        ('[leak]\nprivate_names="hidden-value"', "key=leak.private_names"),
    ):
        config.write_text(policy)
        assert harness_cli.main([*command.split(), "--workspace", str(workspace)]) == 1
        output = capsys.readouterr()
        assert "file=.harness.toml" in output.err and detail in output.err
        assert "hidden-value" not in output.err and not output.out


def test_work_done_never_closes_on_damaged_policy(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve()
    actor = radar.current_actor()
    item = work.start_work(config, workspace, actor, title="review", offline=True)[
        "item"
    ]
    policy = workspace / ".harness.toml"
    policy.write_text("[ui]\nrequire_walkthrough=true\n[invalid")
    result = harness_cli.main(
        ["work", "done", item["id"], "--workspace", str(workspace)]
    )
    assert result == 1
    assert "line=3" in capsys.readouterr().err
    with work.open_db(config, workspace) as conn:
        assert conn is not None
        row = conn.execute(
            "SELECT status FROM work_items WHERE id=?", (item["id"],)
        ).fetchone()
    assert row and row[0] == item["status"]


def test_future_tables_warn_once_per_invocation(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / ".harness.toml").write_text(
        "[future]\nfield=1\n[additional]\nsetting=true"
    )
    args = ["land-check", "--workspace", str(workspace), "--json", "item.txt"]
    for _ in range(2):
        assert harness_cli.main(args) == 0
        out = capsys.readouterr()
        assert json.loads(out.out)["ok"]
        assert len(out.err.splitlines()) == 1
        assert "workspace_policy_unknown_table" in out.err and "future" in out.err


def test_radar_only_warns_at_session_start(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / ".harness.toml").write_text("[review]\nwrong=true")
    from harness_core import watchdog

    cfg = paths.resolve()
    for event in ("SessionStart", "PostToolUse"):
        with (
            patch.object(radar, "build_brief", return_value=("", {})),
            patch.object(
                watchdog, "record_observation", return_value=""
            ) as observation,
        ):
            message = radar.context(
                event,
                {
                    "hook_event_name": event,
                    "session_id": "writer",
                    "cwd": str(workspace),
                },
                cfg.state,
                config=cfg,
            )
        out = capsys.readouterr()
        if event == "SessionStart":
            assert "key=review.wrong" in message
            observation.assert_called_once()
            assert observation.call_args.kwargs["kind"] == "start"
        else:
            assert not out.err and not message


@pytest.mark.parametrize(
    ("config", "field"),
    [
        ("[review]\nallowed_models=[]", "review.allowed_models"),
        ("[review]\nallowed_models=[1]", "review.allowed_models.0"),
        (
            '[[review.allowed_models]]\nmodel="gpt-fixture"',
            "review.allowed_models.0.provider",
        ),
        (
            '[[review.allowed_models]]\nprovider="codex"',
            "review.allowed_models.0.model",
        ),
        (
            '[[review.allowed_models]]\nprovider="codex"\nmodel="gpt-fixture"\noptions={effort=1}',
            "review.allowed_models.0.options",
        ),
        ("[review]\nhigh_risk_paths=[false]", "review.high_risk_paths"),
        ("[consult]\nwrong=true", "consult.wrong"),
        ('[work]\nproject="!"', "work.project"),
        ('[parity]\nregenerable_dirs=[".."]', "parity.regenerable_dirs"),
        ("[handoff]\ninterval_minutes=true", "handoff.interval_minutes"),
        ('[work]\nproject="AB"\n[tickets]\nproject="CD"', "tickets.project"),
    ],
)
def test_bad_structure_anywhere_rejects_all_gates(
    workspace: Path, capsys: pytest.CaptureFixture[str], config: str, field: str
) -> None:
    (workspace / ".harness.toml").write_text(config)
    assert harness_cli.main(["ui", "status", "--workspace", str(workspace)]) == 1
    assert f"key={field}" in capsys.readouterr().err


def test_doctor_warns_about_unknown_table_without_failing(
    workspace: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli import onboarding
    from harness_cli.probes import Check

    monkeypatch.chdir(workspace)
    config = workspace / ".harness.toml"
    with (
        patch.object(
            onboarding,
            "inspect",
            side_effect=[onboarding.Inspection(), onboarding.Inspection()],
        ),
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
        config.write_text("[future]\nflag=true")
        assert harness_cli.main(["doctor", "--json"]) == 0
        out = capsys.readouterr()
        assert len(out.err.splitlines()) == 1
        assert any(
            c["code"] == "workspace.policy_unknown_table" and c["note"]
            for c in json.loads(out.out)["checks"]
        )
        config.write_text("[ui]\ntypo=false")
        assert harness_cli.main(["doctor", "--json"]) == 3
        assert "ui.typo" in capsys.readouterr().out
