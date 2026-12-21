"""Public contract and certification regressions."""

import json
from pathlib import Path

import pytest

import harness_cli
from harness_core import paths, radar, work


@pytest.fixture
def item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[paths.HarnessPaths, Path, radar.Actor, str]:
    ws = tmp_path / "source"
    ws.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    monkeypatch.setenv("CODEX_THREAD_ID", "writer-native")
    for name in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_SESSION_ID",
        "HARNESS_AUTHOR_MODEL",
        "T3CODE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = paths.resolve()
    actor = radar.current_actor()
    wid = work.start_work(cfg, ws, actor, title="Example", offline=True)["item"]["id"]
    return cfg, ws, actor, wid


@pytest.mark.parametrize("as_json", [False, True])
def test_spec_first_write_and_retry(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    cfg, ws, actor, wid = item
    contract = ws / "contract.json"
    contract.write_text(
        json.dumps(
            {
                "criteria": [
                    {"code": "AC-1", "text": "Checks run", "proof_class": "test"}
                ]
            }
        )
    )
    cmd = ["work", "--workspace", str(ws), "spec", wid, "--from-file", str(contract)]
    for index, use_json in enumerate((as_json, as_json, not as_json)):
        assert harness_cli.main([*cmd, *(["--json"] if use_json else [])]) == 0
        out = capsys.readouterr().out
        if use_json:
            result = json.loads(out)
            assert result["generation"] == 1 and result["criteria_count"] == 1
            assert bool(result.get("noop")) == bool(index)
        else:
            assert f"Work Contract {wid} v1" in out and "Checks run" in out
    assert work.get_contract_spec(cfg, ws, actor, work_id=wid)["generation"] == 1
    with work.open_db(cfg, ws) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM work_events WHERE kind='contract_updated'"
            ).fetchone()[0]
            == 1
        )
