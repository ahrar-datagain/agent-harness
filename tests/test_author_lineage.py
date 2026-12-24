"""An author's model family is known from what was recorded, or it is unknown. It is never borrowed."""

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import consult, paths, radar, receipts, t3_runs, ui_proof, work
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

FP = receipts.TreeFingerprint("repo", "b" * 40, "paths", "files", "policy", {})
MIXED = radar.Actor("mixed-host-thread", "antigravity", True)
RECOGNIZED = "gemini-test-1"
OTHER_VENDOR = "claude-test-1"
# A host that can run any vendor's models.
ROUTED = radar.Actor("routed-thread", "acpRegistry_github_copilot", True)
Asked = list[list[tuple[str, float]]]
NOTE = """INSERT INTO work_producers(work_id,thread_id,provider,model,role,actor_thread,seen_json)
          VALUES(?,?,?,?,?,?,json_array(?))"""
# The two tables of the host's store that its run reader is allowed to see.
HOST_RUNS = """
CREATE TABLE orchestration_v2_projection_runs(
 run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
 requested_at TEXT, completed_at TEXT, payload_json TEXT);
CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
 ON orchestration_v2_projection_runs(thread_id,ordinal);
CREATE TABLE orchestration_v2_projection_provider_turns(
 thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
 ON orchestration_v2_projection_provider_turns(run_attempt_id);
"""
HOST_RUNS_IF_ABSENT = (
    HOST_RUNS.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS")
    .replace("CREATE UNIQUE INDEX", "CREATE UNIQUE INDEX IF NOT EXISTS")
    .replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS")
)


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


def _host_says(
    monkeypatch: pytest.MonkeyPatch, model: str | None, instance: str = "antigravity"
) -> Asked:
    """Stand in for the host's run record. Returns every batch it was asked for."""
    asked: Asked = []

    def models_at(
        pairs: Sequence[tuple[str, float]],
    ) -> dict[tuple[str, float], t3_runs.ModelAt | None]:
        asked.append(list(pairs))
        run = model and t3_runs.ModelAt(instance, model, "executed")
        return dict.fromkeys(pairs, run or None)

    monkeypatch.setattr(t3_runs, "models_at", models_at)
    return asked


def _step(ws: Path) -> dict[str, Any]:
    # A two-pixel-square RGB screenshot, so a verdict's on-disk check has a real file.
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
    return {"route": "/", "ok": True, "screenshots": [shot]}


def _walkthrough(
    cfg: paths.HarnessPaths, ws: Path, author: radar.Actor, **scope: Any
) -> dict[str, Any]:
    started = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        author,
        fingerprint=scope.pop("fp", FP),
        base_url="",
        routes=["/"],
        **scope,
    )
    return receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=started["walkthrough_id"],
        steps=[_step(ws)],
        observations=[],
        assertions=[{"id": "total", "ok": True}],
        ok=True,
    )


def _evaluation(
    cfg: paths.HarnessPaths,
    ws: Path,
    rec: dict[str, Any],
    *,
    issuer: radar.Actor = radar.Actor("lead", "claude", True),
    declared: str = "claude",
    target: str = "codex",
    model: str = "model-a",
) -> dict[str, Any]:
    return receipts.create_review_dispatch(
        cfg,
        ws,
        issuer,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        kind="evaluate",
        author_provider=declared,
        target_provider=target,
        target_model=model,
        work_id=rec["work_id"],
        contract_gen=rec["contract_gen"],
        receipt_id=rec["walkthrough_id"],
        manifest_sha=rec["manifest_sha"],
    )


def _pass(
    cfg: paths.HarnessPaths,
    ws: Path,
    rec: dict[str, Any],
    assignment: dict[str, Any],
    thread: str = "evaluator",
) -> dict[str, Any]:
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
        reviewer_run_id="run-eval",
        dispatch_id=assignment["dispatch_id"],
    )


def _code_review(
    cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, declared: str, model: str
) -> dict[str, Any]:
    return receipts.create_review_dispatch(
        cfg,
        ws,
        actor,
        repo=FP.repo,
        tree_sha=FP.tree_sha,
        author_provider=declared,
        author_model=model,
        target_provider="codex",
        target_model="model-a",
        manifest_sha=receipts.review_manifest_sha(FP),
    )


@pytest.mark.parametrize("model", ["", " ", "unknown", "an-unlisted-router-model"])
def test_a_host_of_two_vendors_has_no_lineage_without_a_recognized_model(
    model: str,
) -> None:
    for host in ("antigravity", "agy"):
        assert receipts.resolve_model_families(host, model=model) is None
        # Neither side of a pair can be vouched for by an unknown.
        assert not receipts.is_cross_provider_pair(host, "codex", author_model=model)
        assert not receipts.is_cross_provider_pair("codex", host, reviewer_model=model)
        # The host itself is still a known one, whatever it ran.
        assert receipts.is_known_provider(host)
        assert receipts.same_host(host, "antigravity")


def test_recognized_models_and_single_vendor_hosts_keep_their_lineage() -> None:
    assert receipts.resolve_model_families(
        "antigravity", model=RECOGNIZED
    ) == frozenset({"google"})
    assert receipts.is_cross_provider_pair(
        "antigravity", "codex", author_model=RECOGNIZED
    )
    # The model decides between the vendors the host offers.
    assert receipts.resolve_model_families(
        "antigravity", model=OTHER_VENDOR
    ) == frozenset({"anthropic"})
    assert receipts.is_cross_provider_pair(
        "antigravity",
        "antigravity",
        author_model=OTHER_VENDOR,
        reviewer_model=RECOGNIZED,
    )
    assert not receipts.is_cross_provider_pair(
        "antigravity", "claudeAgent", author_model=OTHER_VENDOR
    )
    # A recognized model of a vendor the host does not offer is a mismatch, not knowledge.
    assert receipts.resolve_model_families("antigravity", model="gpt-test-1") is None
    assert receipts.resolve_model_families("codex", model=OTHER_VENDOR) is None
    for host, family in (("codex", "openai"), ("claudeAgent", "anthropic")):
        for model in ("", "unknown"):
            assert receipts.resolve_model_families(host, model=model) == frozenset(
                {family}
            )
    # Two names of one host are one host. Two hosts of one vendor are not.
    assert receipts.same_host("claude", "claudeAgent")
    assert not receipts.same_host("antigravity", "gemini")
    assert not receipts.same_host("unknown", "unknown")
    assert not receipts.is_known_provider("acpRegistry_github_copilot")


@pytest.mark.parametrize(
    "host, model, can_be",
    [
        ("codex", "", {"openai"}),
        ("antigravity", RECOGNIZED, {"google"}),
        ("antigravity", "", {"google", "anthropic"}),
        ("agy", "unknown", {"google", "anthropic"}),
        ("antigravity", "default", {"google", "anthropic"}),
        # A model of a vendor the host does not offer: that vendor counts as well.
        ("antigravity", "gpt-test-1", {"google", "anthropic", "openai"}),
        ("codex", OTHER_VENDOR, {"openai", "anthropic"}),
        # A model or a host that routes to others, and a host nobody knows.
        ("antigravity", "an-unlisted-router-model", None),
        ("acpRegistry_github_copilot", "gpt-test-1", None),
        ("t3", "gpt-test-1", None),
        ("", RECOGNIZED, None),
    ],
)
def test_a_record_can_be_of_every_family_its_host_could_have_run(
    host: str, model: str, can_be: set[str] | None
) -> None:
    assert receipts.possible_families(host, model=model) == can_be


def test_a_capture_that_shows_no_model_is_evaluated_by_a_third_family_only(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _host_says(monkeypatch, None)
    unknown = _walkthrough(cfg, tmp_path, MIXED)
    assert unknown["author_model"] == ""
    # Its host offers two vendors: neither can be shown to be another family than it.
    for host, model in (("claudeAgent", OTHER_VENDOR), ("antigravity", RECOGNIZED)):
        with pytest.raises(HarnessError) as own:
            _evaluation(cfg, tmp_path, unknown, target=host, model=model)
        assert own.value.code == "self_review_rejected"
    issued = _evaluation(cfg, tmp_path, unknown, target="codex")
    assert receipts.is_authenticated_capture_pass(
        cfg, tmp_path, _pass(cfg, tmp_path, unknown, issued)
    )
    # On a host that can run anything, nobody is.
    routed = _walkthrough(cfg, tmp_path, ROUTED)
    with pytest.raises(HarnessError) as err:
        _evaluation(cfg, tmp_path, routed)
    assert err.value.code == "work_provenance_incomplete"
    assert err.value.detail == {"family_unknown": "capture"}
    # The same author with a recorded, recognized model can be evaluated.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    known = _walkthrough(cfg, tmp_path, MIXED)
    assert _evaluation(cfg, tmp_path, known)["author_model"] == RECOGNIZED


def test_work_on_the_other_vendors_model_is_evaluated_by_the_first_vendor_only(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", OTHER_VENDOR)
    rec = _walkthrough(cfg, tmp_path, MIXED)
    monkeypatch.delenv("HARNESS_AUTHOR_MODEL")
    with pytest.raises(HarnessError) as own:
        _evaluation(cfg, tmp_path, rec, target="claudeAgent", model=OTHER_VENDOR)
    assert own.value.code == "self_review_rejected"
    with pytest.raises(HarnessError) as same_host_same_vendor:
        _evaluation(cfg, tmp_path, rec, target="antigravity", model=OTHER_VENDOR)
    assert same_host_same_vendor.value.code == "self_review_rejected"
    issued = _evaluation(cfg, tmp_path, rec, target="antigravity", model=RECOGNIZED)
    assert issued["target_model"] == RECOGNIZED


def test_a_blank_recorded_model_is_read_for_the_record_and_never_for_the_caller(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _walkthrough(cfg, tmp_path, MIXED)
    asked = _host_says(monkeypatch, RECOGNIZED)
    # The caller is somebody else, on another vendor, with its own model set.
    monkeypatch.setenv("T3CODE_THREAD_ID", "caller-thread")
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "claude-caller-model")
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert producers.families == frozenset({"google"})
    assert producers.capture_model == RECOGNIZED
    assert asked == [[(MIXED.thread_id, rec["created_at"])]]
    # A run on another host instance proves nothing about this record: it can still be of
    # either family its own host offers.
    _host_says(monkeypatch, "gpt-x", instance="codex")
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert producers.families == {"google", "anthropic"}
    assert producers.capture_model == ""


def test_a_verdict_keeps_what_the_host_showed_because_a_host_forgets_its_runs(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The host ran the capture's thread on its first vendor's model.
    _host_says(monkeypatch, RECOGNIZED)
    rec = _walkthrough(cfg, tmp_path, MIXED)
    with pytest.raises(HarnessError) as own:
        _evaluation(cfg, tmp_path, rec, target="antigravity", model=RECOGNIZED)
    assert own.value.code == "self_review_rejected"
    assignment = _evaluation(
        cfg, tmp_path, rec, target="claudeAgent", model=OTHER_VENDOR
    )
    # Neither the capture nor its assignment has a model of its own.
    assert (assignment["author_model"], rec["host_model"]) == ("", None)
    passed = _pass(cfg, tmp_path, rec, assignment)
    # The verdict says what the host's own record showed, and when it was asked.
    assert passed["author_model"] == "" and passed["host_model"] == RECOGNIZED
    assert passed["host_model_at"] == passed["updated_at"]
    assert receipts.is_authenticated_capture_pass(cfg, tmp_path, passed)
    # The host deletes the thread, or says something else. Neither changes the verdict,
    # and the host is not asked about this capture again.
    for later in (None, OTHER_VENDOR):
        asked = _host_says(monkeypatch, later)
        assert receipts.is_authenticated_capture_pass(cfg, tmp_path, passed)
        valid, reasons = receipts.lookup_fresh_walkthrough_receipt(
            cfg, tmp_path, repo=FP.repo, tree_sha=FP.tree_sha, require_evaluator=True
        )
        assert valid is not None, reasons
        assert asked == []


def test_a_verdict_given_while_the_host_could_not_answer_says_so_and_stays_that_way(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _host_says(monkeypatch, None)
    rec = _walkthrough(cfg, tmp_path, MIXED)
    passed = _pass(cfg, tmp_path, rec, _evaluation(cfg, tmp_path, rec, target="codex"))
    assert passed["host_model"] == "" and passed["host_model_at"]
    assert "could not show one" in ui_proof.format_walkthrough_receipt_text(passed)
    # The host answers again later. The verdict was not given with that knowledge.
    asked = _host_says(monkeypatch, RECOGNIZED)
    producers = receipts.evaluation_producers(cfg, tmp_path, passed)
    assert producers.families == {"google", "anthropic"} and not asked
    # A capture that saved its model needs no answer, and its row claims none.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    named = _walkthrough(cfg, tmp_path, MIXED)
    passed = _pass(cfg, tmp_path, named, _evaluation(cfg, tmp_path, named))
    assert (passed["host_model"], passed["host_model_at"]) == (None, None)
    assert "when the verdict" not in ui_proof.format_walkthrough_receipt_text(passed)


def test_an_unknown_owner_is_resolved_from_when_it_was_first_seen(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = work.start_work(
        cfg, tmp_path, MIXED, title="Item", offline=True, now=1_700_000_000
    )["item"]["id"]
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    rec = _walkthrough(
        cfg, tmp_path, radar.Actor("capturer", "antigravity", True), work_id=wid
    )
    monkeypatch.delenv("HARNESS_AUTHOR_MODEL")
    asked = _host_says(monkeypatch, RECOGNIZED)
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == {"google"}
    assert asked == [[(MIXED.thread_id, 1_700_000_000)]]
    # A model of a vendor the host does not offer is a mismatch, not knowledge: it bars
    # that vendor beside the ones the host offers.
    _host_says(monkeypatch, "gpt-not-offered-there")
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == frozenset(
        {"google", "anthropic", "openai"}
    )
    _host_says(monkeypatch, OTHER_VENDOR)
    # The owner ran the host's other vendor. The capture ran the first.
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == frozenset(
        {"google", "anthropic"}
    )


def test_every_action_of_an_unnamed_producer_is_asked_about_at_its_own_time(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = work.start_work(
        cfg, tmp_path, MIXED, title="Item", offline=True, now=1_700_000_000
    )["item"]["id"]
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    rec = _walkthrough(
        cfg, tmp_path, radar.Actor("capturer", "antigravity", True), work_id=wid
    )
    monkeypatch.delenv("HARNESS_AUTHOR_MODEL")

    def acts(role: str, at: int, actor: radar.Actor = MIXED) -> None:
        with work.open_db(cfg, tmp_path, write=True) as db:
            work._note_producer(db, wid, role, actor=actor, seen_at=at)  # pyright: ignore[reportPrivateUsage]

    # The thread was moved to the host's other vendor before it acted again.
    acts("owner", 1_700_000_900)
    acts("owner", 1_700_000_900)
    acts("submitter", 1_700_001_800)
    # Roles that exclude no family keep no further times, however often they act.
    acts("prover", 1_700_002_000)
    acts("prover", 1_700_002_500)
    asked: Asked = []

    def models_at(
        pairs: Sequence[tuple[str, float]],
    ) -> dict[tuple[str, float], t3_runs.ModelAt | None]:
        asked.append(list(pairs))
        return {
            pair: t3_runs.ModelAt(
                "antigravity",
                RECOGNIZED if pair[1] < 1_700_000_500 else OTHER_VENDOR,
                "executed",
            )
            for pair in pairs
        }

    monkeypatch.setattr(t3_runs, "models_at", models_at)
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert asked == [
        [
            (MIXED.thread_id, 1_700_000_000),
            (MIXED.thread_id, 1_700_000_900),
            (MIXED.thread_id, 1_700_001_800),
        ]
    ]
    # What it ran the second time excludes that vendor too.
    assert producers.families == {"google", "anthropic"}
    assert producers.exclusions["owner"] == "anthropic.google"
    with work.open_db(cfg, tmp_path) as db:
        kept = {
            r["role"]: r["seen_json"]
            for r in db.execute(
                "SELECT role, seen_json FROM work_producers WHERE thread_id=?",
                (MIXED.thread_id,),
            )
        }
    assert kept == {
        "owner": "[1700000000,1700000900]",
        "submitter": "[1700001800]",
        "prover": "[1700002000]",
    }
    # A producer that saved its model keeps one row for it and is never asked about.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    named = radar.Actor("named-thread", "antigravity", True)
    with work.open_db(cfg, tmp_path, write=True) as db:
        for at in (1_700_003_000, 1_700_003_500):
            work._note_producer(  # pyright: ignore[reportPrivateUsage]
                db, wid, "submitter", actor=named, model=RECOGNIZED, seen_at=at
            )
    asked.clear()
    receipts.evaluation_producers(cfg, tmp_path, rec)
    assert all(thread == MIXED.thread_id for thread, _ in asked[0])


def test_an_owner_on_a_host_that_can_run_anything_bars_everybody(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    wid = work.start_work(cfg, tmp_path, ROUTED, title="Item", offline=True)["item"][
        "id"
    ]
    rec = _walkthrough(cfg, tmp_path, radar.Actor("writer", "codex", True), work_id=wid)
    with pytest.raises(HarnessError, match="work_provenance_incomplete") as unknown:
        receipts.evaluation_producers(cfg, tmp_path, rec)
    # The refusal names who it is, and the remedy follows from it.
    assert unknown.value.detail == {"family_unknown": "owner"}
    assert "start a fresh item" in receipts.provenance_remedy(unknown.value)


def test_a_producer_row_written_before_times_were_kept_can_be_of_either_family(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = work.start_work(cfg, tmp_path, MIXED, title="Item", offline=True)["item"][
        "id"
    ]
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    rec = _walkthrough(
        cfg, tmp_path, radar.Actor("capturer", "antigravity", True), work_id=wid
    )
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute("UPDATE work_producers SET seen_json='[]' WHERE work_id=?", (wid,))
    asked = _host_says(monkeypatch, RECOGNIZED)
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert producers.families == {"google", "anthropic"} and not asked


def test_a_store_an_older_build_wrote_gains_the_time_and_keeps_its_rows(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    wid = work.start_work(cfg, tmp_path, MIXED, title="Item", offline=True)["item"][
        "id"
    ]
    rec = _walkthrough(
        cfg, tmp_path, radar.Actor("capturer", "antigravity", True), work_id=wid
    )
    # The producer table as the installed build made it and filled it.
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
    finally:
        db.close()
    # Read without a migration: the rows count, with their saved model.
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == {"google"}
    # The next write adds the column. Old rows have no time, new ones do.
    work.define_contract(
        cfg,
        tmp_path,
        MIXED,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "By hand", "proof_class": "manual"}],
        now=1_700_000_500,
    )
    # A build from before this change keeps writing: its insert names five columns.
    with work.open_db(cfg, tmp_path, write=True) as conn:
        conn.execute(
            """INSERT INTO work_producers(work_id,thread_id,provider,model,role)
               SELECT ?,value,?,?,? FROM json_each(?) WHERE true ON CONFLICT DO NOTHING""",
            (wid, "antigravity", "", "submitter", '["older-build-thread"]'),
        )
    with work.open_db(cfg, tmp_path) as conn:
        seen = {
            r["role"]: (r["actor_thread"], r["seen_json"])
            for r in conn.execute("SELECT * FROM work_producers")
        }
    assert seen["owner"] == ("", "[]")
    assert seen["contract"] == (MIXED.thread_id, "[1700000500]")
    assert seen["submitter"] == ("", "[]")
    # That row saved no model and names no thread or time: nobody is asked, and it can be
    # of either family its host offers.
    asked = _host_says(monkeypatch, RECOGNIZED)
    producers = receipts.evaluation_producers(cfg, tmp_path, rec, generation=1)
    assert producers.exclusions["submitter"] == "anthropic.google" and not asked


def test_one_read_however_many_records_saved_no_model(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = work.start_work(
        cfg, tmp_path, MIXED, title="Item", offline=True, now=1_700_000_000
    )["item"]["id"]
    rec = _walkthrough(cfg, tmp_path, MIXED, work_id=wid)
    asked = _host_says(monkeypatch, RECOGNIZED)
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == {"google"}
    # One blank owner and one blank capture: one read, two questions.
    assert [len(batch) for batch in asked] == [2]
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.executemany(
            NOTE,
            [
                (
                    wid,
                    f"submitter-{i}",
                    "antigravity",
                    "",
                    "submitter",
                    f"submitter-{i}",
                    1_700_000_001 + i,
                )
                for i in range(1_000)
            ],
        )
    asked.clear()
    assert receipts.evaluation_producers(cfg, tmp_path, rec).families == {"google"}
    assert [len(batch) for batch in asked] == [1_002]
    # A record that saved its model asks nothing.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", RECOGNIZED)
    named = _walkthrough(cfg, tmp_path, MIXED)
    asked.clear()
    assert receipts.evaluation_producers(cfg, tmp_path, named).families == {"google"}
    assert not asked


def test_the_real_run_record_costs_the_same_for_1_and_for_1000_unnamed_producers(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = 1_700_000_000
    threads = [MIXED.thread_id, *(f"submitter-{i}" for i in range(999))]
    home = tmp_path / "host"
    (home / "userdata").mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(home))
    # Each thread has one run on this host, still going, on the first vendor's model.
    since = datetime.fromtimestamp(started - 10, UTC).isoformat()
    run = json.dumps(
        {
            "startedAt": since,
            "modelSelection": {"instanceId": "antigravity", "model": RECOGNIZED},
        }
    )
    with closing(sqlite3.connect(home / "userdata" / "statev2.sqlite")) as host:
        host.executescript(HOST_RUNS)
        host.executemany(
            "INSERT INTO orchestration_v2_projection_runs VALUES(?,?,1,'running',?,NULL,?)",
            [(f"run-{thread}", thread, since, run) for thread in threads],
        )
        host.commit()
    wid = work.start_work(
        cfg, tmp_path, MIXED, title="Item", offline=True, now=started
    )["item"]["id"]
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", OTHER_VENDOR)
    rec = _walkthrough(
        cfg, tmp_path, radar.Actor("capturer", "antigravity", True), work_id=wid
    )
    monkeypatch.delenv("HARNESS_AUTHOR_MODEL")
    connect = sqlite3.connect

    def measure() -> tuple[int, Counter[str]]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: statements.append(sql.split()[0]))
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            producers = receipts.evaluation_producers(cfg, tmp_path, rec)
        # The capture named the other vendor. The host says what the rest ran.
        assert producers.families == {"anthropic", "google"}
        return len(opened), Counter(statements)

    one = measure()
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.executemany(
            NOTE,
            [
                (wid, thread, "antigravity", "", "submitter", thread, started + n)
                for n, thread in enumerate(threads[1:], 1)
            ],
        )
    thousand = measure()
    print("connections and statements at 1 and at 1,000:", one, thousand)
    # Two stores are opened once each: this item's producers and the host's runs.
    assert one == thousand and one[0] == 2
    # A second ID of one author is the same note: the host is asked about the thread that acted.
    same_second = (wid, "antigravity", "", "submitter")
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            NOTE,
            (
                *same_second[:1],
                "its-other-id",
                *same_second[1:],
                threads[5],
                started + 5,
            ),
        )
    assert measure() == one
    # Another author in that same second is its own note. The host has no run for it, so
    # it can be of either family, and a known neighbour does not answer for it.
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert producers.exclusions["submitter"] == "google"
    with work.open_db(cfg, tmp_path, write=True) as db:
        db.execute(
            NOTE,
            (
                *same_second[:1],
                "never-ran-here",
                *same_second[1:],
                "never-ran-here",
                started + 5,
            ),
        )
    producers = receipts.evaluation_producers(cfg, tmp_path, rec)
    assert producers.exclusions["submitter"] == "anthropic.google"


@pytest.mark.parametrize("captures", [1, 4])
def test_a_decision_reads_the_host_once_for_all_its_captures(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    captures: int,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    wid = work.start_work(
        cfg, ws, MIXED, title="Screens", offline=True, raw_files=["app.py"]
    )["item"]["id"]
    codes = [f"AC-{n}" for n in range(1, captures + 1)]
    work.define_contract(
        cfg,
        ws,
        MIXED,
        work_id=wid,
        criteria=[
            {"code": code, "text": "Looks right", "proof_class": "visual"}
            for code in codes
        ],
    )
    # Outside a repository the item's live tree is not the path fingerprint's tree.
    repo, tree, _ = receipts.workspace_live_repo_trees(ws, ["app.py"])
    fp = replace(
        receipts.compute_tree_fingerprint(ws, ["app.py"]), repo=repo, tree_sha=tree
    )
    asked = _host_says(monkeypatch, RECOGNIZED)
    expected = {(MIXED.thread_id, 1_800_000_000 + n) for n in range(captures)}
    for n, code in enumerate(codes):
        shot = receipts.save_visual_receipt(
            cfg,
            ws,
            MIXED,
            fingerprint=fp,
            base_url="",
            routes=["/"],
            captures=[_step(ws)],
            ok=True,
            now=1_800_000_000 + n,
        )
        assert shot["author_model"] == ""
        assignment = receipts.create_review_dispatch(
            cfg,
            ws,
            MIXED,
            repo=repo,
            tree_sha=tree,
            kind="visual",
            author_provider="antigravity",
            # What the author's own decision found for its run.
            author_model=RECOGNIZED,
            target_provider="codex",
            target_model="model-a",
            receipt_id=shot["visual_id"],
            manifest_sha=shot["manifest_sha"],
        )
        receipts.record_visual_review(
            cfg,
            ws,
            visual_id=shot["visual_id"],
            verdict="pass",
            reviewer_provider="codex",
            reviewer_model="model-a",
            reviewer_thread="reviewer",
            caller_thread="reviewer",
            caller_provider="codex",
            reviewer_run_id="run-visual",
            dispatch_id=assignment["dispatch_id"],
        )
        work.record_proof_attempt(
            cfg,
            ws,
            MIXED,
            work_id=wid,
            criterion_codes=[code],
            evidence_kind="visual",
            evidence_ref=shot["visual_id"],
            ok=True,
        )
    asked.clear()
    decision = work.evaluate_completion_decision(
        cfg, ws, MIXED, work_id=wid, require_evaluator=True
    )
    # Each capture's verdict keeps what the host showed of it. Only the owner is asked
    # about, once, however many captures there are.
    assert len(asked) == 1 and len(asked[0]) == 1
    assert expected.isdisjoint(asked[0])
    # The newest capture counts: its author's family was read, and it is not the reviewer's.
    newest = [r for r in decision["reasons"] if r.startswith(codes[-1])]
    assert not newest, newest


def test_the_author_model_is_read_before_any_store_is_locked(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    def unlocked(*_: object, **__: object) -> str:
        # A reader that takes seconds must never run inside a writer's lock.
        for path in (work.db_path(cfg, tmp_path), receipts.db_path(cfg, tmp_path)):
            if path.is_file():
                db = sqlite3.connect(path, timeout=0)
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.rollback()
                finally:
                    db.close()
        reads.append("read")
        return ""

    monkeypatch.setattr(consult, "detect_author_model", unlocked)
    owner = radar.Actor("owner", "codex", True)
    wid = work.start_work(cfg, tmp_path, owner, title="Item", offline=True)["item"][
        "id"
    ]
    work.define_contract(
        cfg,
        tmp_path,
        owner,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "By hand", "proof_class": "manual"}],
    )
    work.record_proof_attempt(
        cfg,
        tmp_path,
        owner,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        note="seen",
        ok=True,
    )
    receipts.save_receipt(
        cfg,
        tmp_path,
        owner,
        fingerprint=FP,
        targets=[],
        sensor_findings=[],
        steps=[],
        ok=True,
        duration_ms=1.0,
    )
    receipts.save_visual_receipt(
        cfg,
        tmp_path,
        owner,
        fingerprint=FP,
        base_url="",
        routes=["/"],
        captures=[],
        ok=True,
    )
    _walkthrough(cfg, tmp_path, owner, work_id=wid, contract_gen=1)
    assert len(reads) >= 6


def test_the_host_is_read_before_a_verdict_locks_the_store(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _host_says(monkeypatch, RECOGNIZED)
    rec = _walkthrough(cfg, tmp_path, MIXED)
    assignment = _evaluation(cfg, tmp_path, rec)
    reads: list[int] = []

    def models_at(
        pairs: Sequence[tuple[str, float]],
    ) -> dict[tuple[str, float], t3_runs.ModelAt | None]:
        db = sqlite3.connect(receipts.db_path(cfg, tmp_path), timeout=0)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
        finally:
            db.close()
        reads.append(len(pairs))
        return dict.fromkeys(
            pairs, t3_runs.ModelAt("antigravity", RECOGNIZED, "executed")
        )

    monkeypatch.setattr(t3_runs, "models_at", models_at)
    _pass(cfg, tmp_path, rec, assignment)
    assert reads == [1]


def test_a_caller_on_the_two_vendor_host_dispatches_with_the_model_its_decision_found(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    # Nothing says which of the host's two vendors wrote the change.
    with pytest.raises(HarnessError) as blank:
        _code_review(cfg, tmp_path, MIXED, "antigravity", "")
    assert blank.value.code == "lineage_unknown"
    assert blank.value.detail["hint"] == receipts.VERDICT_NEXT_STEP["lineage_unknown"]
    # The caller's decision found its run: a flag, the environment or the host's record.
    issued = _code_review(cfg, tmp_path, MIXED, "antigravity", RECOGNIZED)
    assert (issued["author_model"], issued["issuer_provider"]) == (
        RECOGNIZED,
        "antigravity",
    )
    # A caller that names another host as the author is not that author.
    with pytest.raises(HarnessError) as other:
        _code_review(cfg, tmp_path, MIXED, "claude", OTHER_VENDOR)
    assert other.value.code == "self_review_rejected"


def test_a_caller_on_a_router_can_dispatch_an_evaluation(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    rec = _walkthrough(cfg, tmp_path, radar.Actor("writer", "codex", True))
    router = radar.Actor("router-lead", "t3", True)
    issued = _evaluation(
        cfg,
        tmp_path,
        rec,
        issuer=router,
        declared="acpRegistry_github_copilot",
        target="claudeAgent",
        model=OTHER_VENDOR,
    )
    assert (issued["issuer_provider"], issued["author_provider"]) == ("t3", "codex")
    # Whatever it runs on, the dispatcher is excluded by its IDs.
    with pytest.raises(HarnessError, match="self_review_rejected"):
        _pass(cfg, tmp_path, rec, issued, thread="router-lead")
    assert receipts.is_authenticated_capture_pass(
        cfg, tmp_path, _pass(cfg, tmp_path, rec, issued)
    )
    # The writer's own vendor stays excluded, whoever dispatches.
    again = _walkthrough(cfg, tmp_path, radar.Actor("writer", "codex", True))
    with pytest.raises(HarnessError, match="self_review_rejected"):
        _evaluation(cfg, tmp_path, again, issuer=router, declared="t3")
    # A code review is different: its caller is the author, whose family must be known.
    with pytest.raises(HarnessError) as review:
        _code_review(cfg, tmp_path, router, "acpRegistry_github_copilot", "claude-x")
    assert review.value.code == "lineage_unknown"


def test_an_evaluation_is_sent_to_a_third_family_where_the_capture_shows_no_model(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert review_catalog.is_dir()
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    # The catalog's host folder holds no run store: the host knows no run.
    rec = _walkthrough(
        cfg, ws, MIXED, fp=receipts.compute_tree_fingerprint(ws, ["app.py"])
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lead-native")
    command = ["consult", "app.py", "--mode", "evaluate", "--workspace", str(ws)]
    command += ["--walkthrough-receipt", rec["walkthrough_id"], "--json"]
    assert harness_cli.main(command) == 0
    packet = json.loads(capsys.readouterr().out)
    assert packet["selection"]["reviewer_provider"] == "codex"
    assert packet["dispatch"]["target_provider"] == "codex"
    # A capture of an older build names too little of who made it. The command says so.
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute("UPDATE walkthrough_receipts SET author_model=NULL")
    assert harness_cli.main(command) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["code"] == "work_provenance_incomplete"
    assert refusal["family_unknown"] == "capture"
    assert refusal["excluded_families"] == {}
    assert "record a new capture and request a new evaluation" in refusal["hint"]


def test_a_caller_on_the_two_vendor_host_is_assigned_a_review_from_what_the_host_ran(
    cfg: paths.HarnessPaths,
    tmp_path: Path,
    review_catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "source"
    ws.mkdir()
    (ws / "app.py").write_text("x=1")
    # The caller is on the two-vendor host. No flag and no variable names its model.
    monkeypatch.setenv("T3CODE_THREAD_ID", MIXED.thread_id)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "native-conversation")
    caller = radar.current_actor()
    assert (caller.thread_id, caller.provider) == (MIXED.thread_id, "antigravity")
    store = review_catalog / "userdata" / "statev2.sqlite"
    since = datetime.fromtimestamp(1_700_000_000, UTC).isoformat()

    def host_ran(model: str) -> dict[str, Any]:
        run = {
            "startedAt": since,
            "modelSelection": {"instanceId": "antigravity", "model": model},
        }
        with closing(sqlite3.connect(store)) as host:
            host.executescript(HOST_RUNS_IF_ABSENT)
            host.execute(
                "INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES('run',?,1,'running',?,NULL,?)",
                (MIXED.thread_id, since, json.dumps(run)),
            )
            host.commit()
        return consult.build_consult_packet(cfg, ws, caller, raw_paths=["app.py"])

    # A run on a model nobody recognises says nothing about the family: advice, no assignment.
    advisory = host_ran("an-unlisted-model")
    assert advisory["selection"]["author_model"] == "an-unlisted-model"
    assert not advisory["selection"]["cross_provider"] and not advisory["dispatch_id"]
    # The host's record of the caller's own run decides, for either vendor it offers.
    for model, family in ((RECOGNIZED, "google"), (OTHER_VENDOR, "anthropic")):
        packet = host_ran(model)
        picked, assignment = packet["selection"], packet["dispatch"]
        assert (picked["author_model"], picked["author_model_source"]) == (
            model,
            "declared",
        )
        assert (assignment["author_provider"], assignment["author_model"]) == (
            "antigravity",
            model,
        )
        assert assignment["issuer_thread"] == MIXED.thread_id
        reviewer = receipts.resolve_model_families(
            assignment["target_provider"], model=assignment["target_model"]
        )
        assert reviewer and family not in reviewer
