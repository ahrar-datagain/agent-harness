"""Review decisions must refer to the caller, assignment and evidence actually reviewed."""

import hashlib
import json
import shlex
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import consult, leak, paths, radar, receipts, work
from harness_core.errors import HarnessError

WRITER = radar.Actor("writer", "antigravity", True)
# The writer's host serves two vendors. Only a recognised model says which one wrote.
WRITER_MODEL = "gemini-test-1"
REVIEWER = radar.Actor("reviewer", "codex", True)
FP = receipts.TreeFingerprint("repo", "a" * 40, "paths", "files", "policy", {})


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


def _capture(
    cfg: paths.HarnessPaths,
    ws: Path,
    kind: str,
    *,
    fp: receipts.TreeFingerprint = FP,
    author: radar.Actor = WRITER,
    work_id: str = "",
    generation: int = 0,
) -> dict[str, Any]:
    # A two-pixel-square RGB screenshot. Exercise the real on-disk verification.
    png = ws / "shot.png"
    png.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000002000000020802000000fdd49a73"
            "0000000b49444154789c6360400600000e0001a99173b10000000049454e44ae426082"
        )
    )
    shot = {
        "path": str(png),
        "sha256": hashlib.sha256(png.read_bytes()).hexdigest(),
        "kind": "fold",
        "viewport": "2x2",
    }
    step = {"route": "/", "ok": True, "screenshots": [shot]}
    with pytest.MonkeyPatch.context() as declared:
        # A capture saves its author's declared model. Other authors declare none.
        if author.provider == WRITER.provider:
            declared.setenv("HARNESS_AUTHOR_MODEL", WRITER_MODEL)
        if kind == "visual":
            return receipts.save_visual_receipt(
                cfg,
                ws,
                author,
                fingerprint=fp,
                base_url="",
                routes=["/"],
                captures=[step],
                ok=True,
            )
        started = receipts.save_walkthrough_receipt(
            cfg,
            ws,
            author,
            fingerprint=fp,
            base_url="",
            routes=["/"],
            work_id=work_id,
            contract_gen=generation,
        )
    return receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=started["walkthrough_id"],
        steps=[step],
        observations=[],
        assertions=[{"id": "total", "ok": True}],
        ok=True,
    )


def test_unrelated_caller_cannot_nominate_reviewer() -> None:
    assert not receipts.is_independent_reviewer_actor(
        author_provider=WRITER.provider,
        author_thread=WRITER.thread_id,
        reviewer_provider=REVIEWER.provider,
        reviewer_thread=REVIEWER.thread_id,
        caller_thread="unrelated",
        reviewer_run_id="claimed",
    )


def test_author_override_cannot_create_an_independent_assignment(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    with pytest.raises(HarnessError) as err:
        receipts.create_review_dispatch(
            cfg,
            tmp_path,
            REVIEWER,
            repo=FP.repo,
            tree_sha=FP.tree_sha,
            author_provider=WRITER.provider,
            author_model=WRITER_MODEL,
            target_provider=REVIEWER.provider,
            target_model="model-a",
            manifest_sha=receipts.review_manifest_sha(FP),
        )
    assert err.value.code == "self_review_rejected"


def test_unassigned_notes_do_not_authenticate(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    note = receipts.save_review_receipt(
        cfg,
        tmp_path,
        REVIEWER,
        fingerprint=FP,
        author_provider=WRITER.provider,
        reviewer_provider=REVIEWER.provider,
        author_thread=WRITER.thread_id,
    )
    assert not note["authenticated"]


def test_advisory_walkthrough_cannot_count_as_independent(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    rec = _capture(cfg, tmp_path, "evaluate")
    note = receipts.record_walkthrough_review(
        cfg,
        tmp_path,
        walkthrough_id=rec["walkthrough_id"],
        verdict="pass",
        reviewer_provider=REVIEWER.provider,
        reviewer_thread=REVIEWER.thread_id,
        caller_thread=REVIEWER.thread_id,
        require_independent=False,
    )
    assert not note["cross_provider"]
    approved, reasons = receipts.lookup_fresh_walkthrough_receipt(
        cfg,
        tmp_path,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        require_evaluator=True,
    )
    assert approved is None and any("evaluator" in r for r in reasons)


@pytest.mark.parametrize("kind", ["review", "visual", "evaluate"])
def test_dispatch_cannot_be_substituted_or_replayed(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    kind: str,
) -> None:
    rec = _capture(cfg, tmp_path, kind) if kind != "review" else {}
    assignment = receipts.create_review_dispatch(
        cfg,
        tmp_path,
        WRITER,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        kind=kind,
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        target_provider=REVIEWER.provider,
        target_model="model-a",
        work_id=rec.get("work_id", ""),
        contract_gen=rec.get("contract_gen", 0),
        receipt_id=rec.get("walkthrough_id") or rec.get("visual_id", ""),
        manifest_sha=rec.get("manifest_sha", receipts.review_manifest_sha(FP)),
    )
    did = assignment["dispatch_id"]

    def finish(model: str, actor: radar.Actor = REVIEWER) -> dict[str, Any]:
        params: dict[str, Any] = dict(
            reviewer_provider=REVIEWER.provider,
            reviewer_model=model,
            reviewer_thread=REVIEWER.thread_id,
            dispatch_id=did,
            reviewer_run_id="run-race",
            require_independent=True,
            verdict="pass",
        )
        if kind == "review":
            return receipts.save_review_receipt(
                cfg,
                tmp_path,
                actor,
                fingerprint=FP,
                author_provider=WRITER.provider,
                **params,
            )
        params.update(caller_thread=actor.thread_id, caller_provider=actor.provider)
        if kind == "visual":
            return receipts.record_visual_review(
                cfg,
                tmp_path,
                visual_id=rec["visual_id"],
                **params,
            )
        return receipts.record_walkthrough_review(
            cfg,
            tmp_path,
            walkthrough_id=rec["walkthrough_id"],
            **params,
        )

    with pytest.raises(HarnessError) as wrong:
        finish("model-b")
    assert wrong.value.code == "review_dispatch_mismatch"
    with pytest.raises(HarnessError):
        finish("model-a", replace(REVIEWER, thread_id="other"))
    with pytest.raises(HarnessError):
        finish("model-a", replace(REVIEWER, provider="claude"))
    pending = receipts.get_review_dispatch(cfg, tmp_path, did)
    assert pending and pending["state"] == "dispatched"

    def race(_: int) -> str:
        try:
            assert finish("model-a")["cross_provider"]
        except HarnessError as exc:
            return exc.code
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(race, (1, 2))) == [
            "accepted",
            "review_dispatch_already_used",
        ]


@pytest.mark.parametrize("kind", ["review", "visual", "evaluate"])
@pytest.mark.usefixtures("review_catalog")
def test_consult_command_round_trip(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    targets = ["shared module.py"]
    (ws / targets[0]).write_text("value = 1\n")
    fp = receipts.compute_tree_fingerprint(ws, targets)
    if kind != "review":
        _capture(cfg, ws, kind, fp=fp, work_id="", generation=0)
    packet = consult.build_consult_packet(
        cfg,
        ws,
        WRITER,
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        raw_paths=targets,
        mode="evaluate" if kind == "evaluate" else "review",
        force_visual=kind == "visual",
        include_visual=kind != "evaluate",
    )
    assert packet["ok"] and packet["dispatch_id"]
    assert packet["dispatch"]["kind"] == kind
    assert packet["delegate_task"]["task"] == packet["brief"]
    cmd = shlex.split(packet["brief"].splitlines()[-1].strip("`"))
    assert cmd.pop(0) == "harness"
    cmd[cmd.index("RESULT")] = "pass"
    cmd[cmd.index("RUN_ID")] = "run-round-trip"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", REVIEWER.thread_id)
    monkeypatch.setenv("CODEX_THREAD_ID", REVIEWER.thread_id)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    assert harness_cli.main([*cmd, "--workspace", str(ws), "--json"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["dispatch_id"] == packet["dispatch_id"]
    assert saved["reviewer_thread"] == REVIEWER.thread_id
    assert saved["author_provider"] == WRITER.provider
    assert saved["cross_provider"] is True
    if kind == "review":
        assert saved["authenticated"]
        return
    if kind == "visual":
        result, reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            require_cross_provider=True,
        )
    else:
        assert saved["walkthrough_id"] == packet["walkthrough_receipt_id"]
        result, reasons = receipts.lookup_fresh_walkthrough_receipt(
            cfg,
            ws,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            require_evaluator=True,
        )
    assert result and not reasons


@pytest.mark.usefixtures("review_catalog")
def test_suppressed_brief_has_no_dispatch(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "file.py").write_text("a = 1\n")
    deny = tmp_path / "deny.txt"
    deny.write_text("ExcludedWord\n")
    packet = consult.build_consult_packet(
        cfg,
        ws,
        WRITER,
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        raw_paths=["file.py"],
        context="Look up ExcludedWord",
        ruleset=leak.Ruleset.local(leak.Denylist.load(deny)),
    )
    assert (
        not packet["ok"]
        and not packet["dispatch_id"]
        and not packet["delegate_task"]["task"]
    )
    with receipts.open_db(cfg, ws) as conn:
        assert (
            conn is None
            or conn.execute("SELECT COUNT(*) FROM review_dispatches").fetchone()[0] == 0
        )


@pytest.mark.usefixtures("review_catalog")
def test_stale_walkthrough_cannot_enter_evaluator_brief(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    rec = _capture(cfg, tmp_path, "evaluate", work_id="", generation=0)
    (tmp_path / "source.py").write_text("value = 2\n")
    with pytest.raises(HarnessError) as err:
        consult.build_consult_packet(
            cfg,
            tmp_path,
            WRITER,
            mode="evaluate",
            raw_paths=["source.py"],
            author_provider=WRITER.provider,
            author_model=WRITER_MODEL,
            walkthrough_receipt_id=rec["walkthrough_id"],
        )
    assert err.value.code == "walkthrough_scope_mismatch"


def test_walkthrough_assignment_is_scoped_even_for_identical_artifacts(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _capture(cfg, tmp_path, "evaluate")
    current = _capture(cfg, tmp_path, "evaluate")
    assert first["manifest_sha"] == current["manifest_sha"]
    assignment = receipts.create_review_dispatch(
        cfg,
        tmp_path,
        WRITER,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        kind="evaluate",
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        target_provider=REVIEWER.provider,
        target_model="model-a",
        work_id="",
        contract_gen=0,
        receipt_id=current["walkthrough_id"],
        manifest_sha=current["manifest_sha"],
    )
    did = assignment["dispatch_id"]

    def finish(receipt_id: str) -> None:
        receipts.record_walkthrough_review(
            cfg,
            tmp_path,
            walkthrough_id=receipt_id,
            reviewer_run_id="run-scope",
            verdict="pass",
            dispatch_id=did,
            caller_thread=REVIEWER.thread_id,
            caller_provider=REVIEWER.provider,
            reviewer_provider=REVIEWER.provider,
            reviewer_model="model-a",
        )

    with pytest.raises(HarnessError) as err:
        finish(first["walkthrough_id"])
    assert err.value.code == "review_dispatch_mismatch"

    verify = receipts.verify_walkthrough_artifacts_on_disk

    def verify_without_writer_lock(rec: dict[str, Any]) -> tuple[bool, list[str]]:
        db = sqlite3.connect(receipts.db_path(cfg, tmp_path), timeout=0)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
        finally:
            db.close()
        return verify(rec)

    monkeypatch.setattr(
        receipts, "verify_walkthrough_artifacts_on_disk", verify_without_writer_lock
    )
    finish(current["walkthrough_id"])
    with receipts.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET contract_gen=3 WHERE dispatch_id=?", (did,)
        )
    approved, reasons = receipts.lookup_fresh_walkthrough_receipt(
        cfg,
        tmp_path,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        require_evaluator=True,
    )
    assert approved is None and any("evaluator" in r for r in reasons)


def test_code_dispatch_cannot_change_paths_or_cross_capture_kinds(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    visual = _capture(cfg, tmp_path, "visual")
    dispatch = receipts.create_review_dispatch(
        cfg,
        tmp_path,
        WRITER,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        target_provider=REVIEWER.provider,
        target_model="model-a",
        manifest_sha=receipts.review_manifest_sha(FP),
    )
    did = dispatch["dispatch_id"]
    with pytest.raises(HarnessError) as changed:
        receipts.save_review_receipt(
            cfg,
            tmp_path,
            REVIEWER,
            fingerprint=replace(FP, targets_hash="other"),
            dispatch_id=did,
            author_provider=WRITER.provider,
            reviewer_provider=REVIEWER.provider,
            reviewer_model="model-a",
        )
    assert changed.value.code == "review_dispatch_mismatch"
    with pytest.raises(HarnessError) as wrong_kind:
        receipts.record_visual_review(
            cfg,
            tmp_path,
            visual_id=visual["visual_id"],
            dispatch_id=did,
            verdict="pass",
            reviewer_provider=REVIEWER.provider,
            reviewer_model="model-a",
            caller_thread=REVIEWER.thread_id,
            caller_provider=REVIEWER.provider,
        )
    assert wrong_kind.value.code == "review_dispatch_mismatch"
    pending = receipts.get_review_dispatch(cfg, tmp_path, did)
    assert pending and pending["state"] == "dispatched"


@pytest.mark.parametrize("issuer", [WRITER, replace(WRITER, thread_id="lead")])
@pytest.mark.usefixtures("review_catalog")
def test_evaluator_issuance_and_run(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    issuer: radar.Actor,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    fp = receipts.compute_tree_fingerprint(ws, ["app.py"])
    rec = _capture(cfg, ws, "evaluate", fp=fp, work_id="", generation=0)
    packet = consult.build_consult_packet(
        cfg,
        ws,
        issuer,
        mode="evaluate",
        author_provider=issuer.provider,
        raw_paths=["app.py"],
        walkthrough_receipt_id=rec["walkthrough_id"],
    )
    assert packet["ok"] and packet["dispatch_id"]
    assignment = packet["dispatch"]

    def record(run: str, verdict: str = "pass") -> dict[str, Any]:
        return receipts.record_walkthrough_review(
            cfg,
            ws,
            walkthrough_id=rec["walkthrough_id"],
            verdict=verdict,
            reviewer_provider=assignment["target_provider"],
            reviewer_model=assignment["target_model"],
            reviewer_thread=REVIEWER.thread_id,
            caller_thread=REVIEWER.thread_id,
            caller_provider=REVIEWER.provider,
            reviewer_run_id=run,
            dispatch_id=packet["dispatch_id"],
        )

    for run in ("", " ", "RUN_ID", WRITER.thread_id, issuer.thread_id):
        for verdict in ("pass", "fail"):
            with pytest.raises(HarnessError) as err:
                record(run, verdict)
            assert err.value.code in {
                "reviewer_run_id_required",
                "reviewer_run_id_invalid",
            }
    assert (
        assignment["author_thread"] == WRITER.thread_id
        and assignment["issuer_thread"] == issuer.thread_id
    )
    result = record("run-123")
    assert result["evaluator_identity_source"] == "self_declared"
    with pytest.raises(HarnessError) as replay:
        record("other")
    assert replay.value.code == "review_dispatch_already_used"


@pytest.mark.usefixtures("review_catalog")
@pytest.mark.parametrize("git", [False, True], ids=["a_folder", "a_repository"])
def test_an_evaluation_is_asked_for_with_the_items_own_paths_and_without(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: bool
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.toml").write_text("value=1")
    if git:
        who = ("-c", "user.name=t", "-c", "user.email=t@example.test")
        for args in (
            ("init", "-q", "-b", "main"),
            ("add", "--", "app.toml"),
            (*who, "commit", "-qm", "base"),
        ):
            subprocess.run(["git", "-C", str(ws), *args], check=True, timeout=60)
        # The picture of the walkthrough is no file of the work.
        (ws / ".git/info/exclude").write_text("shot.png\n")
    lead = radar.Actor("lead", "claude", True)
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    files = ["app.toml"]
    wid = work.start_work(
        cfg, ws, WRITER, title="Example", offline=True, raw_files=files
    )["item"]["id"]
    criteria = [{"text": "Run checks", "proof_class": "test"}]
    work.define_contract(cfg, ws, WRITER, work_id=wid, criteria=criteria)
    fp = receipts.compute_tree_fingerprint(ws, files)
    rec = _capture(cfg, ws, "evaluate", fp=fp, work_id=wid, generation=1, author=lead)

    def asked(**named: Any) -> str:
        packet = consult.build_consult_packet(
            cfg,
            ws,
            lead,
            mode="evaluate",
            author_provider=lead.provider,
            work_id=wid,
            prefer_provider=WRITER.provider,
            **named,
        )
        assert packet["targets"] == files
        return str(packet["walkthrough_receipt_id"])

    walked = rec["walkthrough_id"]
    for named in ({}, {"walkthrough_receipt_id": walked}):
        assert asked(**named) == asked(raw_paths=files, **named) == walked
    # What it saw is another state by now, in a folder like in a repository.
    (ws / "app.toml").write_text("value=2")
    for typed in ({}, {"raw_paths": files}):
        with pytest.raises(HarnessError, match="walkthrough_scope_mismatch"):
            asked(walkthrough_receipt_id=walked, **typed)


@pytest.mark.usefixtures("review_catalog")
def test_original_writer_cannot_approve_lead_capture(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.toml").write_text("value=1")
    creator = radar.Actor("owner", "codex", True)
    lead = radar.Actor("lead", "claude", True)
    monkeypatch.setenv("T3CODE_THREAD_ID", "owner")
    monkeypatch.setenv("CODEX_THREAD_ID", "owner-native")
    monkeypatch.delenv("HARNESS_AUTHOR_MODEL", raising=False)
    wid = work.start_work(
        cfg, ws, creator, title="Example", offline=True, raw_files=["app.toml"]
    )["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        creator,
        work_id=wid,
        criteria=[{"text": "Run checks", "proof_class": "test"}],
    )
    work.verify_work(cfg, ws, creator, work_id=wid)
    fp = receipts.compute_tree_fingerprint(ws, ["app.toml"])
    rec = _capture(cfg, ws, "evaluate", fp=fp, work_id=wid, generation=1, author=lead)
    packet = consult.build_consult_packet(
        cfg,
        ws,
        lead,
        mode="evaluate",
        author_provider=lead.provider,
        raw_paths=["app.toml"],
        work_id=wid,
        walkthrough_receipt_id=rec["walkthrough_id"],
        prefer_provider=creator.provider,
    )
    assignment = packet["dispatch"]
    assert assignment["target_provider"] not in {"codex", "claudeAgent"}
    assert not packet["selection"]["alternates"]
    with pytest.raises(HarnessError, match="self_review_rejected"):
        receipts.create_review_dispatch(
            cfg,
            ws,
            lead,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            kind="evaluate",
            author_provider=lead.provider,
            target_provider="codex",
            target_model="gpt",
            work_id=wid,
            contract_gen=1,
            receipt_id=rec["walkthrough_id"],
            manifest_sha=rec["manifest_sha"],
        )

    def record(thread: str, run: str) -> dict[str, Any]:
        return receipts.record_walkthrough_review(
            cfg,
            ws,
            walkthrough_id=rec["walkthrough_id"],
            verdict="pass",
            reviewer_provider=assignment["target_provider"],
            reviewer_model=assignment["target_model"],
            reviewer_thread=thread,
            caller_thread=thread,
            caller_provider=assignment["target_provider"],
            reviewer_run_id=run,
            dispatch_id=packet["dispatch_id"],
        )

    with pytest.raises(HarnessError, match="self_review_rejected"):
        record("owner-native", "run")
    with pytest.raises(HarnessError, match="reviewer_run_id_invalid"):
        record("evaluator", "owner-native")
    approved = record("evaluator", "run")
    assert receipts.is_authenticated_capture_pass(cfg, ws, approved)
    assert (
        work.get_contract_spec(cfg, ws, creator, work_id=wid)[
            "evaluator_identity_source"
        ]
        == "self_declared"
    )
    work.define_contract(
        cfg,
        ws,
        radar.Actor("evaluator", "antigravity", True),
        work_id=wid,
        allow_cross_thread=True,
        criteria=[{"code": "AC-2", "text": "Added later", "proof_class": "test"}],
    )
    assert not receipts.is_authenticated_capture_pass(cfg, ws, approved)


@pytest.fixture
def aliased_actor(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> radar.Actor:
    # The session running the tests must not become a third party's shared ID.
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    monkeypatch.setenv("CODEX_SESSION_ID", "session")
    return radar.current_actor()


@pytest.mark.parametrize("role", ["owner", "contract"])
@pytest.mark.parametrize("action", ["waive", "weaken"])
def test_alias_cannot_approve_own_work(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    role: str,
    action: str,
) -> None:
    owner = replace(aliased_actor, thread_id="native") if role == "owner" else WRITER
    author = (
        replace(aliased_actor, thread_id="session") if role == "contract" else WRITER
    )
    wid = work.start_work(cfg, tmp_path, owner, title="Example", offline=True)["item"][
        "id"
    ]
    criterion = {"code": "AC-1", "text": "Verify the result", "proof_class": "test"}
    work.define_contract(
        cfg,
        tmp_path,
        author,
        work_id=wid,
        criteria=[criterion],
        allow_cross_thread=True,
    )
    if action == "waive":
        with pytest.raises(HarnessError, match="self_waiver_rejected"):
            work.grant_waiver(
                cfg,
                tmp_path,
                aliased_actor,
                work_id=wid,
                criterion_code="AC-1",
                reason="Exception",
            )
    else:
        with pytest.raises(HarnessError, match="contract_weakening_rejected"):
            work.define_contract(
                cfg,
                tmp_path,
                aliased_actor,
                work_id=wid,
                criteria=[{**criterion, "required": False}],
                allow_cross_thread=True,
            )
    spec = work.get_contract_spec(cfg, tmp_path, aliased_actor, work_id=wid)
    assert (
        spec["generation"] == 1 and spec["criteria"][0]["derived_status"] == "pending"
    )


def test_alias_review_requires_the_actual_caller(aliased_actor: radar.Actor) -> None:
    def independent(author: str, reviewer: str, caller: str) -> bool:
        return receipts.is_independent_reviewer_actor(
            author_provider="claude",
            author_thread=author,
            reviewer_provider=aliased_actor.provider,
            reviewer_thread=reviewer,
            caller_thread=caller,
        )

    assert not independent("native", "host", "host")
    assert not independent("host", "session", "session")
    assert not independent("native", "session", "")
    assert independent("another", "session", "host")
    assert not independent("another", "outsider", "host")


@pytest.mark.usefixtures("aliased_actor", "review_catalog")
def test_alias_visual_dispatch_preserves_original_author(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("value = 1")
    targets = ["app.py"]
    fp = receipts.compute_tree_fingerprint(ws, targets)
    rec = _capture(
        cfg, ws, "visual", fp=fp, author=replace(aliased_actor, thread_id="native")
    )
    packet = consult.build_consult_packet(
        cfg,
        ws,
        aliased_actor,
        author_provider=aliased_actor.provider,
        raw_paths=targets,
        visual_receipt_id=rec["visual_id"],
        force_visual=True,
    )
    assert packet["dispatch_id"]
    assignment = packet["dispatch"]
    assert (
        assignment["author_thread"] == "native"
        and assignment["issuer_thread"] == "host"
    )
    provider = assignment["target_provider"]
    monkeypatch.setenv("T3CODE_THREAD_ID", "independent")
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("CODEX_SESSION_ID")
    saved = receipts.record_visual_review(
        cfg,
        ws,
        visual_id=rec["visual_id"],
        verdict="pass",
        reviewer_provider=provider,
        reviewer_model=assignment["target_model"],
        caller_thread="independent",
        caller_provider=provider,
        reviewer_run_id="run-independent",
        dispatch_id=packet["dispatch_id"],
        require_independent=True,
    )
    assert receipts.is_authenticated_capture_pass(cfg, ws, saved)


def test_stored_issuer_alias_cannot_consume_assignment(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch = receipts.create_review_dispatch(
        cfg,
        tmp_path,
        aliased_actor,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        manifest_sha=receipts.review_manifest_sha(FP),
        author_provider=aliased_actor.provider,
        target_provider="claude",
        target_model="claude",
    )
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("CODEX_SESSION_ID")
    with pytest.raises(HarnessError, match="self_review_rejected"):
        receipts.save_review_receipt(
            cfg,
            tmp_path,
            radar.Actor("session", "claude", False),
            fingerprint=FP,
            author_provider="codex",
            reviewer_provider="claude",
            reviewer_model="claude",
            dispatch_id=dispatch["dispatch_id"],
        )


# One independence check for every kind of verdict (review round 1: B-04, B-07, B-14, B-18).


def _assign(
    cfg: paths.HarnessPaths,
    ws: Path,
    kind: str,
    rec: dict[str, Any],
    *,
    issuer: radar.Actor = WRITER,
    target: str = REVIEWER.provider,
    model: str = "model-a",
    fp: receipts.TreeFingerprint = FP,
) -> dict[str, Any]:
    return receipts.create_review_dispatch(
        cfg,
        ws,
        issuer,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        kind=kind,
        author_provider=issuer.provider,
        author_model=WRITER_MODEL if issuer.provider == WRITER.provider else "",
        target_provider=target,
        target_model=model,
        work_id=rec.get("work_id", ""),
        contract_gen=rec.get("contract_gen", 0),
        receipt_id=rec.get("walkthrough_id") or rec.get("visual_id", ""),
        manifest_sha=rec.get("manifest_sha", receipts.review_manifest_sha(fp)),
    )


def _verdict(
    cfg: paths.HarnessPaths,
    ws: Path,
    kind: str,
    rec: dict[str, Any],
    dispatch_id: str,
    *,
    run: str = "run-1",
    reviewer: radar.Actor = REVIEWER,
    model: str = "model-a",
    fp: receipts.TreeFingerprint = FP,
) -> dict[str, Any]:
    common: dict[str, Any] = dict(
        reviewer_provider=reviewer.provider,
        reviewer_model=model,
        reviewer_thread=reviewer.thread_id,
        dispatch_id=dispatch_id,
        reviewer_run_id=run,
        require_independent=True,
        verdict="pass",
    )
    if kind == "review":
        return receipts.save_review_receipt(
            cfg, ws, reviewer, fingerprint=fp, author_provider="", **common
        )
    common.update(caller_thread=reviewer.thread_id, caller_provider=reviewer.provider)
    if kind == "visual":
        return receipts.record_visual_review(
            cfg, ws, visual_id=rec["visual_id"], **common
        )
    return receipts.record_walkthrough_review(
        cfg, ws, walkthrough_id=rec["walkthrough_id"], **common
    )


@pytest.mark.parametrize("kind", ["review", "visual", "evaluate"])
def test_every_kind_of_verdict_needs_a_run_of_its_own(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    kind: str,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _capture(cfg, tmp_path, kind) if kind != "review" else {}
    did = _assign(cfg, tmp_path, kind, rec)["dispatch_id"]
    # The reviewer is present under two ids. Neither is a run.
    monkeypatch.setenv("T3CODE_THREAD_ID", REVIEWER.thread_id)
    monkeypatch.setenv("CODEX_THREAD_ID", "reviewer-native")
    for run in ("", " ", "RUN_ID", REVIEWER.thread_id, "reviewer-native", "writer"):
        with pytest.raises(HarnessError) as err:
            _verdict(cfg, tmp_path, kind, rec, did, run=run)
        assert err.value.code in {
            "reviewer_run_id_required",
            "reviewer_run_id_invalid",
        }, (kind, run)
    pending = receipts.get_review_dispatch(cfg, tmp_path, did)
    assert pending and pending["state"] == "dispatched"
    _verdict(cfg, tmp_path, kind, rec, did)
    done = receipts.get_review_dispatch(cfg, tmp_path, did)
    assert done and done["evaluator_identity_source"] == "self_declared"


def test_a_visual_capture_takes_one_verdict(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    rec = _capture(cfg, tmp_path, "visual")
    first = _assign(cfg, tmp_path, "visual", rec)["dispatch_id"]
    second = _assign(cfg, tmp_path, "visual", rec)["dispatch_id"]
    saved = _verdict(cfg, tmp_path, "visual", rec, first)
    with pytest.raises(HarnessError) as replaced:
        _verdict(
            cfg,
            tmp_path,
            "visual",
            rec,
            second,
            run="run-2",
            reviewer=replace(REVIEWER, thread_id="second-reviewer"),
        )
    assert replaced.value.code == "review_dispatch_already_used"
    with pytest.raises(HarnessError) as reissued:
        _assign(cfg, tmp_path, "visual", rec)
    assert reissued.value.code == "review_dispatch_mismatch"
    current = receipts.latest_visual_receipt(cfg, tmp_path, visual_id=rec["visual_id"])
    assert current and current["dispatch_id"] == first == saved["dispatch_id"]
    assert current["reviewer_thread"] == REVIEWER.thread_id


@pytest.mark.parametrize("kind", ["review", "visual"])
def test_a_verdict_recorded_before_the_checks_existed_does_not_count(
    cfg: paths.HarnessPaths, tmp_path: Path, kind: str
) -> None:
    rec = _capture(cfg, tmp_path, kind) if kind != "review" else {}
    did = _assign(cfg, tmp_path, kind, rec)["dispatch_id"]
    saved = _verdict(cfg, tmp_path, kind, rec, did)

    def counts() -> tuple[bool, str]:
        if kind == "review":
            row = receipts.latest_review_receipt(
                cfg, tmp_path, repo=FP.repo, tree_sha=FP.tree_sha
            )
            assert row
            return row["authenticated"] and row["cross_provider"], row[
                "independence_problem"
            ]
        found, reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            tmp_path,
            repo=FP.repo,
            tree_sha=FP.tree_sha,
            require_review=True,
            require_cross_provider=True,
        )
        return found is not None, " ".join(reasons)

    assert counts() == (True, "")
    assert kind == "review" or receipts.is_authenticated_capture_pass(
        cfg, tmp_path, saved
    )
    # What a build without these checks left behind: no run, no recorded source.
    with receipts.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET evaluator_identity_source='' WHERE dispatch_id=?",
            (did,),
        )
    ok, why = counts()
    assert not ok and "verdict_recorded_before_independence_checks" in why
    assert kind == "review" or not receipts.is_authenticated_capture_pass(
        cfg, tmp_path, saved
    )


# The catalog comes second: isolation clears the variable that points at it.
@pytest.mark.usefixtures("isolated_agent_environment", "review_catalog")
def test_a_dispatcher_is_excluded_by_its_ids_and_not_by_its_family(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    fp = receipts.compute_tree_fingerprint(ws, ["app.py"])
    writer = radar.Actor("writer-codex", "codex", True)
    lead = radar.Actor("lead", "claude", True)
    rec = _capture(cfg, ws, "evaluate", fp=fp, author=writer)
    packet = consult.build_consult_packet(
        cfg,
        ws,
        lead,
        mode="evaluate",
        author_provider=lead.provider,
        raw_paths=["app.py"],
        walkthrough_receipt_id=rec["walkthrough_id"],
        prefer_provider="claudeAgent",
    )
    assignment = packet["dispatch"]
    # Another thread of the lead's own vendor may evaluate work it did not produce.
    assert assignment["target_provider"] == "claudeAgent"
    assert assignment["issuer_thread"] == "lead"
    assert assignment["author_thread"] == "writer-codex"

    def record(thread: str) -> dict[str, Any]:
        return receipts.record_walkthrough_review(
            cfg,
            ws,
            walkthrough_id=rec["walkthrough_id"],
            verdict="pass",
            reviewer_provider=assignment["target_provider"],
            reviewer_model=assignment["target_model"],
            reviewer_thread=thread,
            caller_thread=thread,
            caller_provider="claude",
            reviewer_run_id="run-eval",
            dispatch_id=packet["dispatch_id"],
        )

    with pytest.raises(HarnessError, match="self_review_rejected"):
        record("lead")
    assert receipts.is_authenticated_capture_pass(cfg, ws, record("evaluator"))
    # The writer's own vendor stays excluded, whoever dispatches.
    again = _capture(cfg, ws, "evaluate", fp=fp, author=writer)
    with pytest.raises(HarnessError, match="self_review_rejected"):
        _assign(cfg, ws, "evaluate", again, issuer=lead, target="codex", fp=fp)


def test_an_item_does_not_use_a_visual_verdict_given_by_its_own_producer(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    owner = radar.Actor("owner", "codex", True)
    lead = radar.Actor("lead", "claude", True)
    wid = work.start_work(
        cfg, ws, owner, title="Screen", offline=True, raw_files=["app.py"]
    )["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        owner,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Looks right", "proof_class": "visual"}],
    )
    # Outside a repository the item's live tree is not the path fingerprint's tree.
    repo, tree, _ = receipts.workspace_live_repo_trees(ws, ["app.py"])
    fp = replace(
        receipts.compute_tree_fingerprint(ws, ["app.py"]), repo=repo, tree_sha=tree
    )

    def reviewed(by: radar.Actor, target: str, model: str) -> list[str]:
        rec = _capture(cfg, ws, "visual", fp=fp, author=lead)
        did = _assign(
            cfg, ws, "visual", rec, issuer=lead, target=target, model=model, fp=fp
        )
        _verdict(
            cfg, ws, "visual", rec, did["dispatch_id"], reviewer=by, model=model, fp=fp
        )
        work.record_proof_attempt(
            cfg,
            ws,
            owner,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="visual",
            evidence_ref=rec["visual_id"],
            ok=True,
        )
        decision = work.evaluate_completion_decision(
            cfg, ws, owner, work_id=wid, require_evaluator=True
        )
        return [r for r in decision["reasons"] if r.startswith("AC-1")]

    # The owner wrote the change. Its pass on the lead's screenshots is not independent.
    assert any("independent review" in r for r in reviewed(owner, "codex", "model-a"))
    outsider = radar.Actor("outsider", "antigravity", True)
    assert not reviewed(outsider, "antigravity", "gemini-test-1")


def test_whoever_attaches_evidence_is_recorded_as_a_producer(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    owner = radar.Actor("owner", "codex", True)
    wid = work.start_work(cfg, tmp_path, owner, title="Item", offline=True)["item"][
        "id"
    ]
    work.define_contract(
        cfg,
        tmp_path,
        owner,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checked by hand", "proof_class": "manual"}],
    )
    work.record_proof_attempt(
        cfg,
        tmp_path,
        radar.Actor("helper", "claude", True),
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        note="looked at it",
        ok=True,
        allow_cross_thread=True,
    )
    threads = {r["thread_id"] for r in work.producer_history(cfg, tmp_path, wid, 1)}
    assert {"owner", "helper"} <= threads


def test_an_unknown_lineage_is_not_called_a_self_review(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    # Known and overlapping families are a self review.
    with pytest.raises(HarnessError) as overlap:
        _assign(cfg, tmp_path, "review", {}, target="gemini")
    assert overlap.value.code == "self_review_rejected"
    # A reviewer whose family cannot be told is a different refusal, with a next step.
    with pytest.raises(HarnessError) as unknown:
        _assign(cfg, tmp_path, "review", {}, target="acpRegistry_github_copilot")
    assert unknown.value.code == "lineage_unknown"
    assert unknown.value.detail["hint"] == receipts.VERDICT_NEXT_STEP["lineage_unknown"]
    # The same when the author's family stops being known after the assignment.
    did = _assign(cfg, tmp_path, "review", {})["dispatch_id"]
    with receipts.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET author_provider='acpRegistry_github_copilot' WHERE dispatch_id=?",
            (did,),
        )
    with pytest.raises(HarnessError) as recorded:
        _verdict(cfg, tmp_path, "review", {}, did)
    assert recorded.value.code in {"lineage_unknown", "self_review_rejected"}


@pytest.mark.parametrize("kind", ["review", "visual", "evaluate"])
def test_an_assignment_without_a_recorded_issuer_asks_for_a_new_one(
    cfg: paths.HarnessPaths, tmp_path: Path, kind: str
) -> None:
    rec = _capture(cfg, tmp_path, kind) if kind != "review" else {}
    did = _assign(cfg, tmp_path, kind, rec)["dispatch_id"]
    # What the installed build leaves when it issues and this build records.
    with receipts.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET issuer_thread='', issuer_provider='', issuer_ids_json='[]' WHERE dispatch_id=?",
            (did,),
        )
    with pytest.raises(HarnessError) as err:
        _verdict(cfg, tmp_path, kind, rec, did)
    assert err.value.code == "review_dispatch_outdated"
    assert err.value.detail["hint"] == "issue_a_new_dispatch_with_this_build"
    pending = receipts.get_review_dispatch(cfg, tmp_path, did)
    assert pending and pending["state"] == "dispatched"


def test_the_landing_path_says_why_a_code_review_does_not_count(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "module.py").write_text("value = 1\n")
    fp = receipts.compute_tree_fingerprint(ws, ["module.py"])
    did = _assign(cfg, ws, "review", {}, fp=fp)["dispatch_id"]
    _verdict(cfg, ws, "review", {}, did, fp=fp)
    assert not radar.land_check(cfg, ws, WRITER, ["module.py"])[
        "same_provider_review_warning"
    ]
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET evaluator_identity_source='' WHERE dispatch_id=?",
            (did,),
        )
    line = radar.land_check(cfg, ws, WRITER, ["module.py"])[
        "same_provider_review_warning"
    ]
    assert "recorded before independence checks" in line
    assert "request a new review" in line and "same provider" not in line


_CRITERION = {"code": "AC-1", "text": "Verify the result", "proof_class": "test"}
_REFUSAL = {"waive": "self_waiver_rejected", "weaken": "contract_weakening_rejected"}
_WHO_MAY_APPROVE = {
    "approver": "a_thread_that_has_not_worked_on_this_item_in_any_role",
    "qualifies": "a_reviewer_or_evaluator_that_only_judged_it_or_another_lead",
}


def _approval_item(
    cfg: paths.HarnessPaths, ws: Path, role: str, party: radar.Actor
) -> str:
    owner = party if role == "owner" else WRITER
    author = party if role == "contract" else WRITER
    wid = work.start_work(cfg, ws, owner, title="Example", offline=True)["item"]["id"]
    work.define_contract(
        cfg, ws, author, work_id=wid, criteria=[_CRITERION], allow_cross_thread=True
    )
    return wid


def _approve(
    cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, wid: str, action: str
) -> dict[str, Any]:
    if action == "waive":
        return work.grant_waiver(
            cfg,
            ws,
            actor,
            work_id=wid,
            criterion_code="AC-1",
            reason="Exception",
            approved_by=actor.thread_id,
        )
    return work.define_contract(
        cfg,
        ws,
        actor,
        work_id=wid,
        criteria=[{**_CRITERION, "required": False}],
        replace=True,
        allow_cross_thread=True,
    )


@pytest.mark.parametrize("role", ["owner", "contract"])
@pytest.mark.parametrize("action", ["waive", "weaken"])
def test_a_party_is_every_id_recorded_for_it_on_the_item(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    role: str,
    action: str,
) -> None:
    # Opened from a shell that had the host's ID and the provider's own: the host's is stored.
    assert aliased_actor.thread_id == "host"
    wid = _approval_item(cfg, tmp_path, role, aliased_actor)
    # The same author, later, in a shell that has only the provider's own ID.
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.delenv("CODEX_SESSION_ID")
    alone = radar.current_actor()
    assert radar.actor_ids(alone) == {"native"}
    with pytest.raises(HarnessError) as refused:
        _approve(cfg, tmp_path, alone, wid, action)
    assert refused.value.code == _REFUSAL[action]
    # The refusal names the role, says it may be an earlier one, and who may approve.
    assert refused.value.detail["caller_was"] == "recorded_on_this_item"
    assert refused.value.detail["caller_roles"] == role
    assert _WHO_MAY_APPROVE.items() <= refused.value.detail.items()
    # At the command a person reads the sentence and a script reads the tokens.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    command = ["work", "waive", wid, "--ac", "AC-1", "--reason", "Exception"]
    if action == "weaken":
        command = ["work", "spec", wid, "--ac", "AC-1|test|Verify the result"]
        command += ["--optional", "--replace", "--allow-cross-thread"]
    command += ["--workspace", str(tmp_path)]
    assert harness_cli.main(command) == 1
    said = capsys.readouterr().out
    assert f"code={_REFUSAL[action]}" in said
    assert f"caller_roles={role}" in said
    assert said.strip().endswith(work.approver_remedy(refused.value))
    if action == "weaken":
        # The command says which criterion the change would weaken, and how.
        assert "weakening=criterion_removed_or_made_optional" in said
        assert "criterion=AC-1" in said
        assert (
            "Required criterion AC-1: this change removes it or makes it optional."
            in said
        )
    assert f"now or earlier, under one of its IDs, as: {role}." in said
    assert "a thread that has not worked on this item in any role" in said
    assert harness_cli.main([*command, "--json"]) == 1
    told = json.loads(capsys.readouterr().out)
    assert told["code"] == _REFUSAL[action] and not told["ok"]
    assert told["caller_roles"] == role
    assert _WHO_MAY_APPROVE.items() <= told.items()
    if action == "weaken":
        assert told["weakening"] == "criterion_removed_or_made_optional"
        assert told["criterion"] == "AC-1"
    assert told["hint"] == work.approver_remedy(refused.value)
    stored = radar.Actor("host", "codex", True) if role == "owner" else WRITER
    spec = work.get_contract_spec(cfg, tmp_path, stored, work_id=wid)
    assert (
        spec["generation"] == 1 and spec["criteria"][0]["derived_status"] == "pending"
    )
    # A thread that has not worked on the item approves, as before.
    assert _approve(cfg, tmp_path, radar.Actor("lead", "claude", True), wid, action)


def test_whoever_once_wrote_the_contract_is_refused_later_and_told_who_may_approve(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None
) -> None:
    owner = radar.Actor("owner", "codex", True)
    lead = radar.Actor("lead", "claude", True)
    wid = _approval_item(cfg, tmp_path, "owner", owner)
    # The lead approves a weaker contract. It is now an author of generation 2.
    assert _approve(cfg, tmp_path, lead, wid, "weaken")["generation"] == 2
    # The owner writes generation 3 and weakens nothing.
    later = {"code": "AC-2", "text": "Check the totals", "proof_class": "test"}
    work.define_contract(cfg, tmp_path, owner, work_id=wid, criteria=[later])
    for action in ("waive", "weaken"):
        with pytest.raises(HarnessError) as refused:
            work.grant_waiver(
                cfg,
                tmp_path,
                lead,
                work_id=wid,
                criterion_code="AC-2",
                reason="Exception",
            ) if action == "waive" else work.define_contract(
                cfg,
                tmp_path,
                lead,
                work_id=wid,
                criteria=[{**later, "required": False}],
                allow_cross_thread=True,
            )
        assert refused.value.code == _REFUSAL[action]
        told = {"caller_roles": "contract", **_WHO_MAY_APPROVE}
        assert told.items() <= refused.value.detail.items()
        assert "now or earlier, under one of its IDs, as: contract." in (
            work.approver_remedy(refused.value)
        )
    # A thread that has not worked on the item always qualifies.
    fresh = radar.Actor("fresh-reviewer", "antigravity", True)
    assert work.grant_waiver(
        cfg, tmp_path, fresh, work_id=wid, criterion_code="AC-2", reason="Exception"
    )


@pytest.mark.parametrize("rows", ["kept", "none"])
@pytest.mark.parametrize("action", ["waive", "weaken"])
def test_an_item_from_an_older_store_keeps_its_parties_and_its_approver(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    monkeypatch: pytest.MonkeyPatch,
    rows: str,
    action: str,
) -> None:
    wid = _approval_item(cfg, tmp_path, "owner", aliased_actor)
    # The producer table as an earlier build made it, with its rows or with none:
    # an item from before producer rows has only the stored owner and author threads.
    db = sqlite3.connect(work.db_path(cfg, tmp_path))
    try:
        db.executescript(
            """CREATE TABLE old(work_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                 provider TEXT NOT NULL, model TEXT NOT NULL, role TEXT NOT NULL,
                 PRIMARY KEY(work_id,thread_id,provider,model,role)) STRICT;
               INSERT INTO old SELECT work_id,thread_id,provider,model,role FROM work_producers;
               DROP TABLE work_producers;
               ALTER TABLE old RENAME TO work_producers;"""
        )
        if rows == "none":
            db.execute("DELETE FROM work_producers")
            db.commit()
    finally:
        db.close()
    # With its rows the owner's second ID is known. Without them only the stored thread is.
    monkeypatch.delenv("CODEX_SESSION_ID")
    monkeypatch.delenv("CODEX_THREAD_ID" if rows == "none" else "T3CODE_THREAD_ID")
    again = radar.current_actor()
    assert radar.actor_ids(again) == {"host" if rows == "none" else "native"}
    with pytest.raises(HarnessError) as refused:
        _approve(cfg, tmp_path, again, wid, action)
    assert refused.value.code == _REFUSAL[action]
    assert refused.value.detail["caller_roles"] == "owner"
    # The approver the item was waiting for is recorded in no role: as before.
    assert _approve(cfg, tmp_path, radar.Actor("lead", "claude", True), wid, action)


def test_the_approver_check_reads_once_however_many_ids_are_recorded(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wid = _approval_item(cfg, tmp_path, "owner", radar.Actor("owner", "codex", True))
    lead = radar.Actor("lead", "claude", True)
    connect = sqlite3.connect

    def measure(ttl: int) -> tuple[int, list[str]]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            work.grant_waiver(
                cfg,
                tmp_path,
                lead,
                work_id=wid,
                criterion_code="AC-1",
                reason="Exception",
                ttl_seconds=ttl,
            )
        return len(opened), sorted(statements)

    one = measure(600)
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.executemany(
            "INSERT INTO work_producers(work_id,thread_id,provider,model,role) VALUES(?,?,?,?,?)",
            [(wid, f"alias-{i}", "codex", "", "prover") for i in range(1_000)],
        )
    assert measure(700) == one
    # Any of the thousand has a hand in the item, under whichever ID it comes back.
    with pytest.raises(HarnessError, match="self_waiver_rejected"):
        _approve(cfg, tmp_path, radar.Actor("alias-999", "codex", True), wid, "waive")
    with pytest.raises(HarnessError, match="work_caller_unidentified"):
        _approve(cfg, tmp_path, radar.Actor("", "codex", False), wid, "waive")


@pytest.mark.parametrize("action", ["waive", "weaken"])
@pytest.mark.parametrize(
    "typed, refused",
    [
        ("owner ", ""),
        ("\towner\n", ""),
        ("owner\u200b", "work_caller_unidentified"),
        ("own\u200ber", "work_caller_unidentified"),
        ("\ufeffowner", "work_caller_unidentified"),
    ],
    ids=["a_space", "a_tab_and_a_line", "unseen_after", "unseen_inside", "byte_order"],
)
def test_an_owner_is_the_owner_however_its_id_is_spelled(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    action: str,
    typed: str,
    refused: str,
) -> None:
    wid = _approval_item(cfg, tmp_path, "owner", radar.Actor("owner", "codex", True))

    def waivers() -> list[str]:
        with work.open_db(cfg, tmp_path) as db:
            assert db is not None
            return [r[0] for r in db.execute("SELECT approved_by FROM proof_waivers")]

    with pytest.raises(HarnessError) as said:
        _approve(cfg, tmp_path, radar.Actor(typed, "codex", True), wid, action)
    assert said.value.code == (refused or _REFUSAL[action])
    assert waivers() == []
    # A thread that has not worked on the item approves, and is recorded as it is read.
    padded = radar.Actor(" lead ", "claude", True)
    assert _approve(cfg, tmp_path, padded, wid, action)
    assert waivers() == (["lead"] if action == "waive" else [])


_TOTALS = {
    "code": "AC-1",
    "text": "Totals hold live",
    "proof_class": "api_calc",
    "invariant_id": "INV-1",
    "route": "/dashboard",
}
_DESIGN = {
    "code": "AC-2",
    "text": "Dashboard matches the design",
    "proof_class": "visual",
    "route": "/dashboard",
}
_FLOW = {"code": "AC-3", "text": "The flow works live", "proof_class": "walkthrough"}
_PARTITION = {
    "id": "INV-1",
    "kind": "partition",
    "label": "Totals partition",
    "unit": "INR",
    "route": "/dashboard",
    "total": "m.total",
    "parts": ["m.a", "m.b"],
}


@pytest.mark.parametrize(
    ("weakening", "change", "named", "said"),
    [
        (
            "criterion_removed_or_made_optional",
            {"criteria": [{**_FLOW, "required": False}]},
            {"criterion": "AC-3"},
            "Required criterion AC-3: this change removes it or makes it optional.",
        ),
        (
            "proof_class_weakened",
            {"criteria": [{**_FLOW, "proof_class": "manual"}]},
            {
                "criterion": "AC-3",
                "old_proof_class": "walkthrough",
                "new_proof_class": "manual",
            },
            "Required criterion AC-3: this change weakens or swaps its kind of proof"
            " (walkthrough to manual).",
        ),
        (
            "criterion_text_rewritten",
            {"criteria": [{**_FLOW, "text": "The flow mostly works"}]},
            {"criterion": "AC-3"},
            "Required criterion AC-3: this change rewrites its text.",
        ),
        (
            "criterion_invariant_changed",
            {"criteria": [{**_TOTALS, "invariant_id": ""}]},
            {"criterion": "AC-1", "invariant_id": "INV-1"},
            "Required criterion AC-1: this change drops or changes its invariant.",
        ),
        (
            "criterion_route_changed",
            {"criteria": [{**_DESIGN, "route": ""}]},
            {"criterion": "AC-2"},
            "Required criterion AC-2: this change drops or changes its route.",
        ),
        (
            "invariant_removed_or_changed",
            {"invariants": [{**_PARTITION, "parts": ["m.a"]}]},
            {"invariant_id": "INV-1"},
            "Invariant INV-1: this change removes or changes it.",
        ),
    ],
)
def test_a_refused_weakening_says_what_it_would_weaken_and_on_what(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    weakening: str,
    change: dict[str, Any],
    named: dict[str, str],
    said: str,
) -> None:
    owner = radar.Actor("owner", "codex", True)
    wid = work.start_work(cfg, tmp_path, owner, title="Example", offline=True)["item"][
        "id"
    ]
    work.define_contract(
        cfg,
        tmp_path,
        owner,
        work_id=wid,
        criteria=[_TOTALS, _DESIGN, _FLOW],
        invariants=[_PARTITION],
    )
    with pytest.raises(HarnessError) as refused:
        work.define_contract(cfg, tmp_path, owner, work_id=wid, **change)
    assert refused.value.code == "contract_weakening_rejected"
    # A script reads what was weakened and on what. Nothing in the refusal is lost or blanked.
    told = {"weakening": weakening, **named, "caller_roles": "contract.owner"}
    assert told.items() <= refused.value.detail.items()
    assert "redacted" not in str(refused.value)
    assert "redacted_keys" not in refused.value.detail
    # A person reads it as a sentence, followed by who may approve.
    sentence = work.approver_remedy(refused.value)
    assert sentence.startswith(said)
    assert "under one of its IDs, as: contract, owner." in sentence
    assert "a thread that has not worked on this item in any role" in sentence


def test_a_criterion_name_that_is_not_a_plain_token_is_left_out_of_the_sentence(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    owner = radar.Actor("owner", "codex", True)
    spaced = {"code": "LOGIN FLOW", "text": "Sign-in works", "proof_class": "test"}
    wid = work.start_work(cfg, tmp_path, owner, title="Example", offline=True)["item"][
        "id"
    ]
    work.define_contract(cfg, tmp_path, owner, work_id=wid, criteria=[spaced])
    with pytest.raises(HarnessError) as refused:
        work.define_contract(
            cfg, tmp_path, owner, work_id=wid, criteria=[{**spaced, "text": "Works"}]
        )
    # Error text carries tokens only, so this name is blanked there. The kind of
    # weakening still arrives, and the sentence does not repeat the blank.
    assert refused.value.detail["weakening"] == "criterion_text_rewritten"
    assert refused.value.detail["criterion"] == "redacted"
    assert work.approver_remedy(refused.value).startswith(
        "Required criterion: this change rewrites its text. This caller is recorded"
    )
    # The command prints the refusal as the error screened it: the blanked form, in
    # text and in JSON, and the name nowhere.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_THREAD_ID", owner.thread_id)
    command = ["work", "spec", wid, "--ac", "LOGIN FLOW|test|Works"]
    command += ["--workspace", str(tmp_path)]
    for extra in ([], ["--json"]):
        assert harness_cli.main([*command, *extra]) == 1
        printed = capsys.readouterr()
        assert "LOGIN" not in printed.out + printed.err
        assert "FLOW" not in printed.out + printed.err
        if extra:
            told = json.loads(printed.out)
            assert told["criterion"] == "redacted"
            assert told["weakening"] == "criterion_text_rewritten"
            assert told == {
                "ok": False,
                "code": "contract_weakening_rejected",
                **refused.value.detail,
                "hint": work.approver_remedy(refused.value),
            }
        else:
            assert "criterion=redacted" in printed.out
            assert "weakening=criterion_text_rewritten" in printed.out


def _lead_item(cfg: paths.HarnessPaths, ws: Path, lead: radar.Actor) -> str:
    """An item the lead opened: the lead is its owner and the author of its contract."""
    wid = work.start_work(cfg, ws, lead, title="Example", offline=True)["item"]["id"]
    work.define_contract(cfg, ws, lead, work_id=wid, criteria=[_CRITERION])
    return wid


@pytest.mark.parametrize("action", ["waive", "weaken"])
def test_whoever_proved_an_item_someone_else_opened_cannot_approve_for_it(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    action: str,
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    # The writer did the work and recorded a proof that failed. It is the item's prover.
    work.record_proof_attempt(
        cfg,
        tmp_path,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        candidate_sha="a" * 40,
        note="Totals do not match",
        ok=False,
        allow_cross_thread=True,
    )
    # It can neither waive its own failing proof nor replace the contract with a weaker one.
    with pytest.raises(HarnessError) as refused:
        _approve(cfg, tmp_path, WRITER, wid, action)
    assert refused.value.code == _REFUSAL[action]
    told = {
        "caller_was": "recorded_on_this_item",
        "caller_roles": "prover",
        **_WHO_MAY_APPROVE,
    }
    assert told.items() <= refused.value.detail.items()
    said = work.approver_remedy(refused.value)
    assert "under one of its IDs, as: prover." in said
    assert "a thread that has not worked on this item in any role" in said
    # Neither can the lead that opened it. A third thread must.
    with pytest.raises(HarnessError) as lead_refused:
        _approve(cfg, tmp_path, lead, wid, action)
    assert lead_refused.value.detail["caller_roles"] == "contract.owner"
    spec = work.get_contract_spec(cfg, tmp_path, lead, work_id=wid)
    assert spec["generation"] == 1 and spec["criteria"][0]["required"]
    assert _approve(
        cfg, tmp_path, radar.Actor("other-lead", "claude", True), wid, action
    )


@pytest.mark.parametrize(
    "role", ["verifier", "capture", "submitter", "a_role_added_later"]
)
def test_any_recorded_role_is_a_hand_in_the_item(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None, role: str
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    helper = radar.Actor("helper", "codex", True)
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "INSERT INTO work_producers(work_id,thread_id,provider,model,role) VALUES(?,?,?,?,?)",
            (wid, helper.thread_id, helper.provider, "", role),
        )
    for action in ("waive", "weaken"):
        with pytest.raises(HarnessError) as refused:
            _approve(cfg, tmp_path, helper, wid, action)
        assert refused.value.code == _REFUSAL[action]
        assert refused.value.detail["caller_roles"] == role
    # The same set is the one whose passes clear nothing for the item.
    assert helper.thread_id in work.item_hands(cfg, tmp_path, wid)


def test_a_role_added_later_is_refused_as_approver_and_its_pass_clears_nothing(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None
) -> None:
    # The approver check and the rule for the pass that clears a rejection read one set.
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    helper = radar.Actor("helper", "codex", True)
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute("UPDATE work_items SET files_json=? WHERE id=?", ('["app.py"]', wid))
    # A code review asks for changes on the item's tree. The helper, assigned to review
    # the same file for someone else, passes it later.
    receipts.save_review_receipt(
        cfg,
        tmp_path,
        REVIEWER,
        fingerprint=FP,
        author_provider=WRITER.provider,
        reviewer_provider=REVIEWER.provider,
        reviewer_model="model-a",
        reviewer_thread=REVIEWER.thread_id,
        verdict="changes_requested",
    )
    assignment = _assign(cfg, tmp_path, "review", {})
    _verdict(cfg, tmp_path, "review", {}, assignment["dispatch_id"], reviewer=helper)
    with receipts.open_db(cfg, tmp_path, write=True) as db:
        db.execute("UPDATE review_receipts SET targets_json=?", ('["app.py"]',))

    def standing() -> list[str]:
        decided = work.evaluate_completion_decision(
            cfg,
            tmp_path,
            lead,
            work_id=wid,
            subject=work.CloseSubject(FP.repo, FP.tree_sha),
        )
        return [r for r in decided["reasons"] if r.startswith("evaluation_rejected:")]

    # The helper has no hand in the item: its pass clears the rejection for it.
    assert not standing()
    # A later build records a kind of taking part that this one has no name for.
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "INSERT INTO work_producers(work_id,thread_id,provider,model,role) VALUES(?,?,?,?,?)",
            (wid, helper.thread_id, helper.provider, "", "a_role_added_later"),
        )
    # Without a code change the same pass clears nothing for the item ...
    assert len(standing()) == 1
    # ... and the helper cannot approve a waiver or a weaker contract for it.
    for action in ("waive", "weaken"):
        with pytest.raises(HarnessError) as refused:
            _approve(cfg, tmp_path, helper, wid, action)
        assert refused.value.code == _REFUSAL[action]
        assert refused.value.detail["caller_roles"] == "a_role_added_later"


def _decided(
    cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, wid: str
) -> dict[str, Any]:
    return work.evaluate_completion_decision(
        cfg,
        ws,
        actor,
        work_id=wid,
        subject=work.CloseSubject(FP.repo, FP.tree_sha),
        allow_cross_thread=True,
    )


def _not_counted(decided: dict[str, Any]) -> list[str]:
    return [r for r in decided["reasons"] if r.startswith("waiver_not_counted:")]


def _failing_proof(
    cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, wid: str
) -> None:
    work.record_proof_attempt(
        cfg,
        ws,
        actor,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        candidate_sha="a" * 40,
        note="Totals do not match",
        ok=False,
        allow_cross_thread=True,
    )


def _not_counted_line(wid: str, waiver_id: str) -> str:
    """What the decision says of one waiver set aside: why, and both commands forward."""
    return (
        f"waiver_not_counted: AC-1: waiver {waiver_id} is not counted: its approver is"
        " recorded on this item as prover. Revoke it (`harness work waive --revoke"
        f" {waiver_id}`), or have a thread that has not worked on this item grant a new"
        f" one (`harness work waive {wid} --criterion=AC-1 --reason ...`)."
    )


@pytest.mark.parametrize("label", ["", "lead-reviewer"])
def test_a_waiver_approved_by_a_hand_in_the_item_is_not_counted(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    label: str,
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    _failing_proof(cfg, tmp_path, WRITER, wid)
    granted = _approve(
        cfg, tmp_path, radar.Actor("other-lead", "claude", True), wid, "waive"
    )
    assert _decided(cfg, tmp_path, lead, wid)["ok"]
    # The row as an earlier build let it through: the prover waived its own failing
    # proof, with or without a label typed after its thread ID. It kept no list of IDs.
    stored = WRITER.thread_id + (f":{label}" if label else "")
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            "UPDATE proof_waivers SET approved_by=?, approver_ids_json=NULL"
            " WHERE waiver_id=?",
            (stored, granted["waiver_id"]),
        )
    decided = _decided(cfg, tmp_path, lead, wid)
    assert not decided["ok"] and not decided["waivers_used"]
    # The line says the waiver is not counted, why, and the two ways forward.
    assert _not_counted(decided) == [_not_counted_line(wid, granted["waiver_id"])]
    assert decided["waivers_not_counted"] == [
        {
            "code": "AC-1",
            "waiver_id": granted["waiver_id"],
            "approved_by": stored,
            "approver_roles": ["prover"],
            "expires_at": granted["expires_at"],
        }
    ]
    # The criterion is judged on its own proof, which failed.
    assert [u["code"] for u in decided["unresolved"]] == ["AC-1"]
    assert decided["satisfied_count"] == 0
    # The contract view reads the same rule: not waived, and it says why.
    shown = work.get_contract_spec(cfg, tmp_path, lead, work_id=wid)
    criterion = shown["criteria"][0]
    assert criterion["derived_status"] == "failed"
    assert criterion["active_waiver"] is None
    assert criterion["waivers_not_counted"] == decided["waivers_not_counted"]
    assert (
        f"waiver {granted['waiver_id']} is not counted: its approver is recorded on"
        " this item as prover."
    ) in work.format_contract_spec_text(shown)


def test_a_waiver_stops_counting_when_its_approver_takes_a_role_on_the_item(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    approver = radar.Actor("other-lead", "claude", True)
    granted = _approve(cfg, tmp_path, approver, wid, "waive")
    counted = _decided(cfg, tmp_path, lead, wid)
    assert counted["ok"] and not counted["waivers_not_counted"]
    assert [w["waiver_id"] for w in counted["waivers_used"]] == [granted["waiver_id"]]
    shown = work.get_contract_spec(cfg, tmp_path, lead, work_id=wid)["criteria"][0]
    assert shown["derived_status"] == "waived" and not shown["waivers_not_counted"]
    # The approver then works on the item. From here its waiver counts for nothing,
    # the same way its passes stop clearing a rejection.
    _failing_proof(cfg, tmp_path, approver, wid)
    after = _decided(cfg, tmp_path, lead, wid)
    assert not after["ok"] and not after["waivers_used"]
    assert _not_counted(after) == [_not_counted_line(wid, granted["waiver_id"])]
    # One way forward: a thread that has not worked on the item grants a new one.
    # The earlier waiver is still in the store and plays no part.
    fresh = _approve(
        cfg, tmp_path, radar.Actor("reviewer-2", "codex", True), wid, "waive"
    )
    again = _decided(cfg, tmp_path, lead, wid)
    assert again["ok"] and not _not_counted(again) and not again["waivers_not_counted"]
    assert [w["waiver_id"] for w in again["waivers_used"]] == [fresh["waiver_id"]]
    # The other: revoke it. Expiry and revoke work as they always did.
    assert work.revoke_waiver(cfg, tmp_path, fresh["waiver_id"])["revoked"]
    assert _not_counted(_decided(cfg, tmp_path, lead, wid))
    assert work.revoke_waiver(cfg, tmp_path, granted["waiver_id"])["revoked"]
    last = _decided(cfg, tmp_path, lead, wid)
    assert not last["ok"] and not _not_counted(last) and not last["waivers_not_counted"]


def test_a_waiver_is_tied_to_every_id_its_approver_was_known_by(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    aliased_actor: radar.Actor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    granted = _approve(cfg, tmp_path, aliased_actor, wid, "waive")
    assert granted["approved_by"] == "host"
    # Somebody else's work on the item changes nothing about it.
    _failing_proof(cfg, tmp_path, radar.Actor("stranger", "codex", True), wid)
    assert _decided(cfg, tmp_path, lead, wid)["waivers_used"]
    # Later the approver works on the item from a shell that has only its other ID.
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.delenv("CODEX_SESSION_ID")
    alone = radar.current_actor()
    assert radar.actor_ids(alone) == {"native"}
    _failing_proof(cfg, tmp_path, alone, wid)
    assert "host" not in work.item_hands(cfg, tmp_path, wid)
    assert _not_counted(_decided(cfg, tmp_path, lead, wid))
    # An older build kept the one ID it was granted under, and nothing links the other.
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute("UPDATE proof_waivers SET approver_ids_json=NULL")
    assert _decided(cfg, tmp_path, lead, wid)["waivers_used"]
    # From a shell that still has that ID the link is made.
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    _failing_proof(cfg, tmp_path, radar.current_actor(), wid)
    assert _not_counted(_decided(cfg, tmp_path, lead, wid))


@pytest.mark.parametrize("label", ["", "Ops"])
def test_an_approver_whose_id_begins_with_anothers_and_a_colon_is_not_that_one(
    cfg: paths.HarnessPaths, tmp_path: Path, label: str
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    work.grant_waiver(
        cfg,
        tmp_path,
        radar.Actor("lead:reviewer", "codex", True),
        work_id=wid,
        criterion_code="AC-1",
        reason="Looked at it",
        approved_by=label,
    )
    decided = _decided(cfg, tmp_path, lead, wid)
    assert decided["waivers_used"] and not decided["waivers_not_counted"]
    # A waiver of an older build has one text for the ID and the label. What it begins
    # with can be the owner's ID, so that one is not counted.
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute("UPDATE proof_waivers SET approver_ids_json=NULL")
    assert _not_counted(_decided(cfg, tmp_path, lead, wid))


def test_a_close_releases_what_its_owner_claimed_under_every_id(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None
) -> None:
    (tmp_path / "a.py").write_text("X = 1\n")
    alone = radar.Actor("native", "codex", True)
    both = radar.Actor("host", "codex", True, observed=frozenset({"host", "native"}))
    start: dict[str, Any] = dict(
        title="Two IDs", ticket_key="DEMO-2", offline=True, raw_files=["a.py"]
    )
    wid = work.start_work(cfg, tmp_path, alone, **start)["item"]["id"]
    work.start_work(cfg, tmp_path, both, **start)
    # Somebody else's claim is theirs.
    radar.claim_paths(cfg, tmp_path, radar.Actor("other", "claude", True), ["b.py"])
    assert work.done_work(cfg, tmp_path, alone, work_id=wid)["ok"]
    assert [c.thread_id for c in radar.active_claims(cfg, tmp_path)[0]] == ["other"]


def test_the_decision_reads_the_same_however_many_waivers_are_not_counted(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    approver = radar.Actor("other-lead", "claude", True)
    _approve(cfg, tmp_path, approver, wid, "waive")
    _failing_proof(cfg, tmp_path, approver, wid)
    connect = sqlite3.connect

    def measure() -> tuple[dict[str, Any], tuple[int, list[str]]]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            decided = _decided(cfg, tmp_path, lead, wid)
        return decided, (len(opened), sorted(statements))

    one = measure()
    assert len(one[0]["waivers_not_counted"]) == 1
    numbers = json.dumps(list(range(1_000)))
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            """INSERT INTO proof_waivers(waiver_id,work_id,generation,criterion_code,
                 approved_by,reason,expires_at,revoked_at,created_at)
               SELECT 'waiv-'||value,?,1,'AC-1','alias-'||value||':a label','Exception',
                 4000000000,0,1 FROM json_each(?)""",
            (wid, numbers),
        )
        db.execute(
            """INSERT INTO work_producers(work_id,thread_id,provider,model,role)
               SELECT ?,'alias-'||value,'codex','','verifier' FROM json_each(?)""",
            (wid, numbers),
        )
    many = measure()
    # A thousand more waivers by a thousand more hands: the same connections and statements.
    assert many[1] == one[1]
    assert len(many[0]["waivers_not_counted"]) == 1_001
    assert not many[0]["ok"] and not many[0]["waivers_used"]
    # One line for the criterion, however many there are.
    line = _not_counted(many[0])
    assert len(line) == 1 and " and 1000 more are not counted: " in line[0]
    assert " Revoke each (`harness work waive --revoke <waiver id>`), or " in line[0]
    assert f"(`harness work waive {wid} --criterion=AC-1 --reason ...`)." in line[0]
    assert "recorded on this item as prover, verifier." in line[0]


def test_an_evaluator_that_only_judged_the_item_may_approve_for_it(
    cfg: paths.HarnessPaths, tmp_path: Path, isolated_agent_environment: None
) -> None:
    lead = radar.Actor("lead", "claude", True)
    wid = _lead_item(cfg, tmp_path, lead)
    # The writer records the walkthrough for the item, and so has a hand in it.
    rec = _capture(cfg, tmp_path, "evaluate", work_id=wid, generation=1)
    assert WRITER.thread_id in work.item_hands(cfg, tmp_path, wid)
    # The evaluator judges it. Judging writes no producer row.
    assignment = _assign(cfg, tmp_path, "evaluate", rec)
    passed = _verdict(cfg, tmp_path, "evaluate", rec, assignment["dispatch_id"])
    assert passed["review_verdict"] == "pass"
    assert REVIEWER.thread_id not in work.item_hands(cfg, tmp_path, wid)
    # So it qualifies as the approver of a waiver, and approving leaves it an evaluator:
    # it still has no hand in the item, and its pass still holds.
    assert _approve(cfg, tmp_path, REVIEWER, wid, "waive")
    assert REVIEWER.thread_id not in work.item_hands(cfg, tmp_path, wid)
    assert receipts.is_authenticated_capture_pass(cfg, tmp_path, passed)
    # Writing the weaker contract is different: it becomes an author of the contract,
    # and from then on it is a hand in the item like any other.
    assert _approve(cfg, tmp_path, REVIEWER, wid, "weaken")["generation"] == 2
    assert REVIEWER.thread_id in work.item_hands(cfg, tmp_path, wid)
    with pytest.raises(HarnessError) as refused:
        _approve(cfg, tmp_path, REVIEWER, wid, "waive")
    assert refused.value.detail["caller_roles"] == "contract"
