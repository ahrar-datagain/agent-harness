"""Portable proof checks use the recorded Git tree and the effective policy."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, radar, receipts, verify, verify_policy, work
from harness_core.leak.repository import git


def _init(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "test@example.org")
    (root / ".git/info/exclude").write_text(".venv\n")
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "pytest.ini").touch()
    (root / "service.py").write_text("value = 1\n")
    (root / "test_service.py").write_text(
        "import service\n\n\ndef test_contract():\n    assert service.value == 1\n"
    )
    (root / "other.py").write_text("def test_other():\n    pass\n")
    git(root, "add", "--", "service.py", "test_service.py", "pytest.ini", "other.py")
    git(root, "commit", "-qm", "base")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "repo"
    _init(folder)
    return folder


def _run(ws: Path, *targets: str) -> dict[str, Any]:
    result = verify.verify_changed(
        paths.resolve(),
        ws,
        radar.current_actor(),
        targets or ["service.py"],
        use_cache=False,
        retry_flaky=False,
        whole_tree=True,
    )
    assert result["ok"] and result["receipt"]["run_tests"], result["steps"]
    return result["receipt"]


def _reason(ws: Path, row: dict[str, Any], need: bool = True) -> str:
    return verify.proof_refusals(ws, [(row, need)])[(row["receipt_id"], need)]


def test_precommit_proof_survives_relocation_and_later_edits(repo: Path) -> None:
    source = repo / "service.py"
    source.write_text("value = 1  # change\n")
    row = _run(repo)
    git(repo, "commit", "-qm", "verified", "--", source.name)
    assert git(repo, "rev-parse", "HEAD^{tree}").decode().strip() == row["tree_sha"]
    assert _reason(repo, row) == ""
    other = repo.parent / "moved" / repo.name
    other.parent.mkdir()
    repo.rename(other)
    (other / ".venv").unlink()
    assert not verify.matches_receipt(other, row)
    assert _reason(other, row) == ""
    (other / "test_service.py").write_text("raise AssertionError\n")
    (other / "pytest.ini").unlink()
    git(other, "commit", "-qm", "later", "--", "test_service.py", "pytest.ini")
    assert _reason(other, row) == ""
    assert str(repo) not in json.dumps(row["proof_plan"])
    assert "test_plan_changed" != _reason(other, dict(row, tree_sha="0" * 40))
    assert _reason(other, dict(row, tree_sha="0" * 40)) == "proof_inputs_unbound"


def test_relevant_policy_and_command_only(repo: Path) -> None:
    row = _run(repo)
    policy = repo / ".harness.toml"
    policy.write_text('[verify.mappings]\n"elsewhere.py" = ["other.py"]\n')
    assert _reason(repo, row) == ""
    policy.write_text('[verify.mappings]\n"service.py" = ["other.py"]\n')
    assert _reason(repo, row) == "test_plan_changed"
    policy.write_text(
        '[verify.commands."."]\npytest = [".venv/bin/python", "-m", "pytest", "-x"]\n'
    )
    assert _reason(repo, row) == "test_plan_changed"


@pytest.mark.parametrize("filename", ["test_service.py", "conftest.py", "pytest.ini"])
def test_unlisted_input_cannot_be_restored_into_proof(
    repo: Path, filename: str
) -> None:
    path = repo / filename
    original = path.read_bytes() if path.exists() else None
    path.write_text("# changed during verification\n" + (original or b"").decode())
    row = _run(repo)
    if original is not None:
        path.write_bytes(original)
    else:
        path.unlink()
    assert git(repo, "status", "--porcelain") == b""
    assert row["tree_sha"] == git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    assert _reason(repo, row) == "proof_inputs_unbound"
    assert row["proof_plan"]["reason"] == "mismatch"
    assert row["proof_plan"]["paths"] == [filename]


def test_uncertain_or_incomplete_evidence_never_upgrades(repo: Path) -> None:
    row = _run(repo)
    assert _reason(repo, row) == ""
    invalid: list[dict[str, Any] | None] = [
        None,
        {},
        {"version": 1, "members": []},
        {"version": 999},
    ]
    for plan in invalid:
        assert _reason(repo, dict(row, proof_plan=plan)) == "proof_inputs_unbound"
    assert _reason(repo, dict(row, proof_plan=None)) == "proof_inputs_unbound"
    row["steps"][-1]["execution"]["attempts"][-1]["complete"] = False
    assert _reason(repo, row) == "no_executed_tests"


def test_member_vector_and_node_loader(repo: Path) -> None:
    web = repo.parent / "web"
    _init(web)
    (web / "package.json").write_text('{"scripts":{"test":"node --test"}}')
    (web / "widget.mjs").write_text("export const value = 2;")
    (web / "widget.test.mjs").write_text(
        'import test from "node:test"; import {strictEqual} from "node:assert";'
        'import {value} from "./widget.mjs"; test("value",()=>strictEqual(value,2));'
    )
    git(web, "add", "--", "widget.mjs", "widget.test.mjs", "package.json")
    git(web, "commit", "-qm", "web")
    ws = repo.parent
    row = _run(ws, "repo/service.py", "web/widget.mjs")
    assert _reason(ws, row) == ""
    (web / "package.json").unlink()
    assert _reason(ws, row) == ""
    (ws / ".harness.toml").write_text(
        '[verify.commands.web]\nnode = ["node", "--test", "--test-concurrency=1"]\n'
    )
    assert _reason(ws, row) == "test_plan_changed"
    (ws / ".harness.toml").unlink()
    web.rename(ws / "different")
    assert _reason(ws, row) == "proof_inputs_unbound"


def test_object_reads_batched_for_distinct_proofs(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests = [f"test_batch_{i}.py" for i in range(1000)]
    for name in tests:
        os.link(repo / "test_service.py", repo / name)
    git(repo, "add", "--", *tests)
    git(repo, "commit", "-qm", "tests")
    one = _run(repo, tests[0])
    many = _run(repo, *tests)
    start = subprocess.Popen
    commands: list[str] = []
    reads: list[int] = []
    load = verify_policy.load

    def track(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        commands.append(
            next(
                (
                    arg
                    for arg in cmd
                    if arg
                    in {
                        "for-each-ref",
                        "symbolic-ref",
                        "rev-parse",
                        "cat-file",
                        "ls-tree",
                    }
                ),
                "other",
            )
        )
        return start(cmd, *args, **kwargs)

    def settings(ws: Path):
        reads.append(1)
        return load(ws)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("the matcher must not query SQLite")

    monkeypatch.setattr(verify_policy, "load", settings)
    monkeypatch.setattr(subprocess, "Popen", track)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    for count, record in ((1, one), (1, many), (1000, one)):
        commands.clear()
        reads.clear()
        asks = [(dict(record, receipt_id=f"sample-{n}"), True) for n in range(count)]
        results = verify.proof_refusals(repo, asks)
        assert len(results) == count and set(results.values()) == {""}
        # One owner and one object store at all three sizes. The policy
        # file is absent. Git confirms this in one literal lookup.
        assert reads == [1] and commands == [
            "for-each-ref",
            "cat-file",
            "ls-tree",
            "cat-file",
        ]
        print("proof batch", count, len(record["targets"]), commands)


def _direct(repo: Path) -> dict[str, Any]:
    return receipts.save_receipt(
        paths.resolve(),
        repo,
        radar.current_actor(),
        fingerprint=receipts.compute_tree_fingerprint(repo, ["service.py"]),
        targets=["service.py"],
        ok=True,
        run_tests=True,
        duration_ms=1,
        sensor_findings=[],
        steps=[{"name": "pytest-mapped", "ok": True}],
    )


def test_new_writes_are_never_legacy(repo: Path) -> None:
    row = _direct(repo)
    assert row["proof_plan"]["reason"] == "unknown"
    assert _reason(repo, row) == "proof_inputs_unbound"
    row = _run(repo)
    cfg = paths.resolve()
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET proof_plan_json=NULL WHERE receipt_id=?",
            (row["receipt_id"],),
        )
    changed = receipts.get_receipt(cfg, repo, row["receipt_id"])
    assert changed and changed["proof_plan"] is None
    assert _reason(repo, changed) == "proof_inputs_unbound"
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute("UPDATE receipts SET proof_plan_json='not-json'")
    changed = receipts.get_receipt(cfg, repo, row["receipt_id"])
    assert changed and _reason(repo, changed) == "proof_inputs_unbound"


def test_upgrade_preserves_old_rows_without_rewriting_them(repo: Path) -> None:
    cfg = paths.resolve()
    rid = _direct(repo)["receipt_id"]
    db = sqlite3.connect(receipts.db_path(cfg, repo), isolation_level=None)

    def columns() -> list[str]:
        return [r[1] for r in db.execute("PRAGMA table_info(receipts)")]

    try:
        db.execute("ALTER TABLE receipts DROP COLUMN proof_plan_json")
        initial = receipts.get_receipt(cfg, repo, rid)
        assert initial and _reason(repo, initial) == "proof_identity_missing"
        assert "proof_plan_json" not in columns()
        with receipts.open_db(cfg, repo, write=True):
            pass
        assert "proof_plan_json" in columns()
        assert db.execute("SELECT proof_plan_json FROM receipts").fetchone()[0] is None
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
            policy_hash,run_tests,ok,steps_json,created_at)
            VALUES('old-client','repo','t','x','f','p',1,1,?,1)""",
            (json.dumps([{"name": "pytest-mapped", "ok": True}]),),
        )
        for key in (rid, "old-client"):
            later = receipts.get_receipt(cfg, repo, key)
            assert later and _reason(repo, later) == "proof_identity_missing"
    finally:
        db.close()


@pytest.mark.parametrize("run_tests", [True, False])
@pytest.mark.parametrize("need", [True, False])
def test_new_without_execution(repo: Path, run_tests: bool, need: bool) -> None:
    target = "other.py" if run_tests else "service.py"
    result = verify.verify_changed(
        paths.resolve(),
        repo,
        radar.current_actor(),
        [target],
        run_tests=run_tests,
        use_cache=False,
    )
    assert result["ok"] and not result["receipt"]["run_tests"]
    row = result["receipt"]
    assert row["proof_plan"] is not None
    outcome = verify.proof_refusals(repo, [(row, need), (row, not need)])
    assert outcome[(row["receipt_id"], True)] == "no_executed_tests"
    assert outcome[(row["receipt_id"], False)] == ""
    stripped = dict(row, proof_plan=None)
    assert _reason(repo, stripped, True) == "no_executed_tests"
    assert _reason(repo, stripped, False) == "proof_identity_missing"


def test_idle_timeout_changes_cache_only(repo: Path) -> None:
    row = _run(repo)
    (repo.parent / "t3.json").write_text("{}")
    (repo.parent / ".harness.toml").write_text("[verify]\ntest_idle_seconds = 875\n")
    assert verify_policy.load(repo).test_idle_seconds == 875
    assert not verify.matches_receipt(repo, row)
    assert _reason(repo, row) == ""


def test_source_from_older_client_before_or_after_upgrade(repo: Path) -> None:
    import time

    from harness_core import land

    git(repo, "switch", "-qc", "feature")
    (repo / "service.py").write_text("value = 1  # edit\n")
    git(repo, "commit", "-qm", "source", "--", "service.py")
    cfg = paths.resolve()
    row = _run(repo)
    git(repo, "switch", "-q", "main")
    step = {
        "name": "pytest-mapped",
        "repo": repo.name,
        "ok": True,
        "duration_ms": 0.1,
        "command": ["/example/.venv/bin/pytest", "-q", "test_service.py"],
    }
    now = int(time.time())

    def preview():
        return land.land_branch(
            cfg, repo, radar.current_actor(), "feature", into_ref="main", run_tests=True
        )

    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET proof_plan_json=NULL,steps_json=?,policy_hash='old',created_at=? WHERE receipt_id=?",
            (json.dumps([step]), now - 3540, row["receipt_id"]),
        )
    ready = preview()
    assert (
        ready["verdict"] == "READY"
        and ready["receipt"]["receipt_id"] == row["receipt_id"]
    )
    assert (
        ready["verification_proof"]["grade"]
        == ready["receipt"]["proof_grade"]
        == "legacy"
    )
    assert "before" in str(ready["warnings"]) and "--no-cache" in str(ready["warnings"])
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute("UPDATE receipts SET created_at=?", (now - 7200,))
    assert preview()["verdict"] == "BLOCKED"
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute("UPDATE receipts SET created_at=?,steps_json='[]'", (now,))
    assert preview()["verdict"] == "BLOCKED"
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute("UPDATE receipts SET steps_json=?", (json.dumps([step]),))
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,policy_hash,run_tests,ok,created_at)
                     SELECT 'later',repo,tree_sha,targets_hash,files_digest,'other',0,0,created_at-1 FROM receipts WHERE receipt_id=?""",
            (row["receipt_id"],),
        )
    assert preview()["verdict"] == "BLOCKED"


def test_legacy_predicate_requires_historical_shape(
    repo: Path,
) -> None:
    step: dict[str, Any] = dict(
        name="pytest-mapped",
        repo="api",
        ok=True,
        duration_ms=5,
        command=["/example/.venv/bin/pytest", "-q", "test_a.py"],
    )
    row = dict(
        receipt_id="old",
        ok=True,
        run_tests=True,
        steps=[step],
        proof_plan=None,
    )
    assert _reason(repo, row) == "proof_identity_missing"
    assert _reason(repo, row, False) == "proof_identity_missing"
    assert _reason(repo, dict(row, steps=[])) == "no_executed_tests"
    assert _reason(repo, dict(row, run_tests=False)) == "no_executed_tests"
    markers: list[dict[str, Any]] = [
        {"plan_hash": "mapped-v2:tree:abc"},
        {"execution": {}},
        {"input_note": "plain"},
        {"reuse_error": "moved"},
    ]
    for marker in markers:
        assert _reason(repo, dict(row, steps=[step | marker])) == "proof_inputs_unbound"


def test_local_sample_is_bounded_and_stays_out_of_usage(repo: Path) -> None:
    from harness_core import telemetry

    for number in range(7):
        (repo / f"outside-{number}").touch()
    cfg = paths.resolve()
    result = verify.verify_changed(
        cfg, repo, radar.current_actor(), ["service.py"], whole_tree=True
    )
    row = result["receipt"]
    plan = row["proof_plan"]
    assert plan["scope"] == "local" and plan["path_count"] == 7
    assert _reason(repo, row) == "proof_surroundings_local"
    sample = ["outside-0", "outside-1", "outside-2"]
    assert result["verification_proof"]["paths"] == sample
    assert "and 4 more" in result["verification_proof"]["message"]
    assert "outside-" not in json.dumps(row)
    with receipts.open_db(cfg, repo, write=True) as db:
        raw = db.execute(
            "SELECT proof_plan_json FROM receipts WHERE receipt_id = ?",
            (row["receipt_id"],),
        ).fetchone()[0]
        assert "outside-" not in raw
        # A previous build kept those names. Reading the row must leave it untouched.
        legacy = json.dumps(plan | {"paths": sample})
        db.execute(
            "UPDATE receipts SET proof_plan_json = ? WHERE receipt_id = ?",
            (legacy, row["receipt_id"]),
        )
    hit = verify.verify_changed(
        cfg, repo, radar.current_actor(), ["service.py"], whole_tree=True
    )
    assert hit["cached"] and hit["receipt_id"] == row["receipt_id"]
    assert hit["verification_proof"]["paths"] == []
    assert hit["verification_proof"]["path_count"] == 7
    assert "outside-" not in json.dumps(hit)
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        assert (
            db.execute(
                "SELECT proof_plan_json FROM receipts WHERE receipt_id = ?",
                (row["receipt_id"],),
            ).fetchone()[0]
            == legacy
        )
    with telemetry.open_db(paths.resolve()) as db:
        assert db is not None
        assert (
            db.execute(
                "SELECT COUNT(*) FROM events WHERE meta LIKE '%outside-0%'"
            ).fetchone()[0]
            == 0
        )


def test_isolation_is_a_portable_requirement(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Private(verify_policy.VerifyPolicy):
        isolate_tests: bool = True

    row = _run(repo)
    current = verify_policy.load(repo)
    private = Private(current.test_idle_seconds, current.mappings, current.commands)

    def policy(_: Path) -> verify_policy.VerifyPolicy:
        return private

    monkeypatch.setattr(verify_policy, "load", policy)
    assert _reason(repo, row) == "test_plan_changed"


def test_missing_tree_never_borrows_a_live_selection(repo: Path) -> None:
    row = _run(repo)
    absent = "d" * 40
    row["proof_plan"]["members"][0]["tree"] = absent
    assert _reason(repo, dict(row, tree_sha=absent)) == "proof_inputs_unbound"


def test_outward_projections_omit_local_samples(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import handoff, telemetry, watchdog

    cfg = paths.resolve()
    actor = radar.current_actor()
    item = work.start_work(
        cfg, repo, actor, title="Scope", raw_files=["service.py"], offline=True
    )["item"]
    name = "private-local-sentinel.md"
    (repo / name).write_text("extra\n")
    row = verify.verify_changed(cfg, repo, actor, ["service.py"], use_cache=False)[
        "receipt"
    ]
    assert name not in json.dumps(row)
    assert _reason(repo, row) == "proof_surroundings_local"
    submitted = work.submit_work(cfg, repo, actor, work_id=item["id"])
    assert submitted["ok"] and submitted["queued_sync"]
    with work.open_db(cfg, repo) as db:
        assert db is not None
        payload = db.execute(
            "SELECT pending_sync_json FROM work_items WHERE id=?", (item["id"],)
        ).fetchone()[0]
        assert row["receipt_id"] in payload and name not in payload
        comment = next(
            op["body"] for op in json.loads(payload) if op["op"] == "comment"
        )
        assert row["receipt_id"] in comment and name not in comment
    # Keep the proof in the local database, but remove the file itself so a
    # live inventory cannot independently supply its name to the packet.
    (repo / name).unlink()
    state = handoff.collect_state(cfg, repo, actor, full=True)
    state["draft"] = True
    packet = handoff.render(state, handoff.safe_point(state), None)
    assert row["receipt_id"] in packet and name not in packet
    watchdog.command_result(cfg, repo, actor, "verify", {"ok": True, "receipt": row})
    output = capsys.readouterr()
    assert name not in output.out + output.err
    with telemetry.open_db(cfg) as db:
        assert db is not None
        events = db.execute("SELECT meta,path FROM events").fetchall()
        assert events and name not in str([tuple(e) for e in events])


def test_landing_surroundings_and_later_failure(repo: Path) -> None:
    from harness_core import land

    git(repo, "switch", "-qc", "feature")
    (repo / "service.py").write_text("value = 1  # edit\n")
    git(repo, "commit", "-qm", "source", "--", "service.py")
    (repo / "local.md").touch()
    row = _run(repo)
    git(repo, "switch", "-q", "main")

    def preview():
        return land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            "feature",
            into_ref="main",
            run_tests=True,
        )

    ready = preview()
    assert (
        ready["verdict"] == "READY"
        and ready["receipt"]["receipt_id"] == row["receipt_id"]
    )
    assert (
        ready["verification_proof"]["grade"]
        == ready["receipt"]["proof_grade"]
        == "surroundings"
    )
    assert "uncommitted" in str(ready["warnings"])
    assert "no run on the exact tree" in str(ready["warnings"])
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,policy_hash,run_tests,ok,created_at)
        SELECT 'later',repo,tree_sha,targets_hash,files_digest,'other-policy',0,0,created_at-50 FROM receipts WHERE receipt_id=?""",
            (row["receipt_id"],),
        )
    failed = preview()
    assert failed["verdict"] == "BLOCKED"
    assert failed["verification_proof"]["code"] == "failed_later"
    assert "later" in " ".join(failed["reasons"])
    git(repo, "switch", "-q", "feature")
    (repo / "service.py").write_text("value = 1  # newer\n")
    git(repo, "commit", "-qm", "another change", "--", "service.py")
    git(repo, "switch", "-q", "main")
    assert preview()["verdict"] == "BLOCKED"


def test_opaque_unrelated_state_keeps_bound_proof_with_warning(repo: Path) -> None:
    nested = repo / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "README.md").touch()
    row = _run(repo)
    assert _reason(repo, row) == "proof_surroundings_local"
    assert row["proof_plan"]["scope"] == "unknown"
    assert "nested" not in str(row["proof_plan"]["paths"])
    assert row["proof_plan"]["path_count"] > 0


def test_loader_changed_by_test_is_unbound_even_after_restore(repo: Path) -> None:
    test = repo / "test_service.py"
    test.write_text(
        "from pathlib import Path\n\n\n"
        "def test_loader():\n"
        "    Path('conftest.py').write_text('# created\\n')\n"
    )
    git(repo, "commit", "-qm", "loader", "--", test.name)
    row = _run(repo)
    (repo / "conftest.py").unlink()
    assert _reason(repo, row) == "proof_inputs_unbound"
    assert "conftest.py" in row["proof_plan"]["paths"]


def test_deletion_is_bound_without_asking_a_removed_source_for_tests(
    repo: Path,
) -> None:
    git(repo, "rm", "-q", "--", "other.py")
    row = _run(repo, "service.py", "other.py")
    git(repo, "commit", "-qm", "remove file")
    assert _reason(repo, row) == ""


def test_later_changes_do_not_rejudge_the_writers_checkout(repo: Path) -> None:
    row = _run(repo)
    (repo / "note.md").write_text("different writer")
    for staged in (False, True):
        if staged:
            git(repo, "add", "--", "note.md")
        assert not verify.matches_receipt(repo, row)
        assert _reason(repo, row) == ""


def test_source_proof_seeks_latest_attempt_without_sorting(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = paths.resolve()
    row = _run(repo)
    traced: list[str] = []
    connect = sqlite3.connect

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(traced.append)
        return db

    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
                       policy_hash,run_tests,ok,created_at)
                       SELECT 'history-'||value,repo,tree_sha,targets_hash,files_digest,
                              'other',0,1,1 FROM receipts,json_each(?)
                       WHERE receipt_id=?""",
            (json.dumps(list(range(1000))), row["receipt_id"]),
        )
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", trace)
        hit = receipts.source_proof(
            cfg,
            repo,
            repo=row["repo"],
            tree_sha=row["tree_sha"],
            targets_hash=row["targets_hash"],
        )
    assert hit and hit["receipt_id"] == row["receipt_id"]
    sql = next(q for q in traced if "* FROM receipts" in q and "targets_hash=" in q)
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
    assert not any("TEMP B-TREE" in x for x in plan), plan


def test_unsupported_object_mode_names_the_required_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli
    from harness_core import git_version, parity

    valid = _run(repo)

    read = parity.read
    attempted: list[int] = []

    def unsupported(
        root: Path, *args: str, data: bytes = b"", missing: bool = False
    ) -> bytes:
        if "cat-file" in args and any("%(objectmode)" in arg for arg in args):
            attempted.append(1)
            # Exercise the actual Git command failure for an unsupported format.
            args = tuple(
                arg.replace("%(objectmode)", "%(unknown-mode)") for arg in args
            )
        return read(root, *args, data=data, missing=missing)

    monkeypatch.setattr(parity, "read", unsupported)
    monkeypatch.setattr(git_version, "here", lambda: "2.50.1")
    row = _run(repo)
    # Both the policy batch and the test inventory need object modes.
    assert attempted == [1, 1]
    assert _reason(repo, row) == "proof_git_unavailable"
    assert _reason(repo, valid) == "proof_git_unavailable"
    detail = row["proof_plan"]["detail"]
    requirement = f"Git {git_version.NEEDED}"
    assert "has Git 2.50.1." in detail and requirement in detail
    doc = Path(__file__).resolve().parents[3] / "docs/mapped-verification.md"
    assert requirement in doc.read_text()
    assert (
        harness_cli.main(
            ["verify", "--workspace", str(repo), "--no-cache", "service.py"]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "cannot prove" in output and requirement in output and "service.py" in output
    ask = ["work", "verify", "--workspace", str(repo), "--files", "service.py"]
    assert harness_cli.main(ask) == 0
    output = capsys.readouterr().out
    assert "cannot prove" in output and requirement in output
    # With a newer Git the run is made again, and then it proves the tree.
    monkeypatch.undo()
    again = verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), ["service.py"], run_tests=True
    )
    assert not again["cached"] and again["verification_proof"]["code"] == ""


@pytest.mark.parametrize("scope", ["tree", "local", "moved", "unknown"])
def test_a_plan_without_members_is_no_proof(repo: Path, scope: str) -> None:
    from harness_core import proof_plan

    row = _run(repo)
    assert proof_plan.recorded(row, ["service.py"])["grade"]  # pyright: ignore[reportOptionalSubscript]
    row = {**row, "proof_plan": {"version": 1, "scope": scope}}
    said = proof_plan.recorded(row, ["service.py"])
    assert said and said["code"] == "proof_inputs_unbound" and said["grade"] is None


@pytest.mark.parametrize("conversion", ["crlf", "filter", "filemode"])
def test_git_normalized_inputs_still_detect_real_edits(
    repo: Path, conversion: str
) -> None:
    name = "test_service.py"
    test = repo / name
    if conversion == "filemode":
        git(repo, "config", "core.fileMode", "false")
        test.chmod(0o755)
    else:
        test.write_text("# clean\n" + test.read_text())
        rule = "text eol=crlf"
        if conversion == "filter":
            git(repo, "config", "filter.sample.clean", "sed s/smudged/clean/g")
            git(repo, "config", "filter.sample.smudge", "sed s/clean/smudged/g")
            rule = "filter=sample"
        (repo / ".gitattributes").write_text(f"{name} {rule}\n")
        git(repo, "add", "--", name, ".gitattributes")
        git(repo, "commit", "-qm", "conversion")
        test.unlink()
        git(repo, "checkout-index", "-u", "--", name)
        assert test.read_bytes() != git(repo, "show", f"HEAD:{name}")
    assert git(repo, "status", "--porcelain") == b""
    row = _run(repo)
    assert row["proof_plan"]["scope"] == "tree"
    assert _reason(repo, row) == ""
    test.write_bytes(b"# genuine new edit\n" + test.read_bytes())
    changed = _run(repo)
    assert _reason(repo, changed) == "proof_inputs_unbound"
    assert changed["proof_plan"]["paths"] == [name]


def test_verify_explains_unbound_even_on_a_local_hit(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli

    test = repo / "test_service.py"
    test.write_text("# uncommitted\n" + test.read_text())
    args = ["verify", "--workspace", str(repo), "service.py"]
    for cached in (False, True):
        assert harness_cli.main(args) == 0
        output = capsys.readouterr().out
        assert ("[receipt cached]" in output) == cached
        assert "cannot prove" in output and "test_service.py" in output
        assert "commit or revert" in output.lower()
    assert harness_cli.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["verification_proof"]
    assert data["code"] == "proof_inputs_unbound" and data["grade"] is None
    assert data["paths"] == ["test_service.py"]


def test_branch_explains_which_settings_or_paths_to_fix(repo: Path) -> None:
    from harness_core import land

    def preview():
        result = land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            "feature",
            into_ref="main",
            run_tests=True,
        )
        assert result["verdict"] == "BLOCKED"
        refusal = result["verification_proof"]
        assert refusal["message"] in " ".join(result["reasons"])
        assert refusal["grade"] is None
        return refusal

    git(repo, "switch", "-qc", "feature")
    (repo / "service.py").write_text("value = 1  # edit\n")
    git(repo, "commit", "-qm", "edit", "--", "service.py")
    _run(repo, "service.py", "test_service.py")
    git(repo, "switch", "-q", "main")
    other = preview()
    assert other["code"] == "proof_other_targets" and other["paths"] == ["service.py"]
    assert "harness verify --no-cache -- service.py" in other["message"]
    git(repo, "switch", "-q", "feature")
    test = repo / "test_service.py"
    original = test.read_text()
    test.write_text("# changed\n" + original)
    _run(repo)
    test.write_text(original)
    git(repo, "switch", "-q", "main")
    unbound = preview()
    assert unbound["code"] == "proof_inputs_unbound"
    assert unbound["paths"] == ["test_service.py"]
    assert "commit or revert" in unbound["message"].lower()
    git(repo, "switch", "-q", "feature")
    _run(repo)
    git(repo, "switch", "-q", "main")
    policy = repo / ".harness.toml"
    policy.write_text('[verify.mappings]\n"service.py" = ["other.py"]\n')
    untracked = preview()
    assert untracked["code"] == "test_plan_changed"
    assert "commit or revert" not in untracked["message"].lower()
    git(repo, "add", "--", policy.name)
    # A new index entry is not a committed version to compare to.
    assert preview()["code"] == "test_plan_changed"
    git(repo, "commit", "-qm", "different plan")
    policy.write_text(
        '[verify.commands."."]\npytest = [".venv/bin/python", "-m", "pytest", "-x"]\n'
    )
    dirty = preview()
    assert dirty["code"] == "proof_policy_dirty" and dirty["paths"] == [policy.name]
    assert (
        "commit or revert" in dirty["message"].lower()
        and policy.name in dirty["message"]
    )
    git(repo, "commit", "-qm", "different command", "--", policy.name)
    policy.write_text(policy.read_text() + "# a comment only\n")
    changed = preview()
    assert changed["code"] == "test_plan_changed"
    assert "harness verify --no-cache" in changed["message"]


def test_hash_batch_quotes_paths_and_excludes_links(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import parity, proof_plan

    odd = 'snow 雪"\n\\.py'
    (repo / odd).write_text("value = 1\n")
    (repo / "linked.py").symlink_to(odd)
    (repo / "linked-dir").symlink_to(repo, target_is_directory=True)
    names = {odd, "linked.py", "linked-dir/service.py"}
    git(repo, "add", "--", odd)
    read = parity.read
    batches: list[bytes] = []

    def spy(root: Path, *args: str, data: bytes = b"", missing: bool = False) -> bytes:
        if "hash-object" in args:
            batches.append(data)
        return read(root, *args, data=data, missing=missing)

    monkeypatch.setattr(parity, "read", spy)
    fp = receipts.compute_tree_fingerprint(repo, [odd])
    files = proof_plan.observe({repo: sorted(names)}, {}, fp, repo)[repo]
    assert files[odd] == ("100644", git(repo, "rev-parse", ":" + odd).decode().strip())
    assert len(batches) == 1 and b"linked" not in batches[0]
    for name in names - {odd}:
        assert files[name] == ("unreadable", "")


def test_proof_description_distinguishes_samples_from_all_paths(repo: Path) -> None:
    from harness_core import proof_plan

    for number in range(7):
        (repo / f"private-{number}").touch()
    row = _run(repo)
    description = proof_plan.describe(_reason(repo, row), row)
    assert description["path_count"] == 7 and description["paths"] == []
    assert "7 other paths" in description["message"] and "private-" not in str(
        description
    )
    failed = proof_plan.describe("failed_later", row)
    assert failed["path_count"] == 1 and failed["paths"] == ["service.py"]


def test_failed_clean_filter_describes_the_batch(repo: Path) -> None:
    from harness_core import proof_plan

    (repo / ".gitattributes").write_text("test_service.py filter=sample\n")
    for name in (".python-version", "uv.lock"):
        (repo / name).touch()
    git(repo, "add", "--", ".gitattributes", ".python-version", "uv.lock")
    git(repo, "commit", "-qm", "add inputs")
    git(repo, "config", "filter.sample.clean", "false")
    git(repo, "config", "filter.sample.required", "true")
    row = _run(repo)
    info = proof_plan.describe(_reason(repo, row), row)
    assert info["code"] == "proof_inputs_unbound" and info["grade"] is None
    assert "batch" in info["message"] and "clean filter" in info["message"]
    assert "test_service.py" not in info["paths"]
    assert info["path_count"] == 5 and "and 2 more" in info["message"]


def _linked_checkout(repo: Path, target: Path) -> None:
    git(repo, "worktree", "add", "-qb", "feature", str(target))
    (target / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (target / "service.py").write_text("value = 1  # feature\n")
    git(target, "commit", "-qm", "change", "--", "service.py")


@pytest.mark.parametrize("staged", [False, True])
def test_linked_verification_reports_dirty_owner_on_run_hit_and_landing(
    repo: Path, capsys: pytest.CaptureFixture[str], staged: bool
) -> None:
    import harness_cli
    from harness_core import land

    policy = repo / ".harness.toml"
    policy.write_text('[verify.mappings]\n"service.py" = ["other.py"]\n')
    (repo / "other.py").write_text("def test_other():\n    assert False\n")
    git(repo, "add", "--", policy.name, "other.py")
    git(repo, "commit", "-qm", "require failing test")
    linked = repo.parent / "linked"
    _linked_checkout(repo, linked)
    args = ["verify", "--workspace", str(linked), "service.py"]
    assert harness_cli.main(args) == 3
    assert "other.py" in capsys.readouterr().out
    policy.write_text("[verify]\n")
    if staged:
        git(repo, "add", "--", policy.name)
    assert git(linked, "status", "--porcelain") == b""
    for _ in range(2):
        assert harness_cli.main(args) == 0
        output = capsys.readouterr().out
        assert "[receipt cached]" not in output
        assert ".harness.toml" in output and "owning workspace" in output
        assert (
            "commit or revert" in output.lower()
            and "harness verify --no-cache" in output
        )
    assert harness_cli.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    proof = report["verification_proof"]
    assert proof["grade"] == "surroundings" and proof["paths"] == [policy.name]
    assert _reason(repo, report["receipt"]) == "proof_policy_dirty"
    landed = land.land_branch(
        paths.resolve(),
        repo,
        radar.current_actor(),
        "feature",
        into_ref="main",
        run_tests=True,
    )
    assert landed["verdict"] == "BLOCKED", landed["reasons"]
    assert landed["verification_proof"]["grade"] is None
    assert "other.py" in str(landed["reasons"])
    git(repo, "commit", "-qm", "record settings", "--", policy.name)
    assert _reason(repo, report["receipt"]) == "proof_surroundings_local"
    assert harness_cli.main(args) == 0
    replay = capsys.readouterr().out
    assert (
        "[receipt cached]" in replay and "differed" in replay and "--no-cache" in replay
    )
    assert _reason(repo, _run(linked)) == ""


def test_plain_workspace_settings_record_the_effective_values(repo: Path) -> None:
    from harness_core import proof_plan

    root = repo.parent
    _init(root / "second")
    (root / "t3.json").write_text("{}")
    policy = root / ".harness.toml"
    rules = [
        '"repo/service.py" = ["repo/other.py"]',
        '"second/service.py" = ["second/other.py"]',
    ]
    policy.write_text("[verify.mappings]\n" + "\n".join(rules))
    row = _run(root, "repo/service.py")
    proof = proof_plan.describe(_reason(root, row), row)
    assert proof["grade"] == "exact_tree"
    digest = row["proof_plan"]["settings_digest"]
    assert digest.startswith("verify-settings-v1:")
    policy.write_text("# reordered\n[verify.mappings]\n" + "\n".join(reversed(rules)))
    assert _run(root, "repo/service.py")["proof_plan"]["settings_digest"] == digest
    assert str(root) not in json.dumps(row["proof_plan"])


def test_untracked_settings_in_another_checkout_keep_original_grade(repo: Path) -> None:
    linked = repo.parent / "linked"
    _linked_checkout(repo, linked)
    (repo / ".harness.toml").write_text(
        '[verify.mappings]\n"service.py" = ["other.py"]\n'
    )
    original, other = _run(repo), _run(linked)
    assert _reason(repo, original) == "proof_surroundings_local"
    assert _reason(repo, other) == ""
    assert (
        original["proof_plan"]["settings_digest"]
        == other["proof_plan"]["settings_digest"]
    )


@pytest.mark.parametrize("state", ["untracked", "ignored", "tracked"])
def test_settings_diagnosis_is_per_receipt(
    repo: Path, state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from copy import deepcopy

    from harness_core import parity, proof_plan

    policy = repo / ".harness.toml"
    policy.write_text("[verify]\n")
    if state == "tracked":
        git(repo, "add", "--", policy.name)
        git(repo, "commit", "-qm", "tracked")
    if state == "ignored":
        with (repo / ".git/info/exclude").open("a") as stream:
            stream.write(policy.name + "\n")
    original = _run(repo)
    plan = original["proof_plan"]
    assert plan["scope"] == ("local" if state == "untracked" else "tree")
    obsolete = deepcopy(original)
    obsolete["proof_plan"]["members"][0]["plan"] = "previous protocol"
    if state == "tracked":
        policy.write_text("[verify]\ntest_idle_seconds = 875\n")
    assert _reason(repo, obsolete) == "test_plan_changed"
    policy.write_text('[verify.mappings]\n"service.py" = ["other.py"]\n')
    recent = _run(repo)
    assert _reason(repo, recent) == (
        "" if state == "ignored" else "proof_surroundings_local"
    )
    assert plan["settings_digest"] != recent["proof_plan"]["settings_digest"]
    legacy = deepcopy(original)
    del legacy["proof_plan"]["settings_digest"]
    assert _reason(repo, legacy) == "test_plan_changed"
    legacy["proof_plan"]["settings_digest"] = "verify-settings-v0:" + "0" * 64
    assert _reason(repo, legacy) == "test_plan_changed"
    current = deepcopy(recent)
    current["proof_plan"]["members"][0]["plan"] = "previous protocol"
    expected = "proof_policy_dirty" if state == "tracked" else "test_plan_changed"
    reason = _reason(repo, original)
    assert reason == expected
    advice = proof_plan.explain(reason, original)
    assert ("commit or revert" in advice.lower()) == (state == "tracked")
    assert ".harness.toml" in advice and "--no-cache" in advice
    read = parity.read
    calls: list[str] = []

    def spy(root: Path, *args: str, **kwargs: Any) -> bytes:
        calls.append(
            "settings"
            if any(a.startswith("--batch-command") for a in args)
            else args[0]
        )
        return read(root, *args, **kwargs)

    monkeypatch.setattr(parity, "read", spy)
    for count in (1, 1000):
        calls.clear()
        asks = [
            (dict(original if n % 2 == 0 else current, receipt_id=str(n)), True)
            for n in range(count)
        ]
        results = verify.proof_refusals(repo, asks)
        assert results == {
            (str(n), True): expected if n % 2 == 0 else "test_plan_changed"
            for n in range(count)
        }
        assert calls == [
            "for-each-ref",
            "settings",
            *([] if state == "tracked" else ["ls-tree"]),
            "cat-file",
        ]


def test_member_branch_advice_names_the_working_checkout_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import land

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    ws, task = tmp_path / "group", tmp_path / "task"
    ws.mkdir()
    task.mkdir()
    for name in ("alpha", "beta"):
        _init(ws / name)
        _linked_checkout(ws / name, task / name)

    def preview(source: str):
        return land.land_branch(
            paths.resolve(),
            ws,
            radar.current_actor(),
            source,
            repo_rel="alpha",
            into_ref="main",
            run_tests=True,
        )

    for code in ("proof_missing", "proof_other_targets"):
        if code == "proof_other_targets":
            _run(task, "alpha/service.py")
        result = preview("feature")
        assert result["verdict"] == "BLOCKED"
        info = result["verification_proof"]
        assert info["code"] == code
        assert info["message"] in " ".join(result["reasons"])
        assert "task checkout" in info["message"] and "--run-tests" in info["message"]
        assert "container" in info["message"] and "mappings" in info["message"]
        assert "harness verify --no-cache -- service.py" not in info["message"]
    ready = preview(str(task))
    assert ready["verdict"] == "READY", ready["reasons"]
    assert ready["receipt"]["run_tests"]


def test_linked_member_landing_runs_container_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import land

    monkeypatch.setenv("HOME", str(tmp_path))
    ws, task = tmp_path / "group", tmp_path / "task"
    ws.mkdir()
    task.mkdir()
    for name in ("alpha", "beta"):
        _init(ws / name)
        _linked_checkout(ws / name, task / name)
    source = task / "alpha"
    old = _run(source)
    (ws / ".harness.toml").write_text(
        '[verify.mappings]\n"alpha/service.py" = ["alpha/other.py"]\n'
        '[verify.commands.alpha]\npytest=[".venv/bin/python", "-m", "pytest", "-q"]\n'
    )
    assert _reason(source, old) == "test_plan_changed"
    row = _run(source)
    assert _reason(source, row) == ""
    assert row["steps"][-1]["command"][-3:] == ["--", "other.py", "test_service.py"]
    assert row["proof_plan"]["members"][0]["targets"] == ["service.py"]
    (source / "other.py").write_text("def test_extra(): assert False\n")
    git(source, "commit", "-qm", "red mapping", "--", "other.py")
    # Keep the failing mapped test outside the incoming paths.
    git(ws / "alpha", "merge", "--ff-only", "feature")
    (source / "service.py").write_text("value = 1  # only this source changes\n")
    git(source, "commit", "-qm", "new feature", "--", "service.py")
    for path in (task, source):
        result = land.land_branch(
            paths.resolve(),
            ws,
            radar.current_actor(),
            str(path),
            repo_rel="alpha",
            into_ref="main",
            run_tests=True,
        )
        assert result["verdict"] == "BLOCKED" and not result["applied"]
        assert result["changed_files"] == ["service.py"]


def test_effective_settings_in_subfolder_of_another_repository(repo: Path) -> None:
    from harness_core import proof_plan, workspace_policy

    group = repo / "member [group]"
    group.mkdir()
    member = group / "api"
    _init(member)
    (group / "t3.json").write_text("{}")
    settings = group / ".harness.toml"
    required = '[verify.mappings]\n"api/service.py" = ["api/other.py"]\n'
    settings.write_text(required)
    git(repo, "add", "--", ":(literal)member [group]/.harness.toml")
    git(repo, "commit", "-qm", "record group settings")
    assert workspace_policy.location(member).path == settings
    # An unprefixed entry only applies at the group root.
    unrelated = '"service.py" = ["other.py"]\n'
    settings.write_text(required + unrelated)
    complete = _run(member)
    assert complete["steps"][-1]["command"][-3:] == [
        "--",
        "other.py",
        "test_service.py",
    ]
    assert _reason(member, complete) == ""
    # Remove only the member's requirement, leaving the group entry in place.
    settings.write_text("[verify.mappings]\n" + unrelated)
    assert git(member, "status", "--porcelain") == b""
    row = _run(member)
    assert row["steps"][-1]["command"][-2:] == ["--", "test_service.py"]
    assert _reason(member, row) == proof_plan.POLICY_DIRTY
    proof = proof_plan.recorded(row, ["service.py"])
    assert proof is not None
    assert proof["grade"] == "surroundings" and settings.name in proof["paths"]
    assert "other.py" in proof["message"]
    assert "commit or revert" in proof["message"].lower()
    assert "harness verify --no-cache" in proof["message"]


def test_settings_read_failure_has_access_advice(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import parity, proof_plan
    from harness_core.errors import HarnessError

    read = parity.read

    def unavailable(root: Path, *args: str, **kwargs: Any) -> bytes:
        if any(a.startswith("--batch-command") for a in args):
            raise HarnessError("parity_scan_failed")
        return read(root, *args, **kwargs)

    monkeypatch.setattr(parity, "read", unavailable)
    row = _run(repo)
    proof = proof_plan.recorded(row, ["service.py"])
    assert proof and proof["grade"] == "surroundings"
    assert "repository access" in proof["message"]
    assert "harness verify --no-cache -- service.py" in proof["message"]


def _commit_settings(repo: Path, text: str) -> Path:
    path = repo / ".harness.toml"
    path.write_text(text)
    git(repo, "add", "--", path.name)
    git(repo, "commit", "-qm", "owner policy")
    return path


@pytest.mark.parametrize(
    "change", ["skip-worktree", "assume-unchanged", "missing", "restore", "advance"]
)
def test_settings_used_by_the_run_are_compared_with_owner_head(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from harness_core import proof_plan, verify_plan

    required = '[verify.mappings]\n"service.py" = ["other.py"]\n'
    (repo / "other.py").write_text("def test_other():\n    assert False\n")
    git(repo, "add", "--", "other.py")
    path = _commit_settings(repo, "# defaults\n" if change == "advance" else required)
    task = repo.parent / "task"
    _linked_checkout(repo, task)
    if change in ("skip-worktree", "assume-unchanged", "missing"):
        flag = "skip-worktree" if change == "missing" else change
        git(repo, "update-index", "--" + flag, "--", path.name)
    if change == "missing":
        path.unlink()
    elif change != "advance":
        path.write_text("# defaults\n")
    if change == "restore":
        # Put the file back after the effective policy is loaded, without a clock race.
        fingerprint = receipts.compute_tree_fingerprint

        def restore(*args: Any, **kwargs: Any) -> receipts.TreeFingerprint:
            path.write_text(required)
            return fingerprint(*args, **kwargs)

        monkeypatch.setattr(receipts, "compute_tree_fingerprint", restore)
    if change == "advance":
        execute = verify_plan.Plan.execute

        def advance(plan: verify_plan.Plan):
            _commit_settings(repo, required)
            return execute(plan)

        monkeypatch.setattr(verify_plan.Plan, "execute", advance)
    row = _run(task)
    assert git(repo, "status", "--porcelain") == b""
    assert row["steps"][-1]["command"][-2:] == ["--", "test_service.py"]
    proof = proof_plan.recorded(row, ["service.py"])
    assert proof and proof["grade"] == "surroundings"
    assert proof["paths"] == [path.name]
    assert "differed" in proof["message"] and "owning workspace" in proof["message"]
    assert "harness verify --no-cache -- service.py" in proof["message"]
    if change in ("restore", "advance"):
        assert _reason(repo, row) == "test_plan_changed"
    else:
        assert _reason(repo, row) == "proof_policy_dirty"


@pytest.mark.parametrize("layout", ["single", "linked", "subfolder"])
def test_loaded_and_committed_settings_use_the_same_defaults_and_spelling(
    repo: Path,
    layout: str,
) -> None:
    owner = repo
    run_in = repo
    if layout == "subfolder":
        owner = repo / "sub folder"
        owner.mkdir()
        (owner / "t3.json").write_text("{}")
        run_in = owner / "api"
        _init(run_in)
    policy = owner / ".harness.toml"
    mapping = '"service.py" = ["other.py"]\n'
    command = 'pytest = [".venv/bin/python", "-m", "pytest", "-x"]\n'
    policy.write_text(
        "[verify.mappings]\n" + mapping + '[verify.commands."."]\n' + command
    )
    git(repo, "add", "--", policy.relative_to(repo).as_posix())
    git(repo, "commit", "-qm", "policy")
    if layout == "linked":
        run_in = repo.parent / "task"
        _linked_checkout(repo, run_in)
    original = _run(run_in)["proof_plan"]
    assert original["scope"] == "tree" and not original["settings_issue"]
    policy.write_text(
        '# different spelling\nverify.commands.".".'
        + command
        + "verify.mappings."
        + mapping
    )
    checked = _run(run_in)["proof_plan"]
    assert checked["settings_digest"] == original["settings_digest"]
    assert not checked["settings_issue"]
    assert checked["scope"] == ("local" if layout == "single" else "tree")


@pytest.mark.parametrize(
    "edit",
    ["# comment\n", "[verify]\ntest_idle_seconds=875\n", "[parity]\ndisplay_limit=3\n"],
)
def test_nonselecting_edits_in_the_owner_do_not_lower_a_linked_run(
    repo: Path, edit: str
) -> None:
    path = _commit_settings(repo, "# defaults\n")
    linked = repo.parent / "linked"
    _linked_checkout(repo, linked)
    path.write_text(edit)
    assert _reason(repo, _run(linked)) == ""


def test_settings_refusal_after_a_committed_change_and_a_local_comment(
    repo: Path,
) -> None:
    path = _commit_settings(repo, "[verify]\n")
    row = _run(repo)
    updated = '[verify.mappings]\n"service.py" = ["other.py"]\n'
    path.write_text(updated)
    assert _reason(repo, row) == "proof_policy_dirty"
    git(repo, "commit", "-qm", "new plan", "--", path.name)
    path.write_text(updated + "# local comment\n")
    assert _reason(repo, row) == "test_plan_changed"


def test_old_modified_issue_never_asserts_a_settings_difference() -> None:
    from harness_core import proof_plan

    result = proof_plan.describe(
        proof_plan.LOCAL,
        {
            "run_tests": True,
            "proof_plan": {"settings_issue": "modified", "paths": [".harness.toml"]},
        },
        targets=["service.py"],
        command="harness verify --no-cache",
    )
    assert result["grade"] == "surroundings"
    assert "Git reported" in result["message"] and "differed" not in result["message"]
    assert "harness verify --no-cache -- service.py" in result["message"]


@pytest.mark.parametrize("kind", ["toml", "invalid", "link", "wrong_type", "encoding"])
def test_invalid_committed_settings_lower_the_grade_without_becoming_live_policy(
    repo: Path,
    kind: str,
) -> None:
    path = repo / ".harness.toml"
    if kind == "link":
        (repo / "target").write_text("[verify]\n")
        path.symlink_to("target")
        git(repo, "add", "--", "target")
    else:
        path.write_bytes(
            {
                "toml": b"[verify\n",
                "invalid": b"[verify]\nunknown = true\n",
                "wrong_type": b"verify=42\n",
                "encoding": b"#\xff",
            }[kind]
        )
    git(repo, "add", "--", path.name)
    git(repo, "commit", "-qm", "bad policy")
    task = repo.parent / "task"
    _linked_checkout(repo, task)
    path.unlink()
    path.write_text("[verify]\n")
    row = _run(task)
    assert row["proof_plan"]["settings_issue"] == "invalid"
    assert _reason(repo, row) == "proof_surroundings_local"


@pytest.mark.parametrize(
    "failure", ["unsupported", "timeout", "short", "framing", "size", "two_heads"]
)
def test_unavailable_settings_batch_is_unknown(
    repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from harness_core import parity

    _commit_settings(repo, "[verify]\n")
    read = parity.read

    def broken(root: Path, *args: str, **kwargs: Any) -> bytes:
        if not any(a.startswith("--batch-command") for a in args):
            return read(root, *args, **kwargs)
        if failure == "unsupported":
            return read(root, "cat-file", "--not-a-git-option")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("git", 120)
        output = read(root, *args, **kwargs)
        if failure == "short":
            return output[:-1]
        if failure == "framing":
            return output.replace(b"\0", b"\n", 1)
        if failure == "size":
            return output.replace(b"blob 9\0", b"blob 8\0")
        start = output.rindex(b"\0", 0, len(output) - 1) + 1
        return output[:start] + b"0" * 40 + output[start + 40 :]

    monkeypatch.setattr(parity, "read", broken)
    row = _run(repo)
    assert row["proof_plan"]["settings_issue"] == "unknown"
    assert _reason(repo, row) == "proof_surroundings_local"


def test_unavailable_committed_blob_is_not_an_absent_setting(repo: Path) -> None:
    from harness_core import proof_plan

    initial = proof_plan.approved_settings(repo, [repo])[repo]
    assert initial.policy is None and not initial.issue
    missing = b"1" * len(git(repo, "rev-parse", "HEAD").strip())
    tree = git(
        repo,
        "mktree",
        "--missing",
        data=b"100644 blob " + missing + b"\t.harness.toml\n",
    )
    commit = git(
        repo, "commit-tree", tree.decode().strip(), "-p", "HEAD", "-m", "incomplete"
    )
    git(repo, "update-ref", "refs/heads/main", commit.decode().strip())
    assert proof_plan.approved_settings(repo, [repo])[repo].issue == "unknown"


def test_a_receipt_of_all_a_source_changed_counts_after_a_part_of_it_landed(
    repo: Path,
) -> None:
    from harness_core import land

    cfg, actor = paths.resolve(), radar.current_actor()
    git(repo, "branch", "-M", "main")
    linked = repo.parent / "task"
    git(repo, "worktree", "add", "-qb", "topic", str(linked))
    if (repo / ".venv").exists():
        (linked / ".venv").symlink_to((repo / ".venv").resolve())
    (linked / "one.py").write_text("ONE = 1\n")
    git(linked, "add", "--", "one.py")
    git(linked, "commit", "-qm", "one")
    (repo / "other.txt").write_text("the root goes on\n")
    git(repo, "add", "--", "other.txt")
    git(repo, "commit", "-qm", "other")
    first = land.land_branch(cfg, repo, actor, "topic", apply=True, cleanup=False)
    assert first["applied"], first
    (linked / "service.py").write_text("value = 1  # two\n")
    git(linked, "add", "--", "service.py")
    git(linked, "commit", "-qm", "two")
    # The writer checks everything the branch ever changed, as every build asks for.
    row = _run(linked, "one.py", "service.py")
    report = land.land_branch(cfg, repo, actor, "topic", run_tests=True)
    assert report["verdict"] == "READY", report["reasons"]
    assert report["receipt"]["receipt_id"] == row["receipt_id"]
    # Shown is only what comes in.
    assert report["changed_files"] == ["service.py"] and report["ahead"] == 1


LOOP = "def read(db, rows):\n    for row in rows:\n        db.execute(row)\n"


@pytest.mark.parametrize("more", [False, True], ids=["nothing else", "and more"])
def test_what_a_source_takes_back_is_judged_like_all_that_changes_on_the_root(
    repo: Path, more: bool
) -> None:
    from harness_core import land

    cfg, actor = paths.resolve(), radar.current_actor()
    linked = repo.parent / "task"
    (repo / "reader.py").write_text(LOOP)
    git(repo, "add", "--", "reader.py")
    git(repo, "commit", "-qm", "reader")
    git(repo, "worktree", "add", "-qb", "topic", str(linked))
    (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (linked / "service.py").write_text("value = 1  # one\n")
    (linked / "reader.py").write_text("def read(db, rows):\n    db.execute(rows)\n")
    git(linked, "commit", "-qm", "one", "--", "service.py", "reader.py")
    (repo / "other.txt").write_text("the root goes on\n")
    git(repo, "add", "--", "other.txt")
    git(repo, "commit", "-qm", "other")
    first = land.land_branch(cfg, repo, actor, "topic", apply=True, cleanup=False)
    assert first["applied"], first
    # Now the source is what it was at its fork, and the root is not.
    git(linked, "revert", "--no-edit", "HEAD")
    comes = ["reader.py", "service.py"]
    if more:
        (linked / "one.py").write_text("ONE = 1\n")
        git(linked, "add", "--", "one.py")
        git(linked, "commit", "-qm", "two")
        comes.insert(0, "one.py")
    found = land.land_branch(cfg, repo, actor, "topic")
    assert found["changed_files"] == comes and found["verdict"] == "BLOCKED", found
    assert {row["path"] for row in found["sensor_findings"]} == {"reader.py"}
    assert "as they would stand on the root" in " ".join(found["reasons"])

    (linked / "reader.py").write_text("def read(db, rows):\n    return rows\n")
    git(linked, "commit", "-qm", "fixed", "--", "reader.py")
    if more:
        # A receipt of a part of it is none.
        _run(linked, "service.py")
    tip = git(linked, "rev-parse", "HEAD").decode().strip()
    tip = git(linked, "rev-parse", "HEAD").decode().strip()
    git(repo, "worktree", "remove", "--force", str(linked))
    asked = land.land_branch(cfg, repo, actor, "topic", run_tests=True, apply=True)
    assert asked["verdict"] == "BLOCKED" and not asked["applied"], asked
    assert f"covering {len(comes)} changed file(s)" in " ".join(asked["reasons"])

    git(repo, "worktree", "add", "-q", str(linked), "topic")
    (linked / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    row = _run(linked, *comes)
    # What was landed before is known by its commit, whatever the source is called.
    for source in ("topic", tip):
        report = land.land_branch(cfg, repo, actor, source, run_tests=True)
        assert report["verdict"] == "READY", report["reasons"]
        assert report["receipt"]["receipt_id"] == row["receipt_id"]


def test_plain_container_policy_overrides_member_replacing_f33(repo: Path) -> None:
    from harness_core import proof_plan

    root = repo.parent
    (root / "t3.json").write_text("{}")
    (root / ".harness.toml").write_text("[verify]\n")
    required = '[verify.mappings]\n"service.py"=["other.py"]\n'
    _commit_settings(repo, required)
    # The unversioned parent selects only the neighbouring test.
    row = _run(repo)
    assert row["proof_plan"]["scope"] == "tree"
    assert row["steps"][-1]["command"][-2:] == ["--", "test_service.py"]
    assert _reason(repo, row) == ""
    chosen = proof_plan.approved_settings(repo, [repo])[repo]
    assert chosen.owner == root and chosen.policy is None and not chosen.issue
    submitted = work.start_work(
        paths.resolve(),
        repo,
        radar.Actor("writer", "codex", True),
        title="Member",
        raw_files=["service.py"],
        offline=True,
    )
    handin = work.submit_work(
        paths.resolve(),
        repo,
        radar.Actor("writer", "codex", True),
        work_id=submitted["item"]["id"],
        strict=True,
        publish_comment=False,
    )
    assert handin["ok"]


def test_missing_parent_settings_have_precedence_over_the_live_member(
    repo: Path,
) -> None:
    from harness_core import proof_plan

    member = repo / "member"
    _init(member)
    _commit_settings(member, "[verify]\n")
    _commit_settings(
        repo, '[verify.mappings]\n"member/service.py"=["member/other.py"]\n'
    ).unlink()
    row = _run(member)
    assert row["proof_plan"]["settings_issue"] == "different"
    chosen = proof_plan.approved_settings(member, [member])[member]
    assert chosen.owner == repo and chosen.policy
    assert chosen.policy.mappings == {"service.py": ("other.py",)}


def test_policy_is_pinned_to_the_landing_line_and_missing_line_is_unknown(
    repo: Path,
) -> None:
    from harness_core import proof_plan

    _commit_settings(repo, '[verify.mappings]\n"service.py"=["other.py"]\n')
    approved = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "update-ref", "refs/remotes/origin/main", approved)
    git(repo, "switch", "-qc", "parked")
    path = _commit_settings(repo, "[verify]\n")
    found = proof_plan.approved_settings(repo, [repo])[repo]
    assert found.revision == approved and found.policy
    assert found.policy.mappings == {"service.py": ("other.py",)}
    path.write_text('[parity]\nline = "origin/absent"\n')
    assert proof_plan.approved_settings(repo, [repo])[repo].revision == approved
    git(repo, "commit", "-qm", "select absent line", "--", path.name)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert proof_plan.approved_settings(repo, [repo])[repo].issue == "unknown"


def test_invalid_git_ancestor_names_the_folder_to_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import proof_plan

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".git").mkdir()
    group = tmp_path / "group"
    group.mkdir()
    (group / ".harness.toml").write_text("[verify]\n")
    found = proof_plan.approved_settings(group, [group])[group]
    assert found.issue == "unknown"
    note = proof_plan.explain(
        proof_plan.LOCAL,
        {"proof_plan": {"settings_issue": found.issue, "paths": [".harness.toml"]}},
    )
    assert ".git" in note and "settings folder" in note


def test_new_line_requirement_invalidates_a_warm_hit(repo: Path) -> None:
    from harness_core import proof_plan

    path = _commit_settings(repo, "[verify]\n")
    task = repo.parent / "task"
    _linked_checkout(repo, task)
    row = _run(task)
    _commit_settings(repo, '[verify.mappings]\n"service.py"=["other.py"]\n')
    path.write_text("[verify]\n")
    assert _reason(task, row) == proof_plan.POLICY_DIRTY
    assert (
        receipts.receipt_refusal(task, row, require_tests=True)
        == proof_plan.POLICY_DIRTY
    )
    replay = verify.verify_changed(
        paths.resolve(), task, radar.current_actor(), ["service.py"], whole_tree=True
    )
    assert replay["ok"] and not replay["cached"]
    assert replay["verification_proof"]["grade"] == "surroundings"
    assert "other.py" in replay["verification_proof"]["message"]


@pytest.mark.parametrize("change", ["add", "drop", "runner", "unrelated"])
def test_branch_may_add_checks_but_not_omit_the_lines_tests(
    repo: Path, change: str
) -> None:
    from harness_core import land, proof_plan

    required = '[verify.mappings]\n"service.py"=["other.py"]\n'
    path = _commit_settings(
        repo, required if change in ("drop", "runner") else "[verify]\n"
    )
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "feature")
    path.write_text(
        {
            "add": required,
            "drop": "[verify]\n",
            "runner": required
            + '[verify.commands."."]\npytest=[".venv/bin/python", "-m", "pytest", "-q"]\n',
            "unrelated": '[verify.mappings]\n"elsewhere.py"=["other.py"]\n',
        }[change]
    )
    (repo / "service.py").write_text("value = 1  # branch\n")
    git(repo, "commit", "-qm", "branch policy", "--", path.name, "service.py")
    row = _run(repo, "service.py", path.name)
    if change in ("add", "unrelated"):
        assert row["proof_plan"]["scope"] == "tree"
        assert _reason(repo, row) == ""
        git(repo, "switch", "-q", "main")
        assert _reason(repo, row) == ""
        preview = land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            "feature",
            into_ref="main",
            run_tests=True,
        )
        assert preview["verdict"] == "READY", preview["reasons"]
        assert preview["receipt"]["receipt_id"] == row["receipt_id"]
    else:
        assert row["proof_plan"]["scope"] == "local"
        note = proof_plan.recorded(row, ["service.py"])
        assert (
            note and ("other.py" if change == "drop" else "pytest") in note["message"]
        )
        assert "committed settings" in note["message"]
        git(repo, "switch", "-q", "main")
        assert _reason(repo, row) == "test_plan_changed"
        preview = land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            "feature",
            into_ref="main",
            run_tests=True,
        )
        assert preview["verdict"] == "BLOCKED" and not preview["applied"]


def test_unversioned_digest_rejects_a_real_change_but_ignores_spelling(
    repo: Path,
) -> None:
    settings = repo / ".harness.toml"
    with (repo / ".git/info/exclude").open("a") as out:
        out.write(".harness.toml\n")
    settings.write_text(
        '[verify.mappings]\n"service.py"=["other.py","test_service.py"]\n'
    )
    row = _run(repo)
    settings.write_text(
        '# different spelling\n[parity]\ndisplay_limit=9\n[verify.mappings]\n"service.py"=["test_service.py","other.py"]\n'
    )
    assert _reason(repo, row) == ""
    # The adjacent test would be selected anyway. A plan-only check misses
    # the policy change because the resulting set of executed files is equal.
    settings.write_text('[verify.mappings]\n"service.py"=["other.py"]\n')
    assert _reason(repo, row) == "test_plan_changed"


_REQUIRES_OTHER = '[verify.mappings]\n"service.py" = ["other.py"]\n'


def _approved_root(repo: Path, *, settings: str = _REQUIRES_OTHER) -> Path:
    (repo / "other.py").write_text("def test_other():\n    assert False\n")
    git(repo, "add", "--", "other.py")
    path = _commit_settings(repo, settings)
    git(repo, "remote", "add", "origin", str(repo.parent / "unused"))
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return path


def _narrowed_branch(repo: Path, change: str) -> None:
    path = _approved_root(repo)
    git(repo, "switch", "-qc", "feature")
    path.write_text(
        '[parity]\nline = "origin/feature"\n' if change == "override" else "[verify]\n"
    )
    (repo / "service.py").write_text("value = 1  # branch\n")
    git(repo, "commit", "-qm", "narrow settings", "--", path.name, "service.py")
    git(repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
    if change == "pushed":
        git(repo, "branch", "--set-upstream-to=origin/feature", "feature")


@pytest.mark.parametrize("change", ["pushed", "override"])
def test_a_branch_cannot_select_its_own_policy(repo: Path, change: str) -> None:
    from harness_core import proof_plan

    _narrowed_branch(repo, change)
    row = _run(repo, "service.py", ".harness.toml")
    assert row["proof_plan"]["scope"] == "local"
    assert "other.py" in row["proof_plan"]["settings_gap"]
    chosen = proof_plan.approved_settings(repo, [repo])[repo]
    assert chosen.revision == git(repo, "rev-parse", "origin/main").decode().strip()


def test_remote_default_and_its_committed_override(repo: Path) -> None:
    from harness_core import proof_plan

    path = _approved_root(repo, settings='[parity]\nline="origin/release"\n')
    git(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    git(repo, "branch", "--set-upstream-to=origin/trunk", "main")
    _commit_settings(repo, _REQUIRES_OTHER)
    git(repo, "update-ref", "refs/remotes/origin/release", "HEAD")
    path.write_text('[parity]\nline="origin/ignored"\n')
    choice = proof_plan.approved_settings(repo, [repo])[repo]
    assert choice.revision == git(repo, "rev-parse", "origin/release").decode().strip()
    assert choice.policy and choice.policy.mappings == {"service.py": ("other.py",)}


def _gap_case(repo: Path, case: str) -> tuple[Path, list[str]]:
    if case in ("pushed", "override"):
        _narrowed_branch(repo, case)
        return repo, [".harness.toml", "service.py"]
    path = _approved_root(repo)
    checkout = repo.parent / "task"
    _linked_checkout(repo, checkout)
    path.write_text("[verify]\n")
    return checkout, ["service.py"]


def _check_gaps_at_gate(repo: Path, source: Path, files: list[str], gate: str) -> None:
    from harness_core import land, proof_plan

    cfg, actor = paths.resolve(), radar.current_actor()
    if gate == "verify":
        row = _run(source, *files)
        assert "other.py" in row["proof_plan"]["settings_gap"]
        assert _reason(source, row) == proof_plan.POLICY_DIRTY
        return
    if gate == "land":
        _run(source, *files)
        if source == repo:
            git(repo, "switch", "-q", "main")
        original = git(repo, "rev-parse", "HEAD")
        sources = ["feature"] if source == repo else [str(source), "feature"]
        for name in sources:
            result = land.land_branch(
                cfg,
                repo,
                actor,
                name,
                into_ref="main",
                run_tests=True,
                apply=True,
                cleanup=False,
            )
            assert result["verdict"] == "BLOCKED" and not result["applied"], result[
                "reasons"
            ]
            assert git(repo, "rev-parse", "HEAD") == original
            assert "other.py" in str(result["reasons"])
        return
    wid = work.start_work(
        cfg, source, actor, title="Proof", raw_files=files, offline=True
    )["item"]["id"]
    if gate == "submit":
        submitted = work.submit_work(
            cfg, source, actor, work_id=wid, strict=True, publish_comment=False
        )
        assert not submitted["ok"] and not submitted["comment_posted"]
        assert "other.py" in str(submitted["land_check"]["actionable_failures"])
        return
    assert gate == "close"
    work.define_contract(
        cfg,
        source,
        actor,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}],
    )
    with pytest.raises(work.LocalRefusal) as refused:
        work.verify_work(cfg, source, actor, work_id=wid, use_cache=False)
    assert refused.value.code == "verification_proof_failed"
    assert refused.value.detail["reason"] == proof_plan.POLICY_DIRTY
    closed = work.done_work(
        cfg, source, actor, work_id=wid, release_resources=False, on_screen=True
    )
    assert not closed["ok"]


@pytest.mark.parametrize("case", ["pushed", "override", "recorded"])
@pytest.mark.parametrize("gate", ["verify", "submit", "close", "land"])
def test_missing_line_test_is_never_proof(
    repo: Path, monkeypatch: pytest.MonkeyPatch, case: str, gate: str
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    source, files = _gap_case(repo, case)
    _check_gaps_at_gate(repo, source, files, gate)


@pytest.mark.parametrize("gate", ["verify", "submit", "close", "land"])
def test_a_local_receipt_must_still_meet_new_requirements(
    repo: Path, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    from harness_core import land, proof_plan

    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    cfg, actor = paths.resolve(), radar.current_actor()
    path = _approved_root(repo, settings="[verify]\n")
    task = repo.parent / "task"
    _linked_checkout(repo, task)
    note = task / "notes.txt"
    note.touch()
    files = ["service.py"]

    def check():
        return verify.verify_changed(cfg, task, actor, files, whole_tree=gate == "land")

    first = check()
    assert first["ok"] and first["verification_proof"]["grade"] == "surroundings"
    assert check()["cached"]
    wid = ""
    if gate in ("submit", "close"):
        wid = work.start_work(
            cfg, task, actor, title="Local", raw_files=files, offline=True
        )["item"]["id"]
    if gate == "close":
        note.unlink()
        work.define_contract(
            cfg,
            task,
            actor,
            work_id=wid,
            criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}],
        )
        work.record_proof_attempt(
            cfg,
            task,
            actor,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="receipt",
            evidence_ref=first["receipt_id"],
        )
    _commit_settings(repo, _REQUIRES_OTHER)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    path.write_text("[verify]\n")
    if gate == "verify":
        again = check()
        assert not again["cached"] and again["receipt_id"] != first["receipt_id"]
        assert "other.py" in again["verification_proof"]["message"]
    elif gate == "submit":
        submitted = work.submit_work(
            cfg, task, actor, work_id=wid, strict=True, publish_comment=False
        )
        assert not submitted["ok"] and "other.py" in str(
            submitted["land_check"]["actionable_failures"]
        )
    elif gate == "land":
        before = git(repo, "rev-parse", "HEAD")
        result = land.land_branch(
            cfg,
            repo,
            actor,
            str(task),
            into_ref="main",
            run_tests=True,
            apply=True,
            cleanup=False,
        )
        assert result["verdict"] == "BLOCKED" and not result["applied"]
        assert "other.py" in str(result["reasons"])
        assert git(repo, "rev-parse", "HEAD") == before
    else:
        closed = work.done_work(
            cfg, task, actor, work_id=wid, release_resources=False, on_screen=True
        )
        assert not closed["ok"]
        assert (
            closed["decision"]["verification_proof"]["AC-1"]["code"]
            == proof_plan.POLICY_DIRTY
        )


def test_missing_remote_default_explains_how_to_resolve_it(repo: Path) -> None:
    from harness_core import proof_plan

    source = repo.parent / "upstream"
    _init(source)
    git(source, "branch", "-M", "trunk")
    _commit_settings(source, _REQUIRES_OTHER)
    git(repo, "remote", "add", "origin", str(source))
    git(repo, "-c", "remote.origin.followRemoteHEAD=never", "fetch", "-q", "origin")
    assert not git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", missing=True)
    row = _run(repo)
    message = proof_plan.recorded(row, ["service.py"])
    assert message and message["grade"] == "surroundings"
    remedy = "git remote set-head origin --auto"
    assert remedy in message["message"]
    assert remedy in proof_plan.explain(_reason(repo, row), row)
    git(repo, *remedy.split()[1:])
    chosen = proof_plan.approved_settings(repo, [repo])[repo]
    assert chosen.policy and chosen.policy.mappings == {"service.py": ("other.py",)}
    assert chosen.revision == git(source, "rev-parse", "HEAD").decode().strip()


def test_committed_rename_names_the_approving_line_and_both_landings(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    cfg, actor = paths.resolve(), radar.current_actor()
    path = _approved_root(repo)
    git(repo, "switch", "-qc", "feature")
    git(repo, "mv", "other.py", "replacement.py")
    path.write_text(_REQUIRES_OTHER.replace("other.py", "replacement.py"))
    (repo / "replacement.py").write_text("def test_new():\n    pass\n")
    (repo / "service.py").write_text("value = 1  # change\n")
    git(repo, "add", "--", path.name, "replacement.py", "service.py")
    git(repo, "commit", "-qm", "rename mapped test")
    assert git(repo, "status", "--porcelain") == b""
    wid = work.start_work(
        cfg, repo, actor, title="Rename", raw_files=["service.py"], offline=True
    )["item"]["id"]
    submitted = work.submit_work(
        cfg, repo, actor, work_id=wid, strict=True, publish_comment=False
    )
    assert not submitted["ok"]
    (failure,) = submitted["land_check"]["actionable_failures"]
    assert "origin/main" in failure["message"] and "other.py" in failure["message"]
    assert (
        "first land" in failure["message"].lower()
        and "then" in failure["message"].lower()
    )
    assert "uncommitted" not in str(failure)
    work.define_contract(
        cfg,
        repo,
        actor,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}],
    )
    with pytest.raises(work.LocalRefusal) as refused:
        work.verify_work(cfg, repo, actor, work_id=wid, use_cache=False)
    assert "origin/main" in refused.value.said and "other.py" in refused.value.said
    assert "uncommitted" not in refused.value.said


@pytest.mark.parametrize("command", ["implicit", "default", "exclude"])
def test_first_policy_on_a_branch_cannot_exclude_a_test(
    repo: Path, command: str
) -> None:
    from harness_core import proof_plan

    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "feature")
    declared = "[verify]\n"
    if command != "implicit":
        argv = [".venv/bin/python", "-m", "pytest"]
        if command == "exclude":
            argv.append("--deselect=test_service.py::test_broken")
            with (repo / "test_service.py").open("a") as out:
                out.write("\n\ndef test_broken():\n    assert False\n")
            git(repo, "add", "--", "test_service.py")
        declared = '[verify.commands."."]\npytest = ' + json.dumps(argv) + "\n"
    _commit_settings(repo, declared)
    row = _run(repo)
    note = proof_plan.recorded(row, ["service.py"])
    assert note
    if command == "exclude":
        assert note["grade"] == "surroundings"
        assert "origin/main" in note["message"] and "pytest" in note["message"]
        assert _reason(repo, row) == proof_plan.POLICY_DIRTY
    else:
        assert note["grade"] == "exact_tree"
        assert _reason(repo, row) == ""


def test_unbound_local_hit_expires_when_the_line_requires_another_test(
    repo: Path,
) -> None:
    cfg, actor = paths.resolve(), radar.current_actor()
    path = _approved_root(repo, settings="[verify]\n")
    task = repo.parent / "task"
    _linked_checkout(repo, task)
    test = task / "test_service.py"
    test.write_text("# local edit\n" + test.read_text())

    def check():
        return verify.verify_changed(cfg, task, actor, ["service.py"])

    first = check()
    assert first["ok"] and not first["cached"]
    again = check()
    assert again["cached"] and again["receipt_id"] == first["receipt_id"]
    assert _reason(task, again["receipt"]) == "proof_inputs_unbound"
    assert receipts.receipt_refusal(task, again["receipt"], require_tests=True)
    _commit_settings(repo, _REQUIRES_OTHER)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    path.write_text("[verify]\n")
    changed = check()
    assert not changed["cached"] and changed["receipt_id"] != first["receipt_id"]
    assert "other.py" in changed["verification_proof"]["message"]
    assert not check()["cached"]


@pytest.mark.parametrize("remedy", ["commit", "move"])
def test_fresh_landing_cannot_use_an_ignored_test_input(
    repo: Path, remedy: str
) -> None:
    from harness_core import land

    task = repo.parent / "task"
    _linked_checkout(repo, task)
    with (repo / ".git/info/exclude").open("a") as out:
        out.write("conftest.py\n")
    loader = task / "conftest.py"
    loader.write_text("# local fixture\n")
    assert git(task, "status", "--porcelain") == b""

    def preview(*, tests: bool = True):
        return land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            str(task),
            into_ref="main",
            run_tests=tests,
        )

    result = preview()
    assert result["verification_proof"]["code"] == "proof_inputs_unbound"
    assert result["verdict"] == "BLOCKED", result["reasons"]
    message = result["verification_proof"]["message"]
    assert message in result["reasons"] and "conftest.py" in message
    assert "git add -f -- conftest.py" in message and "out of the checkout" in message
    assert preview(tests=False)["verdict"] == "READY"
    if remedy == "commit":
        git(task, "add", "-f", "--", loader.name)
        git(task, "commit", "-qm", "Include the fixture", "--", loader.name)
    else:
        loader.rename(repo.parent / loader.name)
    retried = preview()
    assert retried["verdict"] == "READY", retried["reasons"]
    assert retried["verification_proof"]["grade"] == "exact_tree"


def test_a_landing_whose_tests_were_compared_with_nothing_is_blocked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixture that Git ignores took part in the run. Only the comparison would show it."""
    from harness_core import git_version, land, parity

    task = repo.parent / "task"
    _linked_checkout(repo, task)
    with (repo / ".git/info/exclude").open("a") as out:
        out.write("conftest.py\n")
    (task / "conftest.py").write_text("# local fixture\n")
    read = parity.read

    def older(
        root: Path, *args: str, data: bytes = b"", missing: bool = False
    ) -> bytes:
        words = [arg.replace("%(objectmode)", "%(unknown)") for arg in args]
        return read(root, *words, data=data, missing=missing)

    def preview(*, run_tests: bool):
        return land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            str(task),
            into_ref="main",
            run_tests=run_tests,
        )

    with monkeypatch.context() as patch:
        patch.setattr(parity, "read", older)
        patch.setattr(git_version, "here", lambda: "2.50.1")
        result = preview(run_tests=True)
        assert result["verdict"] == "BLOCKED", result["reasons"]
        assert "has Git 2.50.1." in " ".join(result["reasons"])
        # Who asks for no tests lands as before.
        assert preview(run_tests=False)["verdict"] == "READY"
    # What was recorded then is not used again, so a Git that can read it finds the fixture.
    result = preview(run_tests=True)
    assert result["verdict"] == "BLOCKED"
    assert result["verification_proof"]["code"] == "proof_inputs_unbound"
    (task / "conftest.py").unlink()
    assert preview(run_tests=True)["verdict"] == "READY"


@pytest.mark.parametrize(
    ("cached", "filename"),
    [(False, "test_service.py"), (True, "test_service.py"), (True, "conftest.py")],
)
def test_strict_submission_needs_the_edited_test_among_its_files(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cached: bool,
    filename: str,
) -> None:
    import harness_cli

    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    cfg, actor = paths.resolve(), radar.current_actor()
    test = repo / filename
    if filename == "conftest.py":
        with (repo / ".git/info/exclude").open("a") as out:
            out.write("conftest.py\n")
        test.write_text("# ignored fixture\n")
        assert git(repo, "status", "--porcelain") == b""
    else:
        test.write_text("# local edit\n" + test.read_text())
    wid = work.start_work(
        cfg, repo, actor, title="Submit", raw_files=["service.py"], offline=True
    )["item"]["id"]
    args = [
        "work",
        "submit",
        wid,
        "--strict",
        "--workspace",
        str(repo),
        "--no-comment",
        "--files=service.py",
        "--json",
    ]
    if cached:
        assert verify.verify_changed(cfg, repo, actor, ["service.py"])["ok"]
    assert harness_cli.main(args) == 3
    blocked = json.loads(capsys.readouterr().out)
    assert not blocked["ok"] and not blocked["comment_posted"]
    checked = blocked["land_check"]
    if cached:
        assert checked["receipt"]["cached"]
    else:
        assert checked["receipt"] is None
    (failure,) = checked["actionable_failures"]
    assert failure["rule"] == "proof_inputs_unbound" and failure["path"] == test.name
    flag = f"--files={test.name}"
    assert flag in failure["fix"]
    assert "commit or revert" in failure["fix"]
    assert harness_cli.main([*args, flag]) == 0
    submitted = json.loads(capsys.readouterr().out)
    assert submitted["ok"]
    assert set(submitted["land_check"]["targets"]) == {"service.py", test.name}
    tree = submitted["land_check"]["receipt"]["tree_sha"]
    assert git(repo, "show", f"{tree}:{test.name}") == test.read_bytes()


@pytest.mark.parametrize("old_pass", [False, True])
def test_uncommitted_test_cannot_hide_a_required_test(
    repo: Path, monkeypatch: pytest.MonkeyPatch, old_pass: bool
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    cfg, actor = paths.resolve(), radar.current_actor()
    if old_pass:
        _approved_root(repo, settings="[verify]\n")
        source = repo.parent / "task"
        _linked_checkout(repo, source)
    else:
        _narrowed_branch(repo, "pushed")
        source = repo
    test = source / "test_service.py"
    test.write_text("# local edit\n" + test.read_text())
    files = ["service.py"]
    if old_pass:
        first = verify.verify_changed(cfg, source, actor, files)
        assert first["ok"] and first["receipt"]["proof_plan"]["scope"] == "unbound"
        _commit_settings(repo, _REQUIRES_OTHER)
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (repo / ".harness.toml").write_text("[verify]\n")
        fresh = verify.verify_changed(cfg, source, actor, files)
        assert not fresh["cached"] and fresh["receipt_id"] != first["receipt_id"]
    wid = work.start_work(
        cfg, source, actor, title="Submit", raw_files=files, offline=True
    )["item"]["id"]
    submitted = work.submit_work(
        cfg, source, actor, work_id=wid, strict=True, publish_comment=False
    )
    assert not submitted["ok"] and not submitted["comment_posted"]
    assert "other.py" in str(submitted["land_check"]["actionable_failures"])


def test_the_sole_remote_default_can_have_a_nonstandard_name(repo: Path) -> None:
    from harness_core import proof_plan

    git(repo, "remote", "add", "upstream", str(repo.parent / "unused"))
    git(repo, "update-ref", "refs/remotes/upstream/develop", "HEAD")
    git(
        repo,
        "symbolic-ref",
        "refs/remotes/upstream/HEAD",
        "refs/remotes/upstream/develop",
    )
    git(repo, "switch", "-qc", "feature")
    _commit_settings(repo, "[verify]\n")
    git(repo, "update-ref", "refs/remotes/upstream/feature", "HEAD")
    git(repo, "branch", "--set-upstream-to=upstream/feature", "feature")
    chosen = proof_plan.approved_settings(repo, [repo])[repo]
    assert chosen.line == "upstream/develop" and not chosen.issue
    assert (
        chosen.revision == git(repo, "rev-parse", "upstream/develop").decode().strip()
    )


@pytest.mark.parametrize("layout", ["fork", "local", "redirect"])
def test_a_branch_cannot_replace_the_policy_approval_source(
    repo: Path, layout: str
) -> None:
    from harness_core import proof_plan

    if layout == "redirect":
        git(repo, "update-ref", "refs/remotes/origin/release", "HEAD")
        path = _approved_root(
            repo, settings=_REQUIRES_OTHER + '[parity]\nline="origin/release"\n'
        )
    elif layout == "local":
        path = _commit_settings(repo, _REQUIRES_OTHER)
    else:
        path = _approved_root(repo)
    trusted = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "switch", "-qc", "feature")
    path.write_text("[verify]\n")
    git(repo, "commit", "-qm", "weaker", "--", path.name)
    if layout == "fork":
        git(repo, "remote", "add", "fork", str(repo.parent / "fork"))
        git(repo, "update-ref", "refs/remotes/fork/main", "HEAD")
        git(repo, "symbolic-ref", "refs/remotes/fork/HEAD", "refs/remotes/fork/main")
        git(repo, "branch", "--set-upstream-to=fork/main", "feature")
    approved = proof_plan.approved_settings(repo, [repo])[repo]
    assert approved.revision == trusted
    assert approved.policy and approved.policy.mappings == {"service.py": ("other.py",)}


def test_an_upstream_of_main_precedes_qa_but_qa_remains_a_fallback(repo: Path) -> None:
    from harness_core import proof_plan

    _approved_root(repo)
    git(repo, "update-ref", "refs/remotes/origin/qa", "HEAD^")
    assert proof_plan.approved_settings(repo, [repo])[repo].line == "origin/qa"
    git(repo, "branch", "--set-upstream-to=origin/main", "main")
    choice = proof_plan.approved_settings(repo, [repo])[repo]
    assert choice.line == "origin/main" and choice.policy
    assert choice.policy.mappings == {"service.py": ("other.py",)}


def test_missing_settings_directory_object_is_not_an_absent_policy(repo: Path) -> None:
    from harness_core import proof_plan

    group = repo / "member [group]"
    group.mkdir()
    member = group / "api"
    _init(member)
    (group / "t3.json").write_text("{}")
    (group / ".harness.toml").write_text("[verify]\n")
    missing = b"1" * len(git(repo, "rev-parse", "HEAD").strip())
    tree = git(
        repo,
        "mktree",
        "--missing",
        data=b"040000 tree " + missing + b"\tmember [group]\n",
    )
    commit = git(
        repo, "commit-tree", tree.decode().strip(), "-p", "HEAD", "-m", "incomplete"
    )
    git(repo, "update-ref", "refs/heads/main", commit.decode().strip())
    assert proof_plan.approved_settings(member, [member])[member].issue == "unknown"
