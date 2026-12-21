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


def test_waived_spec_never_claims_cached_certification(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, wid = item
    work.define_contract(
        cfg,
        ws,
        actor,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks run", "proof_class": "test"}],
    )
    work.grant_waiver(
        cfg,
        ws,
        radar.Actor("approver", "claude", True),
        work_id=wid,
        criterion_code="AC-1",
        reason="Exception",
    )
    with work.open_db(cfg, ws, write=True) as db:
        db.execute("UPDATE work_items SET certified=1,status='done' WHERE id=?", (wid,))
    cmd = ["work", "--workspace", str(ws), "spec", wid]
    assert harness_cli.main([*cmd, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["criteria"][0]["derived_status"] == "waived"
    assert "certified" not in data["item"]
    assert data["item"]["certified_cached"] is True
    assert data["item"]["certification_revalidated"] is False
    assert harness_cli.main(cmd) == 0
    assert "cached only" in capsys.readouterr().out


def test_spec_seeks_latest_with_fixed_output_and_more_history(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws, actor, wid = item
    work.define_contract(
        cfg,
        ws,
        actor,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks run", "proof_class": "test"}],
    )
    import sqlite3
    from typing import Any

    connect = sqlite3.connect
    steps = 0

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)

        def tick() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(tick, 1)
        return conn

    monkeypatch.setattr(sqlite3, "connect", trace)

    def read() -> int:
        nonlocal steps
        steps = 0
        current = work.get_contract_spec(cfg, ws, actor, work_id=wid, now=200)
        assert current["criteria"][0]["latest_attempt"]["attempt_id"] == "latest"
        assert current["criteria"][0]["derived_status"] == "failed"
        return steps

    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            """INSERT INTO proof_attempts(attempt_id,work_id,generation,criterion_code,evidence_kind,created_at)
          VALUES('latest',?,1,'AC-1','receipt',100)""",
            (wid,),
        )
    baseline = read()
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            """INSERT INTO proof_attempts(attempt_id,work_id,generation,criterion_code,evidence_kind,created_at)
          SELECT value,?,1,'AC-1','receipt',99 FROM json_each(?)""",
            (wid, json.dumps(list(range(1000)))),
        )
        db.execute(
            """INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,approved_by,reason,expires_at,created_at)
          SELECT value,?,1,'AC-1','other','expired',99,10 FROM json_each(?)""",
            (wid, json.dumps(list(range(1000)))),
        )
    assert read() < baseline * 2
