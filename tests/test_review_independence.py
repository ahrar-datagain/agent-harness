"""Review decisions must refer to the caller, assignment and evidence actually reviewed."""

import hashlib
import json
import shlex
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import consult, paths, radar, receipts, work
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


def _lead_item(cfg: paths.HarnessPaths, ws: Path, lead: radar.Actor) -> str:
    """An item the lead opened: the lead is its owner and the author of its contract."""
    wid = work.start_work(cfg, ws, lead, title="Example", offline=True)["item"]["id"]
    work.define_contract(cfg, ws, lead, work_id=wid, criteria=[_CRITERION])
    return wid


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
