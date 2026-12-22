"""Public contract and certification regressions."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, receipts, work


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


def test_simultaneous_verifications_preserve_both_producers(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
) -> None:
    cfg, ws, actor, _ = item
    fp = receipts.TreeFingerprint("repo", "a" * 40, "targets", "digest", "policy", {})

    def save(who: radar.Actor, ok: bool = True) -> str:
        return receipts.save_receipt(
            cfg,
            ws,
            who,
            fingerprint=fp,
            targets=[],
            sensor_findings=[],
            steps=[{"name": "tests", "ok": ok}],
            ok=ok,
            duration_ms=1,
            now=100,
        )["receipt_id"]

    # Initialize WAL before racing the writes.
    save(actor, False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(save, (actor, radar.Actor("second", "claude", True))))
    assert len(set(ids)) == 2
    assert [
        r["thread_id"] for rid in ids if (r := receipts.get_receipt(cfg, ws, rid))
    ] == ["writer", "second"]
    hit = receipts.lookup_fresh_receipt(cfg, ws, fingerprint=fp, now=101)
    assert hit and hit["receipt_id"] in ids
    save(actor, False)
    assert receipts.lookup_fresh_receipt(cfg, ws, fingerprint=fp, now=101) is None
    with receipts.open_db(cfg, ws) as db:
        assert db.execute("SELECT COUNT(*) FROM step_history").fetchone()[0] == 4


def test_completion_batches_distinct_references(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws, actor, wid = item
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            # Checks without tests: a row written by hand cannot be a tested run that counts.
            """INSERT INTO receipts (receipt_id,repo,tree_sha,targets_hash,files_digest,policy_hash,ok,steps_json,thread_id,provider,created_at,
              run_tests,proof_plan_json)
          SELECT 'r'||value,'repo','tree','targets','files','policy',1,'[{"name":"lint","ok":true}]','writer','codex',100,
              0,'{"version":1,"scope":"untested"}' FROM json_each(?)""",
            (json.dumps(list(range(1000))),),
        )
    connect = sqlite3.connect

    def measure(n: int, distinct: bool) -> tuple[int, int]:
        with work.open_db(cfg, ws, write=True) as db:
            db.execute("UPDATE work_items SET active_contract_gen=1")
            db.execute("DELETE FROM proof_attempts")
            db.execute("DELETE FROM work_criteria")
            ids = json.dumps(list(range(n)))
            db.execute(
                """INSERT INTO work_criteria(work_id,generation,code,text,created_at,proof_class)
              SELECT ?,1,value,'Look at it',100,'manual' FROM json_each(?)""",
                (wid, ids),
            )
            db.execute(
                """INSERT INTO proof_attempts(attempt_id,work_id,generation,criterion_code,evidence_kind,evidence_ref,ok,created_at)
              SELECT value,?,1,value,'receipt','r'||(value * ?),1,100 FROM json_each(?)""",
                (wid, int(distinct), ids),
            )
        calls = 0
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal calls
            calls += 1
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            result = work.evaluate_completion_decision(
                cfg,
                ws,
                actor,
                work_id=wid,
                subject=work.CloseSubject("repo", "tree"),
                now=101,
            )
        assert result["ok"] and result["satisfied_count"] == n
        print(n, distinct, calls, len(statements))
        return calls, len(statements)

    assert measure(1, True) == measure(1000, False) == measure(1000, True)


@pytest.mark.parametrize("walkthrough", [False, True])
def test_capture_batches_preserve_scope(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
    walkthrough: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws, _, _ = item
    kind = "walkthrough" if walkthrough else "visual"
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            f"""INSERT INTO {kind}_receipts({kind}_id,repo,tree_sha,targets_hash,policy_hash,review_verdict,created_at,updated_at)
            SELECT 'id'||value,'repo','tree','targets','policy',CASE WHEN value=0 THEN 'fail' ELSE 'pending' END,10,10
            FROM json_each(?)""",
            (json.dumps(list(range(1000))),),
        )
    connect = sqlite3.connect
    counts: list[tuple[int, int]] = []
    for n in (1, 1000):
        calls: list[str] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            calls.append("db")
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            batch = receipts.get_capture_snapshots(
                cfg, ws, [f"id{i}" for i in range(n)], walkthrough=walkthrough
            )
        assert len(batch) == n
        assert all(entry.latest_id == "id999" for entry in batch.values())
        counts.append((len(calls), len(statements)))
    assert counts[0] == counts[1]
    # The rejection on that tree has one definition, read once for the whole decision.
    verdict = receipts.tree_verdicts(cfg, ws, {"repo": "tree"})[
        "evaluate" if walkthrough else "visual", "repo"
    ]
    assert verdict.stands and verdict.rejected_id == "id0"


def test_contract_and_verification_only_exclude_threads_and_an_older_event_changes_nothing(
    item: tuple[paths.HarnessPaths, Path, radar.Actor, str],
) -> None:
    cfg, ws, actor, wid = item
    contract = radar.Actor("contract", "claude", True)
    work.define_contract(
        cfg,
        ws,
        contract,
        work_id=wid,
        allow_cross_thread=True,
        criteria=[{"text": "Run checks", "proof_class": "test"}],
    )
    fp = receipts.TreeFingerprint("repo", "a" * 40, "t", "d", "p", {})
    evidence = receipts.save_receipt(
        cfg,
        ws,
        radar.Actor("verifier", "claude", True),
        fingerprint=fp,
        targets=[],
        sensor_findings=[],
        steps=[],
        ok=False,
        duration_ms=1,
    )
    work.note_evidence_producer(cfg, ws, wid, evidence)
    rec = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        actor,
        work_id=wid,
        contract_gen=1,
        fingerprint=fp,
        base_url="",
        routes=["/"],
    )
    authors = receipts.evaluation_producers(cfg, ws, rec)
    assert {"contract", "writer", "writer-native", "verifier"} <= authors.threads
    assert authors.families == {"openai"}
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "INSERT INTO work_events(work_id,kind,created_at) VALUES(?,'start',42)",
            (wid,),
        )
    # An event from before producers were recorded takes nothing away: the item is
    # judged by the producers its store names.
    assert receipts.evaluation_producers(cfg, ws, rec) == authors
    assert work.get_contract_spec(cfg, ws, actor, work_id=wid)["generation"] == 1
