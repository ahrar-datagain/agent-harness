"""Review decisions must refer to the caller, assignment and evidence actually reviewed."""

import hashlib
import json
import shlex
import subprocess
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
    *,
    fp: receipts.TreeFingerprint = FP,
    author: radar.Actor = WRITER,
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


@pytest.mark.parametrize("kind", ["review", "visual"])
def test_dispatch_cannot_be_substituted_or_replayed(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    kind: str,
) -> None:
    rec = _capture(cfg, tmp_path) if kind != "review" else {}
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
        receipt_id=rec.get("visual_id", ""),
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
        return receipts.record_visual_review(
            cfg,
            tmp_path,
            visual_id=rec["visual_id"],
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


@pytest.mark.parametrize("kind", ["review", "visual"])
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
        _capture(cfg, ws, fp=fp)
    packet = consult.build_consult_packet(
        cfg,
        ws,
        WRITER,
        author_provider=WRITER.provider,
        author_model=WRITER_MODEL,
        raw_paths=targets,
        force_visual=kind == "visual",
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
    result, reasons = receipts.lookup_fresh_visual_receipt(
        cfg,
        ws,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        require_cross_provider=True,
    )
    assert result and not reasons


@pytest.mark.usefixtures("review_catalog")
def test_an_evaluation_is_a_review_of_what_the_item_has_changed(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(tmp_path / "no-program"))
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n")
    who = "-c", "user.name=Writer", "-c", "user.email=writer@example.org"
    for words in (
        ["init", "-q", "-b", "main"],
        ["add", "app.py"],
        ["commit", "-qm", "x"],
    ):
        subprocess.run(["git", *who, *words], cwd=ws, check=True, timeout=20)

    def asks() -> dict[str, Any]:
        return consult.build_consult_packet(
            cfg,
            ws,
            WRITER,
            mode="evaluate",
            author_provider=WRITER.provider,
            author_model=WRITER_MODEL,
        )

    with pytest.raises(HarnessError, match="evaluation_without_item"):
        asks()
    item = work.start_work(
        cfg, ws, WRITER, title="Item", offline=True, raw_files=["app.py"]
    )["item"]["id"]
    assert work.submit_work(cfg, ws, WRITER, work_id=item)["ok"]

    def closes() -> dict[str, Any]:
        return work.done_work(cfg, ws, WRITER, work_id=item, require_evaluator=True)

    refused = closes()
    assert not refused["ok"] and f"consult --work-id {item}" in str(refused["reasons"])
    packet = asks()
    assert packet["dispatch"]["kind"] == "review"
    receipts.save_review_receipt(
        cfg,
        ws,
        REVIEWER,
        fingerprint=receipts.compute_tree_fingerprint(ws, ["app.py"]),
        targets=["app.py"],
        verdict="pass",
        author_provider=WRITER.provider,
        reviewer_provider=packet["dispatch"]["target_provider"],
        reviewer_model=packet["dispatch"]["target_model"],
        reviewer_run_id="run-1",
        dispatch_id=packet["dispatch_id"],
        require_independent=True,
    )
    last = closes()
    assert last["ok"], last["reasons"]


def test_code_dispatch_cannot_change_paths_or_cross_capture_kinds(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
) -> None:
    visual = _capture(cfg, tmp_path)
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


@pytest.fixture
def aliased_actor(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> radar.Actor:
    # The session running the tests must not become a third party's shared ID.
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    monkeypatch.setenv("CODEX_SESSION_ID", "session")
    return radar.current_actor()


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
