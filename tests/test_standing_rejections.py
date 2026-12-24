"""A rejection stands on its tree until a newer independent pass of the same kind is recorded on it."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import Any, Final

import pytest

from harness_core import paths, radar, receipts, ui_proof, work
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

WRITER = radar.Actor("writer", "codex", True)
EVALUATOR = radar.Actor("evaluator", "claude", True)
LEAD = radar.Actor("lead", "claude", True)
SIBLING = radar.Actor("sibling", "codex", True)
MODEL = "claude-test-1"
GPT = "gpt-test-1"
KINDS = ["evaluate", "visual", "review"]
DAY = 86_400


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n")
    return root


def _live(ws: Path, files: list[str]) -> receipts.TreeFingerprint:
    """The tree an item on these files is decided on."""
    repo, tree, _ = receipts.workspace_live_repo_trees(ws, files)
    return replace(
        receipts.compute_tree_fingerprint(ws, files),
        repo=repo,
        tree_sha=tree,
        repo_trees={repo: tree},
    )


def _capture(
    cfg: paths.HarnessPaths,
    ws: Path,
    kind: str,
    fp: receipts.TreeFingerprint,
    now: int,
    by: radar.Actor = WRITER,
    ok: bool = True,
    **scope: Any,
) -> dict[str, Any]:
    if kind == "review":
        return {}
    # A two-pixel-square RGB screenshot, so a verdict's on-disk check has a real file.
    png = ws.parent / "shot.png"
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
    if kind == "visual":
        return receipts.save_visual_receipt(
            cfg,
            ws,
            by,
            fingerprint=fp,
            base_url="",
            routes=["/"],
            captures=[step],
            ok=True,
            now=now,
        )
    started = receipts.save_walkthrough_receipt(
        cfg, ws, by, fingerprint=fp, base_url="", routes=["/"], now=now, **scope
    )
    return receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=started["walkthrough_id"],
        steps=[step],
        observations=[],
        assertions=[{"id": "total", "ok": ok}],
        ok=ok,
        now=now,
    )


def _judge(
    cfg: paths.HarnessPaths,
    ws: Path,
    kind: str,
    fp: receipts.TreeFingerprint,
    verdict: str,
    now: int,
    *,
    rec: dict[str, Any] | None = None,
    assigned: bool = True,
    given: tuple[str, ...] = ("app.py",),
    **scope: Any,
) -> dict[str, Any]:
    """Record one verdict of a kind on the tree, on a capture of its own unless one is given.

    `given` are the paths the tree was made from, which a code review records.
    """
    rec = _capture(cfg, ws, kind, fp, now, **scope) if rec is None else rec
    said = verdict if kind != "review" or verdict == "pass" else "changes_requested"
    who: dict[str, Any] = dict(
        reviewer_provider="claudeAgent",
        reviewer_model=MODEL,
        reviewer_thread=EVALUATOR.thread_id,
        verdict=said,
        now=now,
    )
    if assigned:
        assignment = receipts.create_review_dispatch(
            cfg,
            ws,
            WRITER,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            kind=kind,
            author_provider="codex",
            target_provider="claudeAgent",
            target_model=MODEL,
            work_id=rec.get("work_id", ""),
            contract_gen=rec.get("contract_gen", 0),
            receipt_id=rec.get("walkthrough_id") or rec.get("visual_id", ""),
            manifest_sha=rec.get("manifest_sha", receipts.review_manifest_sha(fp)),
            now=now,
        )
        who.update(
            dispatch_id=assignment["dispatch_id"],
            reviewer_run_id=f"run-{now}",
            require_independent=True,
        )
    if kind == "review":
        return receipts.save_review_receipt(
            cfg, ws, EVALUATOR, fingerprint=fp, author_provider="", targets=given, **who
        )
    who.update(caller_thread=EVALUATOR.thread_id, caller_provider="claude")
    if kind == "visual":
        return receipts.record_visual_review(cfg, ws, visual_id=rec["visual_id"], **who)
    who.setdefault("require_independent", False)
    return receipts.record_walkthrough_review(
        cfg, ws, walkthrough_id=rec["walkthrough_id"], **who
    )


def _id(record: dict[str, Any]) -> str:
    return next(
        record[key]
        for key in ("walkthrough_id", "visual_id", "review_id")
        if key in record
    )


def _produced_by(*ids: str) -> receipts.EvaluationProducers:
    """The producers of an item these IDs had a hand in, owned on the writer's host."""
    return receipts.EvaluationProducers(frozenset(ids), frozenset({"openai"}), {})


def _on(
    cfg: paths.HarnessPaths, ws: Path, fp: receipts.TreeFingerprint, kind: str
) -> receipts.TreeVerdict | None:
    return receipts.tree_verdicts(cfg, ws, {fp.repo: fp.tree_sha}).get((kind, fp.repo))


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejection_stands_until_a_newer_independent_pass_of_its_kind(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    assert _on(cfg, ws, fp, kind) is None
    earlier = _judge(cfg, ws, kind, fp, "pass", 50)
    assert not _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    # An older pass never beats a newer rejection.
    rejected = _judge(cfg, ws, kind, fp, "fail", 100)
    stands = _on(cfg, ws, fp, kind)
    assert stands and stands.stands
    assert (stands.rejected_id, stands.passed_id) == (_id(rejected), _id(earlier))
    assert stands.rejected_by == "claudeAgent"
    # A newer independent pass of the same kind clears it.
    later = _judge(cfg, ws, kind, fp, "pass", 200)
    cleared = _on(cfg, ws, fp, kind)
    assert cleared and not cleared.stands
    assert (cleared.rejected_id, cleared.passed_id) == (_id(rejected), _id(later))
    # And the next rejection stands again.
    again = _judge(cfg, ws, kind, fp, "fail", 300)
    newest = _on(cfg, ws, fp, kind)
    assert newest and newest.stands and newest.rejected_id == _id(again)
    # Other kinds on this tree, and this kind on another tree, are untouched.
    others = receipts.tree_verdicts(cfg, ws, {fp.repo: fp.tree_sha, "other": "f" * 40})
    assert set(others) == {(kind, fp.repo)}


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejection_without_an_assignment_stands_like_any_other(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    note = _judge(cfg, ws, kind, fp, "fail", 100, assigned=False)
    stands = _on(cfg, ws, fp, kind)
    assert stands and stands.stands and stands.rejected_id == _id(note)
    # A pass nobody was assigned to give clears nothing.
    _judge(cfg, ws, kind, fp, "pass", 200, assigned=False)
    assert _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    # A pass of another kind clears nothing either.
    other = "visual" if kind != "visual" else "review"
    _judge(cfg, ws, other, fp, "pass", 300)
    assert _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    assert not _on(cfg, ws, fp, other).stands  # type: ignore[union-attr]


@pytest.mark.parametrize("kind", KINDS)
def test_a_pass_from_before_the_independence_checks_clears_nothing(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    _judge(cfg, ws, kind, fp, "fail", 100)
    _judge(cfg, ws, kind, fp, "pass", 200)
    assert not _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    # What an earlier build left: an assignment that does not say how its reviewer was identified.
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET evaluator_identity_source='' WHERE verdict='pass'"
        )
    old = _on(cfg, ws, fp, kind)
    assert old and old.stands and old.passed_id == ""


@pytest.mark.parametrize("kind", ["evaluate", "visual"])
def test_within_one_second_the_verdict_written_last_wins(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    first = _capture(cfg, ws, kind, fp, 10)
    second = _capture(cfg, ws, kind, fp, 11)
    # Rejected, captured again and passed, all inside one second.
    _judge(cfg, ws, kind, fp, "fail", 100, rec=first)
    _judge(cfg, ws, kind, fp, "pass", 100, rec=second)
    assert not _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    # A pass on the earlier capture can also be the later verdict.
    third = _capture(cfg, ws, kind, fp, 12)
    fourth = _capture(cfg, ws, kind, fp, 13)
    _judge(cfg, ws, kind, fp, "fail", 500, rec=fourth)
    _judge(cfg, ws, kind, fp, "pass", 500, rec=third)
    assert not _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    # And a rejection of an earlier capture can be the last word.
    older = _capture(cfg, ws, kind, fp, 14)
    newer = _capture(cfg, ws, kind, fp, 15)
    _judge(cfg, ws, kind, fp, "pass", 500, rec=newer)
    _judge(cfg, ws, kind, fp, "fail", 500, rec=older)
    assert _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]


@pytest.mark.parametrize("kind", KINDS)
def test_the_clock_stepping_back_does_not_hide_a_later_pass(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    _judge(cfg, ws, kind, fp, "fail", 2000)
    # The machine's clock steps back, and the pass that follows is stamped earlier.
    _judge(cfg, ws, kind, fp, "pass", 1000)
    assert not _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejection_stamped_before_the_pass_it_follows_still_stands(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    _judge(cfg, ws, kind, fp, "pass", 2000)
    rejected = _judge(cfg, ws, kind, fp, "fail", 1000)
    seen = _on(cfg, ws, fp, kind)
    assert seen and seen.rejected_id == _id(rejected)
    assert seen.stands


@pytest.mark.parametrize("kind", ["evaluate", "visual"])
def test_legacy_verdicts_keep_their_order_once_across_two_upgraders(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    first = _capture(cfg, ws, kind, fp, 100)
    second = _capture(cfg, ws, kind, fp, 200)
    _judge(cfg, ws, kind, fp, "fail", 300, rec=second)
    _judge(cfg, ws, kind, fp, "pass", 300, rec=first)
    # Before numbering, a tied second went by capture order.
    with receipts.open_db(cfg, ws, write=True) as db:
        receipts.take_rules_out(db, receipts.RULES)
        db.execute("DROP TABLE capture_verdicts")
    old = _on(cfg, ws, fp, kind)
    assert old and old.stands
    with pytest.raises(RuntimeError), receipts.open_db(cfg, ws, write=True) as db:
        assert db.execute("SELECT COUNT(*) FROM capture_verdicts").fetchone()[0] == 2
        raise RuntimeError("interrupted upgrade")
    with receipts.open_db(cfg, ws) as db:
        assert not db.execute("PRAGMA table_info(capture_verdicts)").fetchall()
    start = Barrier(2, timeout=30)

    def upgrade() -> list[tuple[int, str]]:
        start.wait()
        with receipts.open_db(cfg, ws, write=True) as db:
            return [
                (r[0], r[1])
                for r in db.execute(
                    "SELECT seq, receipt_id FROM capture_verdicts ORDER BY seq"
                )
            ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(upgrade) for _ in range(2)]
        for job in jobs:
            assert job.result() == [(1, _id(first)), (2, _id(second))]
    assert _on(cfg, ws, fp, kind) == old
    later = _judge(cfg, ws, kind, fp, "pass", 10)
    cleared = _on(cfg, ws, fp, kind)
    assert cleared and not cleared.stands and cleared.passed_id == _id(later)


@pytest.mark.parametrize("kind", ["evaluate", "visual"])
def test_lost_verdict_write_rolls_back_the_assignment_and_capture(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    row = _capture(cfg, ws, kind, fp, 100)
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute("""CREATE TRIGGER skip_verdict BEFORE INSERT ON capture_verdicts
                      BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(HarnessError) as error:
        _judge(cfg, ws, kind, fp, "fail", 200, rec=row)
    assert error.value.code == "review_verdict_not_recorded"
    with receipts.open_db(cfg, ws) as db:
        assert (
            db.execute("SELECT state FROM review_dispatches").fetchone()[0]
            == "dispatched"
        )
        capture = "walkthrough" if kind == "evaluate" else "visual"
        assert (
            db.execute(f"SELECT review_verdict FROM {capture}_receipts").fetchone()[0]
            == "pending"
        )
    assert _on(cfg, ws, fp, kind) is None


@pytest.mark.parametrize("kind", ["evaluate", "visual"])
def test_pruning_keeps_the_assignment_that_can_clear_a_rejection(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    clearing = _capture(cfg, ws, kind, fp, 10)
    rejected = _capture(cfg, ws, kind, fp, 20)
    _judge(cfg, ws, kind, fp, "pass", 30)
    _judge(cfg, ws, kind, fp, "fail", 40, rec=rejected)
    _judge(cfg, ws, kind, fp, "pass", 35, rec=clearing)
    before = _on(cfg, ws, fp, kind)
    assert before and not before.stands and before.passed_id == _id(clearing)
    capture = "walkthrough" if kind == "evaluate" else "visual"
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(f"DELETE FROM {capture}_receipts WHERE created_at<30")
        db.execute("DELETE FROM review_dispatches")
    assert _on(cfg, ws, fp, kind) == before
    own = receipts.tree_verdicts(
        cfg, ws, fp.repo_trees, producers=_produced_by(EVALUATOR.thread_id)
    )[kind, fp.repo]
    assert own.stands and own.rejected_id == _id(rejected) and not own.passed_id
    with receipts.open_db(cfg, ws, write=True) as db:
        greatest = db.execute("SELECT MAX(seq) FROM capture_verdicts").fetchone()[0]
        db.execute(f"DELETE FROM {capture}_receipts")
        db.execute("DELETE FROM review_dispatches")
        assert not db.execute("SELECT 1 FROM capture_verdicts").fetchone()
        assert not db.execute("SELECT 1 FROM review_dispatches").fetchone()
    _judge(cfg, ws, kind, fp, "fail", 1)
    with receipts.open_db(cfg, ws) as db:
        assert db.execute("SELECT seq FROM capture_verdicts").fetchone()[0] > greatest


def _test_item(
    cfg: paths.HarnessPaths,
    ws: Path,
    fp: receipts.TreeFingerprint,
    now: int,
    owner: radar.Actor = WRITER,
) -> str:
    """An item on the tree that needs one check and nothing else, proved by a passing receipt.

    The folder is no repository, so no run there can be a tested one that counts. The
    check is one that a person vouches for, on a run without tests.
    """
    wid = work.start_work(
        cfg,
        ws,
        owner,
        title=f"Checks {now}",
        offline=True,
        raw_files=["app.py"],
        now=now,
    )["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        owner,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checked", "proof_class": "manual"}],
        now=now,
    )
    proved = receipts.save_receipt(
        cfg,
        ws,
        owner,
        fingerprint=fp,
        targets=["app.py"],
        sensor_findings=[],
        steps=[{"name": "lint", "ok": True, "duration_ms": 5.0}],
        ok=True,
        duration_ms=10,
        run_tests=False,
        now=now,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        owner,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=proved["receipt_id"],
        ok=True,
        now=now,
    )
    return wid


def _decide(
    cfg: paths.HarnessPaths,
    ws: Path,
    wid: str,
    now: int,
    actor: radar.Actor = WRITER,
    **flags: Any,
) -> dict[str, Any]:
    return work.evaluate_completion_decision(
        cfg, ws, actor, work_id=wid, now=now, **flags
    )


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejected_tree_blocks_an_item_whatever_its_criteria_or_flags(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _test_item(cfg, ws, fp, 1000)
    assert _decide(cfg, ws, wid, 1010)["ok"]
    # Another item's evidence is rejected on the same tree. No flag asks for it here.
    rejected = _judge(cfg, ws, kind, fp, "fail", 1020)
    blocked = _decide(cfg, ws, wid, 1030)
    assert not blocked["ok"] and not blocked["certified_eligible"]
    stands = [r for r in blocked["reasons"] if r.startswith("evaluation_rejected:")]
    assert len(stands) == 1 and _id(rejected) in stands[0] and fp.repo in stands[0]
    # The line names the rejection, both ways it clears, and the way to close regardless.
    said = {"evaluate": "walkthrough evaluation", "visual": "visual review"}.get(
        kind, "code review"
    )
    assert (
        f"{said} {_id(rejected)} on {fp.repo} was rejected by claudeAgent" in stands[0]
    )
    of = "this item's files there" if kind == "review" else "it"
    ways = [
        f"until that tree changes or a newer independent {said} passes {of}.",
        f"`harness work done {wid} --unverified-close --reason ...`",
    ]
    if kind == "review":
        # What clears it comes first, then the close that does without.
        ways.insert(1, f"`harness consult --work-id {wid}`")
    where = [stands[0].find(way) for way in ways]
    assert -1 not in where and where == sorted(where), stands[0]
    assert blocked["satisfied_count"] == 1
    # Nobody is left holding an item that cannot be closed: the lower close stays open.
    refused = work.done_work(cfg, ws, WRITER, work_id=wid, now=1031)
    assert not refused["ok"] and stands[0] in refused["reasons"]
    # A newer independent pass of that kind on the tree lets the item through again.
    _judge(cfg, ws, kind, fp, "pass", 1040)
    assert _decide(cfg, ws, wid, 1050)["ok"]


def _sibling_pass(
    cfg: paths.HarnessPaths, ws: Path, kind: str, fp: receipts.TreeFingerprint, now: int
) -> dict[str, Any]:
    """A pass of this kind on the tree by another thread of the writer's own model family.

    The lead made the capture and asked for the verdict, so for the lead's own work
    it is the pass of an independent judge.
    """
    rec = _capture(cfg, ws, kind, fp, now, by=LEAD)
    assignment = receipts.create_review_dispatch(
        cfg,
        ws,
        LEAD,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        kind=kind,
        author_provider="claudeAgent",
        author_model=MODEL,
        target_provider="codex",
        target_model=GPT,
        receipt_id=rec.get("walkthrough_id") or rec.get("visual_id", ""),
        manifest_sha=rec.get("manifest_sha", receipts.review_manifest_sha(fp)),
        now=now,
    )
    who: dict[str, Any] = dict(
        reviewer_provider="codex",
        reviewer_model=GPT,
        reviewer_thread=SIBLING.thread_id,
        reviewer_run_id=f"run-{now}",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict="pass",
        now=now,
    )
    if kind == "review":
        return receipts.save_review_receipt(
            cfg,
            ws,
            SIBLING,
            fingerprint=fp,
            author_provider="",
            targets=["app.py"],
            **who,
        )
    who.update(caller_thread=SIBLING.thread_id, caller_provider="codex")
    if kind == "visual":
        return receipts.record_visual_review(cfg, ws, visual_id=rec["visual_id"], **who)
    return receipts.record_walkthrough_review(
        cfg, ws, walkthrough_id=rec["walkthrough_id"], **who
    )


@pytest.mark.parametrize("kind", KINDS)
def test_a_pass_by_the_owners_own_model_family_clears_nothing_for_its_item(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    fp = _live(ws, ["app.py"])
    mine = _test_item(cfg, ws, fp, 1000)
    theirs = _test_item(cfg, ws, fp, 1001, owner=LEAD)
    rejected = _judge(cfg, ws, kind, fp, "fail", 1010)
    passed = _sibling_pass(cfg, ws, kind, fp, 1020)
    # Where no item is asked about, it is the newest pass on the tree.
    assert _on(cfg, ws, fp, kind).passed_id == _id(passed)  # type: ignore[union-attr]
    # For the lead's item its reviewer is an independent judge: the rejection is cleared.
    assert _decide(cfg, ws, theirs, 1030, actor=LEAD)["ok"]
    # For the item of an owner of the reviewer's own family it clears nothing,
    blocked = _decide(cfg, ws, mine, 1030)
    assert [r for r in blocked["reasons"] if _id(rejected) in r]

    # and the same lookup the landing gates use decides the same when told the item.
    def standing(wid: str) -> receipts.TreeVerdict | None:
        return receipts.standing_rejection(
            cfg, ws, kind=kind, repo=fp.repo, tree_sha=fp.tree_sha, work_id=wid
        )

    if kind == "review":
        # Which files a pass was of decides here, and this lookup is not told them.
        with pytest.raises(HarnessError, match="review_needs_the_items_files"):
            standing(mine)
    else:
        held = standing(mine)
        assert held is not None and held.stands and held.passed_id == ""
        assert standing(theirs) is None
    # A judge of another family clears it for the writer's item.
    _judge(cfg, ws, kind, fp, "pass", 1040)
    assert _decide(cfg, ws, mine, 1050)["ok"]
    assert kind == "review" or standing(mine) is None


def test_screenshots_used_for_an_item_are_not_passed_by_its_own_producers(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The visual check of a landing, asked for an item by its ID or its ticket."""
    fp = _live(ws, ["app.py"])
    for owner, ticket in ((SIBLING, "DEMO-1"), (LEAD, "DEMO-2")):
        work.start_work(
            cfg,
            ws,
            owner,
            title=ticket,
            ticket_key=ticket,
            offline=True,
            raw_files=["app.py"],
            now=1000,
        )

    def one_screen(*_given: Any, **_named: Any) -> dict[str, Any]:
        """The change is on one screen, so a required review is one of that."""
        return {
            "affected_routes": [],
            "default_capture_routes": ["/"],
            "dynamic_routes": [],
            "default_view_traps": [],
            "ui_files_changed": ["app.py"],
        }

    monkeypatch.setattr(ui_proof, "analyze_ui_impact", one_screen)

    def refusals(work_id: str, now: int) -> str:
        gate = ui_proof.evaluate_visual_gate(
            cfg,
            ws,
            repo_key=fp.repo,
            tree_sha=fp.tree_sha,
            changed_files=["app.py"],
            require_review=True,
            work_id=work_id,
            now=now,
        )
        return " ".join(gate["reasons"])

    rejected = _judge(cfg, ws, "visual", fp, "fail", 1010)
    # The sibling passes a newer picture of the same tree, which the lead made.
    _sibling_pass(cfg, ws, "visual", fp, 1020)
    # For its own item, and for one of its model family, that is no independent pass.
    own = refusals("DEMO-1", 1021)
    assert rejected["visual_id"] in own and "lacks a matching independent review" in own
    # For nobody's item it is one.
    said = refusals("", 1021)
    assert rejected["visual_id"] not in said and "independent review" not in said
    # Where its reviewer has no part in the item the pass counts.
    said = refusals("DEMO-2", 1021)
    assert rejected["visual_id"] not in said and "independent review" not in said


def test_a_blocked_item_can_still_be_closed_as_unverified(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _test_item(cfg, ws, fp, 1000)
    _judge(cfg, ws, "review", fp, "fail", 1010, assigned=False)
    assert not work.done_work(cfg, ws, WRITER, work_id=wid, now=1020)["ok"]
    closed = work.done_work(
        cfg,
        ws,
        WRITER,
        work_id=wid,
        unverified_close=True,
        unverified_reason="Review asked for changes; superseded by the next item",
        now=1021,
    )
    assert closed["ok"] and closed["unverified_close"] and not closed["certified"]
    assert closed["status"] == "closed_unverified"


def test_a_pass_given_by_someone_with_a_hand_in_the_item_clears_nothing_for_it(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    theirs = _test_item(cfg, ws, fp, 1000)
    mine = _test_item(cfg, ws, fp, 1001, owner=EVALUATOR)
    rejected = _judge(cfg, ws, "evaluate", fp, "fail", 1010)
    # The evaluator later passes a walkthrough of some other item on this tree,
    # from a shell that has two IDs for it.
    monkeypatch.setenv("T3CODE_THREAD_ID", EVALUATOR.thread_id)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "evaluator-native")
    passed = _judge(cfg, ws, "evaluate", fp, "pass", 1020)
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    # For an item it has no hand in, that pass clears the rejection.
    assert _decide(cfg, ws, theirs, 1030)["ok"]
    # For the item it produced itself, its own pass clears nothing.
    blocked = _decide(cfg, ws, mine, 1030, actor=EVALUATOR)
    assert [r for r in blocked["reasons"] if rejected["walkthrough_id"] in r]
    # Under either of its IDs. And the pass is not offered as the newest one either.
    trees = {fp.repo: fp.tree_sha}
    for own in (EVALUATOR.thread_id, "evaluator-native"):
        seen = receipts.tree_verdicts(cfg, ws, trees, producers=_produced_by(own))
        assert seen["evaluate", fp.repo].stands
        assert seen["evaluate", fp.repo].passed_id == ""
    other = receipts.tree_verdicts(
        cfg, ws, trees, producers=_produced_by("somebody-else")
    )
    assert not other["evaluate", fp.repo].stands
    assert other["evaluate", fp.repo].passed_id == passed["walkthrough_id"]

    # The landing gate decides the same way when it is told the item, and names the
    # rejection even though the item has no walkthrough of its own.
    def gate(wid: str) -> dict[str, Any]:
        return ui_proof.evaluate_walkthrough_gate(
            cfg, ws, repo_key=fp.repo, tree_sha=fp.tree_sha, work_id=wid, now=1030
        )

    assert gate(theirs)["ok"] and gate("")["ok"]
    held = gate(mine)
    assert not held["ok"]
    assert held["reasons"][0] == (
        f"Earlier walkthrough evaluation {rejected['walkthrough_id']} on {fp.repo} was"
        " rejected by claudeAgent. It stands until that tree changes or a newer"
        " independent walkthrough evaluation passes it."
    )


def test_an_older_pass_of_the_item_does_not_beat_a_newer_rejection_of_its_tree(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    fp = _live(ws, ["app.py"])
    wid = work.start_work(
        cfg, ws, WRITER, title="Screen", offline=True, raw_files=["app.py"], now=1000
    )["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Looks right", "proof_class": "visual"}],
        now=1000,
    )
    shown = _judge(cfg, ws, "visual", fp, "pass", 1005)
    work.record_proof_attempt(
        cfg,
        ws,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="visual",
        evidence_ref=shown["visual_id"],
        ok=True,
        now=1006,
    )
    assert _decide(cfg, ws, wid, 1010, require_evaluator=False)["ok"]
    # Later a walkthrough of a second item on the same tree is rejected.
    other = _judge(cfg, ws, "evaluate", fp, "fail", 2004)
    blocked = _decide(cfg, ws, wid, 2005)
    assert not blocked["ok"]
    assert any(
        r.startswith("evaluation_rejected:") and other["walkthrough_id"] in r
        for r in blocked["reasons"]
    )
    # The lookup an item's own walkthrough goes through says the same.
    first = _capture(cfg, ws, "evaluate", fp, 3000, work_id=wid, contract_gen=1)
    _judge(cfg, ws, "evaluate", fp, "pass", 3001, rec=first)
    assert not _on(cfg, ws, fp, "evaluate").stands  # type: ignore[union-attr]
    _judge(cfg, ws, "evaluate", fp, "fail", 3002)
    found, reasons = receipts.lookup_fresh_walkthrough_receipt(
        cfg,
        ws,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        work_id=wid,
        contract_gen=1,
        require_evaluator=True,
        now=3003,
    )
    assert found is None
    assert any("It stands until that tree changes" in r for r in reasons), reasons


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=60,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(repo.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
        },
    )


def _two_repositories(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> tuple[Path, list[str], dict[str, str], str]:
    """A plain folder holding two repositories, and an item on files in both."""
    both = tmp_path / "container"
    for name, file in (("web", "index.tsx"), ("api", "main.py")):
        (both / name).mkdir(parents=True)
        (both / name / file).write_text("1\n")
        _git(both / name, "init", "-q")
        _git(both / name, "add", ".")
        _git(both / name, "commit", "-q", "-m", "base")
    files = ["web/index.tsx", "api/main.py"]
    _, _, trees = receipts.workspace_live_repo_trees(both, files)
    assert set(trees) == {"web", "api"}
    wid = work.start_work(
        cfg, both, WRITER, title="Both", offline=True, raw_files=files, now=1000
    )["item"]["id"]
    work.define_contract(
        cfg,
        both,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checked by hand", "proof_class": "manual"}],
        now=1000,
    )
    work.record_proof_attempt(
        cfg,
        both,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        candidate_sha=trees["web"],
        note="seen",
        ok=True,
        now=1001,
    )
    assert _decide(cfg, both, wid, 1002)["ok"]
    return both, files, trees, wid


def test_a_code_review_of_both_repositories_blocks_an_item_on_those_two(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    both, files, trees, wid = _two_repositories(cfg, tmp_path)
    # A review of files in two repositories is one verdict on each, and named once.
    reviewed = receipts.compute_tree_fingerprint(both, files)
    assert reviewed.repo == "api,web" and reviewed.repo_trees == trees
    given = tuple(files)
    rejected = _judge(cfg, both, "review", reviewed, "fail", 1010, given=given)
    blocked = _decide(cfg, both, wid, 1011)
    assert [
        r
        for r in blocked["reasons"]
        if r.startswith(
            f"evaluation_rejected: code review {rejected['review_id']} on api and web "
        )
    ]
    _judge(cfg, both, "review", reviewed, "pass", 1020, given=given)
    assert _decide(cfg, both, wid, 1021)["ok"]


def test_a_rejection_on_either_repository_blocks_the_item(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    both, files, trees, wid = _two_repositories(cfg, tmp_path)
    # The other repository's tree is rejected. The item's own evidence is on the first.
    api = replace(
        receipts.compute_tree_fingerprint(both, ["api/main.py"]),
        repo="api",
        tree_sha=trees["api"],
    )
    rejected = _judge(cfg, both, "review", api, "fail", 1010, given=("api/main.py",))
    blocked = _decide(cfg, both, wid, 1011)
    assert not blocked["ok"]
    assert [r for r in blocked["reasons"] if r.startswith("evaluation_rejected:")] == [
        r for r in blocked["reasons"] if rejected["review_id"] in r and " api " in r
    ]
    # A changed tree is a different tree: the rejection does not follow it.
    (both / "api" / "main.py").write_text("2\n")
    _, _, moved = receipts.workspace_live_repo_trees(both, files)
    assert moved["api"] != trees["api"] and moved["web"] == trees["web"]
    assert not [
        r
        for r in _decide(cfg, both, wid, 1012)["reasons"]
        if r.startswith("evaluation_rejected:")
    ]


def _container(tmp_path: Path, *names: str) -> Path:
    """A plain folder of repositories, each with one committed file, `main.py`."""
    root = tmp_path / "container"
    for name in names:
        (root / name).mkdir(parents=True)
        (root / name / "main.py").write_text("1\n")
        _git(root / name, "init", "-q")
        _git(root / name, "add", ".")
        _git(root / name, "commit", "-q", "-m", "base")
    return root


def _on_files(cfg: paths.HarnessPaths, root: Path, files: list[str], now: int) -> str:
    """An item on these files that an entry made by hand proves."""
    wid = work.start_work(
        cfg, root, WRITER, title=f"On {files}", offline=True, raw_files=files, now=now
    )["item"]["id"]
    criterion = {"code": "AC-1", "text": "Looked at", "proof_class": "manual"}
    work.define_contract(cfg, root, WRITER, work_id=wid, criteria=[criterion], now=now)
    work.record_proof_attempt(
        cfg,
        root,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        candidate_sha=receipts.workspace_live_repo_trees(root, files)[1],
        note="seen",
        ok=True,
        now=now,
    )
    return wid


def _reviewed(
    cfg: paths.HarnessPaths, root: Path, given: list[str], verdict: str, now: int
) -> str:
    """The ID of an assigned code review of these paths, recorded with them."""
    fp = receipts.compute_tree_fingerprint(root, given)
    assignment = receipts.create_review_dispatch(
        cfg,
        root,
        WRITER,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        author_provider="codex",
        target_provider="claudeAgent",
        target_model=MODEL,
        manifest_sha=receipts.review_manifest_sha(fp),
        now=now,
    )
    return receipts.save_review_receipt(
        cfg,
        root,
        EVALUATOR,
        fingerprint=fp,
        author_provider="",
        reviewer_provider="claudeAgent",
        reviewer_model=MODEL,
        reviewer_thread=EVALUATOR.thread_id,
        reviewer_run_id=f"run-{now}",
        dispatch_id=assignment["dispatch_id"],
        require_independent=True,
        verdict=verdict,
        targets=given,
        now=now,
    )["review_id"]


def _held(
    cfg: paths.HarnessPaths, root: Path, wid: str, now: int
) -> tuple[list[str], str]:
    """The reviews whose rejection holds the item, and the review that evaluates it."""
    decided = _decide(cfg, root, wid, now)
    held = [r for r in decided["reasons"] if r.startswith("evaluation_rejected:")]
    # A rejection holds the item, or the item closes. A changed tree is not the one the
    # entry by hand was made for, and says so.
    others = [r for r in decided["reasons"] if "does not match target tree" not in r]
    assert others == held and decided["ok"] == (not decided["reasons"])
    return (
        [r.split("code review ")[1].split()[0] for r in held],
        decided["certification"]["basis"]["evaluation"]["id"],
    )


API, WEB, LIB = "api/main.py", "web/main.py", "lib/main.py"


def test_a_review_of_several_repositories_is_a_verdict_on_each_of_them(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web", "lib")
    items = {
        name: _on_files(cfg, root, files, 1000 + n)
        for n, (name, files) in enumerate(
            {"api": [API], "web": [WEB], "lib": [LIB], "both": [API, WEB]}.items()
        )
    }

    def state(now: int) -> dict[str, tuple[list[str], str]]:
        return {name: _held(cfg, root, wid, now) for name, wid in items.items()}

    # A rejection stands for every item that touches one of the review's repositories,
    # and is named once for an item in both.
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)
    assert state(1011) == {
        "api": ([rejected], ""),
        "web": ([rejected], ""),
        "lib": ([], ""),
        "both": ([rejected], ""),
    }
    # A pass clears it repository by repository, and evaluates the item it covers.
    on_api = _reviewed(cfg, root, [API], "pass", 1020)
    assert state(1021) == {
        "api": ([], on_api),
        "web": ([rejected], ""),
        "lib": ([], ""),
        "both": ([rejected], ""),
    }
    # Two passes, one for each repository, clear it. Nobody judged the item in both.
    on_web = _reviewed(cfg, root, [WEB], "pass", 1030)
    assert state(1031) == {
        "api": ([], on_api),
        "web": ([], on_web),
        "lib": ([], ""),
        "both": ([], ""),
    }
    # One review of all three evaluates every item on the trees it was given.
    every = _reviewed(cfg, root, [API, WEB, LIB], "pass", 1040)
    assert state(1041) == {name: ([], every) for name in items}
    # A changed tree is another tree, for that repository alone.
    (root / "web/main.py").write_text("2\n")
    after = state(1042)
    assert after["api"] == ([], every) and after["lib"] == ([], every)
    assert after["web"] == ([], "") and after["both"] == ([], "")


def test_a_pass_that_leaves_out_a_file_in_one_repository_evaluates_nothing(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    (root / "api/other.py").write_text("1\n")
    _git(root / "api", "add", ".")
    _git(root / "api", "commit", "-q", "-m", "another file")
    wid = _on_files(cfg, root, [API, "api/other.py"], 1000)
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)
    # A rejection is about the tree, whatever its paths were.
    assert _held(cfg, root, wid, 1011) == ([rejected], "")
    # What clears it for an item is about the item's files. This pass left one out.
    _reviewed(cfg, root, [API, WEB], "pass", 1020)
    assert _held(cfg, root, wid, 1021) == ([rejected], "")
    whole = _reviewed(cfg, root, ["api", WEB], "pass", 1030)
    assert _held(cfg, root, wid, 1031) == ([], whole)


def _two_files(tmp_path: Path) -> Path:
    """One repository beside another, with a second committed file, `other.py`."""
    root = _container(tmp_path, "api", "web")
    (root / "api/other.py").write_text("1\n")
    _git(root / "api", "add", ".")
    _git(root / "api", "commit", "-q", "-m", "another file")
    return root


OTHER = "api/other.py"


def test_a_writer_held_by_a_review_of_other_files_is_told_what_clears_it(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _two_files(tmp_path)
    theirs = _on_files(cfg, root, [API], 1000)
    mine = _on_files(cfg, root, [OTHER], 1001)
    # A verdict is about the tree: in a shared checkout it holds every item there.
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)
    assert _held(cfg, root, theirs, 1011) == ([rejected], "")
    line = (
        f"evaluation_rejected: code review {rejected} on api was rejected by"
        " claudeAgent. It stands until that tree changes or a newer independent code"
        " review passes this item's files there."
    )
    ask = " Ask for a code review of its files: `harness consult --work-id"
    close = " To close the item as it is: `harness work done"
    elsewhere = (
        " It was given other files than this item's, and it is a verdict on the whole"
        " tree."
    )
    seen = _decide(cfg, root, mine, 1012, on_screen=True)
    assert seen["reasons"] == [
        f"{line}{elsewhere}{ask} {mine}`.{close} {mine} --unverified-close"
        " --reason ...`."
    ]
    # Whose files they were is for the screen of the command, and in no record.
    assert seen["rejected_reviews"] == {
        rejected: {"given": [API, WEB], "asked_for_by": "writer", "summary": ""}
    }
    kept = _decide(cfg, root, mine, 1012)
    assert kept["rejected_reviews"] == {} and API not in json.dumps(kept)
    # The one whose files they were is not told that they were somebody else's.
    (told,) = _decide(cfg, root, theirs, 1012)["reasons"]
    assert elsewhere not in told and f"{ask} {theirs}`." in told


def test_a_pass_lifts_no_rejection_of_a_file_it_did_not_look_at(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _two_files(tmp_path)
    theirs = _on_files(cfg, root, [API], 1000)
    mine = _on_files(cfg, root, [OTHER], 1001)
    rejected = _reviewed(cfg, root, [API], "changes_requested", 1010)
    # A pass of my file frees my item, and theirs stays held.
    on_mine = _reviewed(cfg, root, [OTHER], "pass", 1020)
    assert _held(cfg, root, mine, 1021) == ([], on_mine)
    assert _held(cfg, root, theirs, 1021) == ([rejected], "")
    # A pass of their file frees theirs. It is newer, and takes nothing from mine.
    on_theirs = _reviewed(cfg, root, [API], "pass", 1030)
    assert _held(cfg, root, theirs, 1031) == ([], on_theirs)
    assert _held(cfg, root, mine, 1031) == ([], on_mine)
    # A pass that says nothing of what it was given was of no file.
    again = _reviewed(cfg, root, [API], "changes_requested", 1040)
    silent = _reviewed(cfg, root, [API], "pass", 1050)
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute(
            "UPDATE review_receipts SET targets_json=NULL WHERE review_id=?", (silent,)
        )
    assert _held(cfg, root, theirs, 1051) == ([again], "")


def test_an_item_that_names_no_files_is_cleared_by_no_pass(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api")
    wid = _on_files(cfg, root, [], 1000)
    rejected = _reviewed(cfg, root, [API], "changes_requested", 1010)
    _reviewed(cfg, root, ["api"], "pass", 1020)
    # It has nothing a pass could cover. Covering nothing is not covering everything.
    assert _held(cfg, root, wid, 1021) == ([rejected], "")
    (told,) = _decide(cfg, root, wid, 1021)["reasons"]
    assert (
        " This item names no files, so no code review can be shown to cover it. Record"
        f" them with `harness work verify {wid} --files <paths>`, then ask for a code"
        f" review of them: `harness consult --work-id {wid} -- <paths>`." in told
    )


def test_a_file_in_no_repository_leaves_the_item_without_an_evaluation(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    (root / "notes.md").write_text("beside the repositories\n")
    wid = _on_files(cfg, root, [API], 1000)
    # An item of today cannot be given such a file. An older build's could.
    with work.open_db(cfg, root, write=True) as db:
        db.execute(
            "UPDATE work_items SET files_json=? WHERE id=?",
            (json.dumps([API, "notes.md"]), wid),
        )
    beside = _on_files(cfg, root, [WEB], 1001)
    given = [API, WEB, "notes.md"]
    rejected = _reviewed(cfg, root, given, "changes_requested", 1010)
    assert _held(cfg, root, wid, 1011) == ([rejected], "")
    passed = _reviewed(cfg, root, given, "pass", 1020)
    # The other item's file is in a tree the review passed.
    assert _held(cfg, root, beside, 1021) == ([], passed)
    # No tree holds the note: it can change after the review and nothing would show it.
    (root / "notes.md").write_text("changed since\n")
    assert _held(cfg, root, wid, 1022) == ([], "")
    assert _decide(cfg, root, wid, 1022)["certification"]["reasons"][-1] == (
        "evaluation_does_not_cover: a file of the item lies in no repository, so nothing"
        " shows that it is still as a review saw it. The item closes as verified. To"
        " have the work certified, start a fresh item for its files that lie in a"
        " repository."
    )


def test_a_repository_that_holds_another_has_its_own_files_reviewed(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api")
    (root / "main.py").write_text("1\n")
    (root / ".gitignore").write_text("/api/\n")
    _git(root, "init", "-q")
    _git(root, "add", "main.py", ".gitignore")
    _git(root, "commit", "-q", "-m", "base")
    # The folder's own repository goes by the folder's name, which no path begins with.
    placed = receipts.files_by_repository(root, ["main.py", API])
    assert placed == {root.name: ["main.py"], "api": [API]}
    wid = _on_files(cfg, root, ["main.py", API], 1000)
    rejected = _reviewed(cfg, root, ["main.py"], "changes_requested", 1010)
    _reviewed(cfg, root, [API], "pass", 1020)
    assert _held(cfg, root, wid, 1021) == ([rejected], "")
    # A pass of the item's file there clears it, and one of all its files evaluates it.
    _reviewed(cfg, root, ["main.py"], "pass", 1030)
    assert _held(cfg, root, wid, 1031) == ([], "")
    whole = _reviewed(cfg, root, ["main.py", API], "pass", 1040)
    assert _held(cfg, root, wid, 1041) == ([], whole)


def test_two_reviews_of_the_parts_clear_an_item_and_do_not_evaluate_it(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    wid = _on_files(cfg, root, [API, WEB], 1000)
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)
    _reviewed(cfg, root, [API], "pass", 1020)
    (told,) = _decide(cfg, root, wid, 1021)["reasons"]
    # The pass covers the item's files in one repository: the other still holds it.
    assert f"code review {rejected} on web was rejected" in told
    _reviewed(cfg, root, [WEB], "pass", 1030)
    decided = _decide(cfg, root, wid, 1031)
    assert decided["ok"] and decided["certification"]["state"] == "verified"
    assert decided["certification"]["reasons"][-1] == (
        "evaluation_in_parts: this item's files in api and in web were passed by"
        " separate code reviews, and none of them judged the item as a whole. One"
        " review of all its files evaluates it. Ask for a code review of its files:"
        f" `harness consult --work-id {wid}`."
    )


def test_a_pass_of_the_whole_item_ends_with_a_rejection_of_one_part(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    wid = _on_files(cfg, root, [API, WEB], 1000)
    whole = _reviewed(cfg, root, [API, WEB], "pass", 1010)
    assert _held(cfg, root, wid, 1011) == ([], whole)
    rejected = _reviewed(cfg, root, [API], "changes_requested", 1020)
    assert _held(cfg, root, wid, 1021) == ([rejected], "")
    # The part passes again. Nobody has judged the whole since it was rejected.
    _reviewed(cfg, root, [API], "pass", 1030)
    assert _held(cfg, root, wid, 1031) == ([], "")
    again = _reviewed(cfg, root, [API, WEB], "pass", 1040)
    assert _held(cfg, root, wid, 1041) == ([], again)


def test_what_an_older_build_stored_means_what_it_meant(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    both = _on_files(cfg, root, [API, WEB], 1000)
    alone = _on_files(cfg, root, [API], 1001)
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)

    def as_the_older_build_left_it() -> None:
        with receipts.open_db(cfg, root, write=True) as db:
            db.execute("UPDATE review_receipts SET by_repository=0")
            db.execute("DELETE FROM review_trees")

    # It knows only the two together: the item on exactly those two, and no other.
    as_the_older_build_left_it()
    assert _held(cfg, root, both, 1011) == ([rejected], "")
    assert _held(cfg, root, alone, 1011) == ([], "")
    # A pass of this build clears it where it covers the item, in one order with it,
    whole = _reviewed(cfg, root, [API, WEB], "pass", 1020)
    assert _held(cfg, root, both, 1021) == ([], whole)
    assert _held(cfg, root, alone, 1021) == ([], whole)
    # and a pass of that build clears a rejection of this one the same way.
    again = _reviewed(cfg, root, [API, WEB], "changes_requested", 1030)
    assert _held(cfg, root, both, 1031) == ([again], "")
    passed = _reviewed(cfg, root, [API, WEB], "pass", 1040)
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute(
            "UPDATE review_receipts SET by_repository=0 WHERE review_id=?", (passed,)
        )
        db.execute("DELETE FROM review_trees WHERE review_id=?", (passed,))
    assert _held(cfg, root, alone, 1041)[0] == [again]
    # That build prunes its own table only. What it leaves behind is no verdict. It did
    # so in a store that did not have the rule on the order yet.
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute("DROP TRIGGER review_receipts_go_in_order")
        db.execute("DELETE FROM review_receipts WHERE review_id=?", (again,))
    assert _held(cfg, root, alone, 1042) == ([], whole)


def test_a_repository_with_a_comma_in_its_name_is_one_repository(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "we,b")
    files = [API, "we,b/main.py"]
    wid = _on_files(cfg, root, files, 1000)
    # One review was given both, and passes both. It is no pass in parts.
    rejected = _reviewed(cfg, root, files, "changes_requested", 1001)
    assert _held(cfg, root, wid, 1002) == ([rejected], "")
    together = _reviewed(cfg, root, files, "pass", 1003)
    assert _held(cfg, root, wid, 1004) == ([], together)
    # What is said of the first alone is answered by a pass of it alone.
    one = _reviewed(cfg, root, [API], "changes_requested", 1005)
    assert _held(cfg, root, wid, 1006)[0] == [one]
    _reviewed(cfg, root, [API], "pass", 1007)
    assert _held(cfg, root, wid, 1008)[0] == []


def _remove_old(cfg: paths.HarnessPaths, root: Path, now: int) -> tuple[list[str], int]:
    """What is left once the rows past their days are removed: the reviews, and their rows by repository."""
    with receipts.open_db(cfg, root, write=True) as db:
        receipts._prune_conn(db, now=now)  # pyright: ignore[reportPrivateUsage]
        left = db.execute("SELECT review_id FROM review_receipts ORDER BY rowid")
        rows = db.execute("SELECT COUNT(*) FROM review_trees").fetchone()[0]
        return [r["review_id"] for r in left], rows


@pytest.mark.parametrize("pass_of", ["this build", "an older build"])
def test_a_rejection_is_not_removed_before_the_pass_it_followed(
    cfg: paths.HarnessPaths, tmp_path: Path, pass_of: str
) -> None:
    root = _container(tmp_path, "api", "web")
    wid = _on_files(cfg, root, [API], 40 * DAY)
    passed = _reviewed(cfg, root, [API], "pass", 40 * DAY)
    if pass_of == "an older build":
        with receipts.open_db(cfg, root, write=True) as db:
            db.execute("UPDATE review_receipts SET by_repository=0")
            db.execute("DELETE FROM review_trees")
    # The clock steps back two days, and then the same tree is rejected.
    rejected = _reviewed(cfg, root, [API], "changes_requested", 38 * DAY)
    assert _held(cfg, root, wid, 40 * DAY) == ([rejected], "")
    # By its own time the rejection is past its thirty days first. The pass is not.
    assert _remove_old(cfg, root, 69 * DAY)[0] == [passed, rejected]
    assert _held(cfg, root, wid, 40 * DAY) == ([rejected], "")
    # Once the pass is past them too, both go, and nothing by repository stays behind.
    assert _remove_old(cfg, root, 71 * DAY) == ([], 0)


@pytest.mark.parametrize("limit", ["days", "number"])
@pytest.mark.parametrize("kind", ["evaluate", "visual"])
@pytest.mark.parametrize("old_first", [False, True])
def test_a_rejected_capture_can_go_but_its_verdict_stays_for_the_pass(
    cfg: paths.HarnessPaths,
    ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    limit: str,
    old_first: bool,
) -> None:
    table, key, prune = (
        ("visual_receipts", "visual_id", receipts._prune_visual_receipts)  # pyright: ignore[reportPrivateUsage]
        if kind == "visual"
        else (
            "walkthrough_receipts",
            "walkthrough_id",
            receipts._prune_walkthrough_receipts,  # pyright: ignore[reportPrivateUsage]
        )
    )

    def left(day: int) -> list[str]:
        with receipts.open_db(cfg, ws, write=True) as db:
            for old in (old_first, not old_first):
                if old:
                    # The older build removed the expired/overflow rows in this statement.
                    if limit == "days" or day == 72:
                        stale = db.execute(
                            f"SELECT {key} FROM {table} WHERE created_at < ?",
                            ((day - receipts.RETENTION_DAYS) * DAY,),
                        ).fetchall()
                    else:
                        stale = db.execute(
                            f"SELECT {key} FROM {table} ORDER BY created_at DESC LIMIT -1 OFFSET 1"
                        ).fetchall()
                    db.execute(
                        f"DELETE FROM {table} WHERE {key} IN (SELECT value FROM json_each(?))",
                        (json.dumps([r[0] for r in stale]),),
                    )
                else:
                    prune(db, cfg, ws, now=day * DAY)
            rows = db.execute(f"SELECT {key} FROM {table} ORDER BY created_at")
            return [r[key] for r in rows]

    fp = _live(ws, ["app.py"])
    # A rejection on a tree where nothing was passed has nothing to be compared with.
    alone = _live(ws, ["app.py", "other.py"])
    alone = replace(alone, tree_sha="c" * 40, repo_trees={alone.repo: "c" * 40})
    _judge(cfg, ws, kind, alone, "fail", 39 * DAY)
    earliest, first, second = (
        _capture(cfg, ws, kind, fp, day * DAY) for day in (38, 40, 41)
    )
    _judge(cfg, ws, kind, fp, "fail", 41 * DAY + 1, rec=earliest)
    # The newer capture is passed. Then the older one is looked at again, and rejected.
    _judge(cfg, ws, kind, fp, "pass", 42 * DAY, rec=second)
    _judge(cfg, ws, kind, fp, "fail", 43 * DAY, rec=first)
    assert _on(cfg, ws, fp, kind).stands  # type: ignore[union-attr]
    now = 71
    if limit == "number":
        now = 44
        for name in ("MAX_VISUAL_RECEIPTS", "MAX_WALKTHROUGH_RECEIPTS"):
            monkeypatch.setattr(receipts, name, 1)
    assert left(now) == [_id(second)]
    seen = _on(cfg, ws, fp, kind)
    assert seen and seen.stands and seen.rejected_id == _id(first)
    assert seen.passed_id == _id(second)
    assert _on(cfg, ws, alone, kind) is None
    monkeypatch.undo()
    assert left(72) == []
    assert _on(cfg, ws, fp, kind) is None


def test_reviews_go_after_their_days_and_take_their_repositories_along(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    _on_files(cfg, root, [API, WEB], 1)
    first, second, third = (
        _reviewed(cfg, root, [API, WEB], "pass", day * DAY) for day in (1, 2, 3)
    )
    assert _remove_old(cfg, root, 31 * DAY) == ([first, second, third], 6)
    # On the thirtieth day a row is still there.
    assert _remove_old(cfg, root, 32 * DAY) == ([second, third], 4)
    # An older build removes its own table's row and leaves the ones by repository.
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute("DELETE FROM review_receipts WHERE review_id=?", (second,))
    assert _remove_old(cfg, root, 32 * DAY) == ([third], 2)


def test_a_landing_finds_the_review_that_also_held_another_repository(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = _container(tmp_path, "api", "web")
    trees = receipts.compute_tree_fingerprint(root, [API, WEB]).repo_trees

    def newest(repo: str) -> tuple[str, bool]:
        found = receipts.latest_review_receipt(
            cfg, root, repo=repo, tree_sha=trees[repo]
        )
        return (found["review_id"], found["authenticated"]) if found else ("", False)

    assert newest("api") == ("", False)
    both = _reviewed(cfg, root, [API, WEB], "pass", 1010)
    assert newest("api") == newest("web") == (both, True)
    alone = _reviewed(cfg, root, [API], "changes_requested", 1010)
    assert newest("api") == (alone, True) and newest("web") == (both, True)


def test_a_pass_that_no_longer_holds_in_full_does_not_clear_a_rejection_for_its_own_item(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    fp = _live(ws, ["app.py"])
    wid = work.start_work(
        cfg, ws, WRITER, title="Flow", offline=True, raw_files=["app.py"], now=1000
    )["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Live check", "proof_class": "walkthrough"}],
        now=1000,
    )
    scope = dict(work_id=wid, contract_gen=1)
    _judge(cfg, ws, "evaluate", fp, "fail", 1010, **scope)
    passed = _judge(cfg, ws, "evaluate", fp, "pass", 1020, **scope)

    def lookup() -> list[str]:
        return receipts.lookup_fresh_walkthrough_receipt(
            cfg, ws, repo=fp.repo, tree_sha=fp.tree_sha, now=1030, **scope
        )[1]

    assert not [r for r in lookup() if "rejected" in r]
    # The evaluator then takes part in the item. Its pass no longer holds, so it clears nothing.
    work.record_proof_attempt(
        cfg,
        ws,
        EVALUATOR,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="walkthrough",
        evidence_ref=passed["walkthrough_id"],
        ok=True,
        allow_cross_thread=True,
        now=1025,
    )
    assert any("It stands until that tree changes" in r for r in lookup())
    # For another item the pass still reads as recorded: one read cannot follow every item.
    assert not _on(cfg, ws, fp, "evaluate").stands  # type: ignore[union-attr]


def test_a_store_an_older_build_wrote_still_shows_its_rejections(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    fp = _live(ws, ["app.py"])
    rejected = {kind: _judge(cfg, ws, kind, fp, "fail", 100) for kind in KINDS}
    for kind in KINDS:
        _judge(cfg, ws, kind, fp, "pass", 200)
    # The assignment and review tables as a build before the independence checks made them.
    db = sqlite3.connect(receipts.db_path(cfg, ws))
    try:
        for table, column in (
            ("review_dispatches", "evaluator_identity_source"),
            ("review_receipts", "authenticated"),
            ("review_receipts", "dispatch_id"),
        ):
            db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for index in ("walkthrough_verdicts", "visual_verdicts", "review_verdicts"):
            db.execute(f"DROP INDEX {index}")
        db.commit()
    finally:
        db.close()
    # Read without migrating: every rejection is found, and no pass of that build clears one.
    seen = receipts.tree_verdicts(cfg, ws, {fp.repo: fp.tree_sha})
    assert {kind: seen[kind, fp.repo].rejected_id for kind in KINDS} == {
        kind: _id(rejected[kind]) for kind in KINDS
    }
    assert all(v.stands and not v.passed_id for v in seen.values())
    # A store from before captures existed has no such tables: its reviews are still read.
    db = sqlite3.connect(receipts.db_path(cfg, ws))
    try:
        db.execute("DROP TABLE walkthrough_receipts")
        db.execute("DROP TABLE visual_receipts")
        db.commit()
    finally:
        db.close()
    older = receipts.tree_verdicts(cfg, ws, {fp.repo: fp.tree_sha})
    assert set(older) == {("review", fp.repo)} and older["review", fp.repo].stands


def test_the_read_costs_the_same_for_any_number_of_repositories_and_verdicts(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    for kind in KINDS:
        _judge(cfg, ws, kind, fp, "fail", 100)
    connect = sqlite3.connect

    def measure(trees: dict[str, str]) -> tuple[int, int, int]:
        opened: list[int] = []
        statements: list[str] = []
        steps = [0]

        def step() -> int:
            steps[0] += 1
            return 0

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            db.set_progress_handler(step, 1)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            found = receipts.tree_verdicts(cfg, ws, trees)
        assert {v.rejected_id != "" for v in found.values()} == {True}
        assert len(found) == 3
        return len(opened), len(statements), steps[0]

    one = measure({fp.repo: fp.tree_sha})
    # A thousand repositories in one item: the same connection and statements.
    many = measure(
        {fp.repo: fp.tree_sha, **{f"repo-{n}": "e" * 40 for n in range(1_000)}}
    )
    assert many[:2] == one[:2]
    # A thousand more rejections and passes on the one tree: the same work inside the statements.
    numbers = json.dumps(list(range(1, 1001)))
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            """INSERT INTO walkthrough_receipts(walkthrough_id,repo,tree_sha,targets_hash,
                 policy_hash,review_verdict,created_at,updated_at,attempt_seq)
               SELECT 'old-'||value,?,?,'t','p',
                 CASE WHEN value%2 THEN 'fail' ELSE 'pass' END,1,1+value%50,value
               FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
        db.execute(
            """INSERT INTO visual_receipts(visual_id,repo,tree_sha,targets_hash,
                 policy_hash,review_verdict,created_at,updated_at)
               SELECT 'old-'||value,?,?,'t','p',
                 CASE WHEN value%2 THEN 'fail' ELSE 'pass' END,1,1+value%50
               FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
        db.execute(
            """INSERT INTO review_receipts(review_id,repo,tree_sha,targets_hash,
                 author_provider,reviewer_provider,verdict,created_at)
               SELECT 'old-'||value,?,?,'t','codex','claudeAgent',
                 CASE WHEN value%2 THEN 'fail' ELSE 'pass' END,1+value%50
               FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
    grown = measure({fp.repo: fp.tree_sha})
    assert grown[:2] == one[:2]
    print(
        "connections, statements, VM steps at 1 and at 1,001 verdicts per kind:",
        one,
        grown,
    )
    assert grown[2] <= one[2] * 2


def _traced(
    monkeypatch: pytest.MonkeyPatch, call: Any
) -> tuple[Any, tuple[int, int], int]:
    """The call's answer, its connections and statements, and the work inside them."""
    connect = sqlite3.connect
    opened: list[int] = []
    statements: list[str] = []
    steps = [0]

    def step() -> int:
        steps[0] += 1
        return 0

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(1)
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        db.set_progress_handler(step, 1)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", trace)
        answer = call()
    return answer, (len(opened), len(statements)), steps[0]


def test_reviews_of_several_repositories_cost_the_same_however_many_there_are(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _container(tmp_path, "api", "web")
    fp = receipts.compute_tree_fingerprint(root, [API, WEB])
    judged = {fp.repo: fp.tree_sha, **fp.repo_trees}
    lies_in = receipts.files_by_repository(root, [API, WEB])
    rejected = _reviewed(cfg, root, [API, WEB], "changes_requested", 1010)
    passed = _reviewed(cfg, root, [API, WEB], "pass", 1020)

    def read() -> dict[tuple[str, str], receipts.TreeVerdict]:
        return receipts.tree_verdicts(cfg, root, judged, files=lies_in)

    def answer(seen: dict[tuple[str, str], receipts.TreeVerdict]) -> None:
        for repo in judged:
            one = seen["review", repo]
            assert not one.stands and one.evaluated_id == passed
            assert one.rejected_id == (rejected if repo in fp.repo_trees else "")

    few = _traced(monkeypatch, read)
    answer(few[0])
    # A thousand reviews of the same two trees from before these, and a thousand other
    # repositories that the one that counts was given as well.
    numbers = json.dumps(list(range(1, 1001)))
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO review_receipts(rowid,review_id,repo,tree_sha,targets_hash,
                 author_provider,reviewer_provider,verdict,created_at,by_repository)
               SELECT -value,'old-'||value,?,?,'t','codex','claudeAgent',
                 CASE WHEN value%2 THEN 'fail' ELSE 'pass' END,1,1 FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
        db.execute(
            """INSERT INTO review_trees(seq,review_id,repo,tree_sha,verdict,
                 cross_provider,created_at)
               SELECT 2*r.rowid-t.key,r.review_id,json_extract(t.value,'$[0]'),
                 json_extract(t.value,'$[1]'),r.verdict,1,1
                 FROM review_receipts r, json_each(?) t WHERE r.rowid<0""",
            (json.dumps(sorted(fp.repo_trees.items())),),
        )
        db.execute(
            """INSERT INTO review_trees(review_id,repo,tree_sha,verdict,cross_provider,
                 created_at) SELECT ?,'more-'||value,?,'pass',1,1020 FROM json_each(?)""",
            (passed, "e" * 40, numbers),
        )
    many = _traced(monkeypatch, read)
    answer(many[0])
    assert many[1] == few[1] and many[2] <= few[2] + 200
    # What does grow: a newer pass that was given one of the two only is stepped over.
    with receipts.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO review_receipts(review_id,repo,tree_sha,targets_hash,
                 author_provider,reviewer_provider,verdict,created_at,by_repository)
               SELECT 'new-'||value,'api',?,'t','codex','claudeAgent','pass',2000,1
                 FROM json_each(?)""",
            (fp.repo_trees["api"], numbers),
        )
        db.execute(
            """INSERT INTO review_trees(review_id,repo,tree_sha,verdict,cross_provider,
                 created_at)
               SELECT review_id,repo,tree_sha,verdict,1,created_at FROM review_receipts
                WHERE review_id LIKE 'new-%'"""
        )
    over = _traced(monkeypatch, read)
    answer(over[0])
    assert over[1] == few[1] and over[2] <= many[2] + 1_000 * 200
    print("reads, VM steps at 2, 1,002 and 2,002 reviews:", few[1:], many[1:], over[1:])

    # Recording one costs the same statements for one repository and for a thousand.
    def record(trees: dict[str, str]) -> Any:
        repo, tree = receipts.tree_subject(trees)
        given = replace(fp, repo=repo, tree_sha=tree, repo_trees=trees)
        return lambda: receipts.save_review_receipt(
            cfg,
            root,
            EVALUATOR,
            fingerprint=given,
            author_provider="codex",
            reviewer_provider="claudeAgent",
            now=3000,
        )

    one = _traced(monkeypatch, record({"api": "a" * 40}))
    wide = _traced(monkeypatch, record({f"r{n}": "a" * 40 for n in range(1_000)}))
    assert wide[1] == one[1]
    print("recording, at 1 and at 1,000 repositories:", one[1], wide[1])


def test_the_decision_reads_the_same_however_many_ids_had_a_hand_in_the_item(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _test_item(cfg, ws, fp, 1000)
    rejected = _judge(cfg, ws, "evaluate", fp, "fail", 1010)
    counted = _judge(cfg, ws, "evaluate", fp, "pass", 1020)

    def decide() -> dict[str, Any]:
        return _decide(cfg, ws, wid, 1030)

    few = _traced(monkeypatch, decide)
    assert few[0]["ok"]
    numbers = json.dumps(list(range(1, 1001)))
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            """INSERT INTO work_producers(work_id,thread_id,provider,model,role)
               SELECT ?,'alias-'||value,'codex','gpt-test-1','owner' FROM json_each(?)""",
            (wid, numbers),
        )
    many = _traced(monkeypatch, decide)
    assert many[0]["ok"] and many[1] == few[1]
    # Any one of the thousand is a hand in the item: a pass it gave clears nothing.
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE review_dispatches SET reviewer_ids_json=? WHERE receipt_id=?",
            (json.dumps(["evaluator", "alias-1000"]), counted["walkthrough_id"]),
        )
    blocked = decide()
    assert [r for r in blocked["reasons"] if rejected["walkthrough_id"] in r]
    print("decision connections and statements at 3 and at 1,003 IDs:", few[1], many[1])


def test_only_the_passes_an_items_own_hands_gave_add_to_the_read(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    _judge(cfg, ws, "evaluate", fp, "fail", 100)
    counted = _judge(cfg, ws, "evaluate", fp, "pass", 200)

    def read() -> receipts.TreeVerdict:
        return receipts.tree_verdicts(
            cfg, ws, {fp.repo: fp.tree_sha}, producers=_produced_by("insider")
        )["evaluate", fp.repo]

    none = _traced(monkeypatch, read)
    # A thousand newer passes on this tree, every one given by a hand in the item.
    numbers = json.dumps(list(range(1, 1001)))
    with receipts.open_db(cfg, ws, write=True) as db:
        db.execute(
            """INSERT INTO review_dispatches(dispatch_id,kind,receipt_id,repo,tree_sha,
                 manifest_sha,author_provider,target_provider,state,reviewer_thread,
                 verdict,created_at,evaluator_identity_source,reviewer_ids_json)
               SELECT 'own-'||value,'evaluate','own-'||value,?,?,'m','codex','claudeAgent',
                 'completed','insider','pass',1,'self_declared','["insider"]'
               FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
        db.execute(
            """INSERT INTO walkthrough_receipts(walkthrough_id,repo,tree_sha,targets_hash,
                 policy_hash,review_verdict,cross_provider,dispatch_id,manifest_sha,
                 created_at,updated_at,attempt_seq)
               SELECT 'own-'||value,?,?,'t','p','pass',1,'own-'||value,'m',1,5000+value,value
               FROM json_each(?)""",
            (fp.repo, fp.tree_sha, numbers),
        )
    thousand = _traced(monkeypatch, read)
    # The newest pass that counts is still found, in the same connection and statements.
    for seen in (none, thousand):
        assert not seen[0].stands and seen[0].passed_id == counted["walkthrough_id"]
    assert thousand[1] == none[1]
    # The one thing that grows: the read steps over each pass the item's own hands gave.
    print(
        "VM steps with 0 and with 1,000 passes by the item's own hands:",
        none[2],
        thousand[2],
    )
    assert thousand[2] <= none[2] + 1_000 * 60


def _certified(
    cfg: paths.HarnessPaths,
    ws: Path,
    files: list[str],
    trees: dict[str, str] | None,
    now: int = 10,
    last_tree: str = "",
) -> str:
    """An item whose last close judged these trees and certified it. Without trees an older version closed it."""
    wid = work.start_work(
        cfg, ws, WRITER, title=f"Item {now}", offline=True, raw_files=files, now=now
    )["item"]["id"]
    said = {"certified": True, **({"basis": {"trees": trees}} if trees else {})}
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET status='done', certified=1, last_tree_sha=? WHERE id=?",
            (last_tree, wid),
        )
        db.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at)"
            " VALUES(?, 'land', '', ?, ?)",
            (wid, json.dumps(said), now),
        )
    return wid


def _still_certified(cfg: paths.HarnessPaths, ws: Path) -> set[str]:
    with work.open_db(cfg, ws) as db:
        return {
            r["id"] for r in db.execute("SELECT id FROM work_items WHERE certified=1")
        }


def _failed_run(
    cfg: paths.HarnessPaths,
    ws: Path,
    fp: receipts.TreeFingerprint,
    now: int,
    ok: bool = False,
) -> dict[str, Any]:
    return receipts.save_receipt(
        cfg,
        ws,
        SIBLING,
        fingerprint=fp,
        targets=["app.py"],
        sensor_findings=[],
        steps=[],
        ok=ok,
        duration_ms=1.0,
        now=now,
    )


@pytest.mark.parametrize("kind", [*KINDS, "run", "walkthrough"])
def test_what_is_recorded_against_certified_work_takes_its_certificate(
    cfg: paths.HarnessPaths, ws: Path, kind: str
) -> None:
    (ws / "b.py").write_text("y = 1\n")
    fp = _live(ws, ["app.py"])
    there = {fp.repo: fp.tree_sha}
    mine = _certified(cfg, ws, ["app.py"], there, 11)
    shares = _certified(cfg, ws, ["app.py", "b.py"], there, 12)
    older = _certified(cfg, ws, ["app.py"], None, 13, last_tree=fp.tree_sha)
    others_file = _certified(cfg, ws, ["b.py"], there, 14)
    another_tree = _certified(cfg, ws, ["app.py"], {fp.repo: "e" * 40}, 15)
    all_of_them = {mine, shares, older, others_file, another_tree}
    # What passes speaks against nobody.
    if kind == "run":
        _failed_run(cfg, ws, fp, 30, ok=True)
    elif kind == "walkthrough":
        # Known as a party of the items before this, so that is not what takes it.
        for wid in (mine, another_tree):
            _capture(cfg, ws, "evaluate", fp, 20, work_id=wid)
        with work.open_db(cfg, ws, write=True) as db:
            db.execute("UPDATE work_items SET certified=1")
            db.execute("DELETE FROM work_events WHERE kind='certification_gone'")
        _capture(cfg, ws, "evaluate", fp, 30, work_id=mine)
    else:
        _judge(cfg, ws, kind, fp, "pass", 30)
    assert _still_certified(cfg, ws) == all_of_them

    if kind == "run":
        said = _failed_run(cfg, ws, fp, 40)["receipt_id"]
        gone = {mine, shares, older}
    elif kind == "walkthrough":
        # On another tree than the one that was certified it says nothing of that.
        _capture(cfg, ws, "evaluate", fp, 40, work_id=another_tree, ok=False)
        assert _still_certified(cfg, ws) == all_of_them
        failed = _capture(cfg, ws, "evaluate", fp, 41, work_id=mine, ok=False)
        said, gone = failed["walkthrough_id"], {mine}
    elif kind == "evaluate":
        # It names the item it was made for, and so the files that it is about.
        said = _id(_judge(cfg, ws, kind, fp, "fail", 40, work_id=mine))
        gone = {mine, shares, older}
    else:
        said = _id(_judge(cfg, ws, kind, fp, "fail", 40))
        # A visual proof does not say its files, so it can be about any of them.
        gone = {mine, shares, older, *([others_file] if kind == "visual" else [])}
    assert _still_certified(cfg, ws) == all_of_them - gone
    with work.open_db(cfg, ws) as db:
        told = db.execute(
            "SELECT work_id, summary FROM work_events WHERE kind='certification_gone'"
        ).fetchall()
    assert sorted(r["work_id"] for r in told) == sorted(gone)
    assert all(
        said in r["summary"] for r in told if (kind, r["work_id"]) != ("evaluate", mine)
    )


def test_every_table_says_whether_its_rows_speak_against_certified_work(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    """Red for a new table, until it is in `receipts.AGAINST` or here with its reason."""
    silent = {
        "step_history",  # How long the steps of a run took, and which are flaky.
        "review_trees",  # Each review by repository, read with it from `review_receipts`.
        "visual_receipts",  # Only its verdict speaks, and that is in `capture_verdicts`.
        "review_dispatches",  # That somebody was asked.
        "walks",  # What was sent out to be looked at. What somebody says of it is elsewhere.
    }
    in_the_write = {
        "work_contracts",
        "proof_attempts",
        "proof_waivers",
        "work_producers",  # Another party of the item.
    }
    no_evidence = {
        "meta",
        "work_items",
        "work_events",
        # The parts of a contract, written with it.
        "work_criteria",
        "work_invariants",
        "work_references",
    }
    tables = (
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    with receipts.open_db(cfg, ws, write=True) as db:
        found = {row["name"] for row in db.execute(tables)}
    assert found == receipts.AGAINST.keys() | silent
    with work.open_db(cfg, ws, write=True) as db:
        found = {row["name"] for row in db.execute(tables)}
    assert found == in_the_write | no_evidence


def test_a_rejection_that_cannot_be_saved_takes_no_certificate(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _certified(cfg, ws, ["app.py"], {fp.repo: fp.tree_sha})
    connect = sqlite3.connect
    store = str(receipts.db_path(cfg, ws))

    class Full(sqlite3.Connection):
        def execute(self, sql: str, *given: Any) -> sqlite3.Cursor:
            if sql == "COMMIT":
                # The certificate is taken already, and nobody else can write the items.
                with (
                    closing(connect(work.db_path(cfg, ws), timeout=0)) as other,
                    pytest.raises(sqlite3.OperationalError, match="locked"),
                ):
                    other.execute("BEGIN IMMEDIATE")
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *given)

    def opened(database: Any, *args: Any, **named: Any) -> sqlite3.Connection:
        if store in str(database):
            named["factory"] = Full
        return connect(database, *args, **named)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", opened)
        with pytest.raises(sqlite3.OperationalError, match="full"):
            _judge(cfg, ws, "review", fp, "fail", 40, assigned=False)
    assert _on(cfg, ws, fp, "review") is None
    assert _still_certified(cfg, ws) == {wid}


# Records a rejection, and is killed as soon as that is written and the items are not.
KILLED: Final = """
import os, sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from harness_core import paths, radar, receipts, work
home, ws = Path(sys.argv[1]), Path(sys.argv[2])
cfg = paths.resolve({"HOME": str(home), "XDG_STATE_HOME": str(home / "state")})
real = work.without_certificates
@contextmanager
def cut_off(*args, **named):
    with real(*args, **named):
        yield
        os._exit(9)
work.without_certificates = cut_off
repo, tree = sys.argv[3:]
fp = replace(receipts.compute_tree_fingerprint(ws, ["app.py"]),
    repo=repo, tree_sha=tree, repo_trees={repo: tree})
receipts.save_review_receipt(cfg, ws, radar.Actor("other", "claude", True),
    fingerprint=fp, targets=["app.py"], author_provider="codex", reviewer_provider="claudeAgent", verdict="fail")
"""


def test_a_kill_between_the_two_stores_leaves_the_rejection_and_the_close_takes_the_certificate(
    cfg: paths.HarnessPaths, ws: Path, tmp_path: Path
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _certified(cfg, ws, ["app.py"], {fp.repo: fp.tree_sha})
    given = [str(tmp_path), str(ws), fp.repo, fp.tree_sha]
    killed = subprocess.run([sys.executable, "-c", KILLED, *given], timeout=60)
    assert killed.returncode == 9
    assert _on(cfg, ws, fp, "review").stands  # type: ignore[union-attr]
    assert _still_certified(cfg, ws) == {wid}
    refused = work.done_work(cfg, ws, WRITER, work_id=wid)
    assert not refused["ok"] and not _still_certified(cfg, ws)
    assert "a rejection has taken that" in refused["reasons"][-1]


def test_taking_certificates_costs_the_same_for_one_item_and_for_a_thousand(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fp = _live(ws, ["app.py"])
    wid = _certified(cfg, ws, ["app.py"], {fp.repo: fp.tree_sha})
    # A first write creates the store, which the measured ones do not.
    _judge(cfg, ws, "review", fp, "pass", 30, assigned=False)
    connect = sqlite3.connect

    def measure(now: int) -> tuple[int, int]:
        opened: list[int] = []
        statements: list[str] = []

        def trace(*args: Any, **named: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **named)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            _judge(cfg, ws, "review", fp, "fail", now, assigned=False)
        assert not _still_certified(cfg, ws)
        return len(opened), len(statements)

    one = measure(40)
    with work.open_db(cfg, ws, write=True) as db:
        db.execute("UPDATE work_items SET certified=1")
        for table, key in (("work_items", "id"), ("work_events", "work_id")):
            names = [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]
            # An event gets a number of its own.
            names = [name for name in names if (table, name) != ("work_events", "id")]
            values = [f"{key} || '-' || n.value" if n == key else n for n in names]
            values = [f"i.{v}" for v in values]
            db.execute(
                f"INSERT INTO {table}({', '.join(names)}) SELECT {', '.join(values)}"
                f" FROM {table} i, json_each(?) n WHERE i.{key}=?",
                (json.dumps(list(range(999))), wid),
            )
        copies = db.execute("SELECT count(*) FROM work_items WHERE certified=1")
        assert copies.fetchone()[0] == 1000
    assert measure(50) == one


# Records failed runs until it is told to stop, and says how many.
REJECTS: Final = """
import select, sys
from pathlib import Path
from harness_core import paths, radar, receipts
home, ws = Path(sys.argv[1]), Path(sys.argv[2])
cfg = paths.resolve({"HOME": str(home), "XDG_STATE_HOME": str(home / "state")})
actor = radar.Actor("other", "claude", True)
fp = receipts.compute_tree_fingerprint(ws, ["app.py"])
print("ready", flush=True)
n = 0
while not select.select([sys.stdin], [], [], 0)[0]:
    receipts.save_receipt(cfg, ws, actor, fingerprint=fp, targets=["app.py"],
        sensor_findings=[], steps=[], ok=False, duration_ms=1.0)
    n += 1
print(n)
"""


def test_two_processes_never_wait_for_each_others_store(
    cfg: paths.HarnessPaths, ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One records against the items and holds both stores. The other writes the items, and evidence on its own."""
    fp = _live(ws, ["app.py"])
    wid = _certified(cfg, ws, ["app.py"], {fp.repo: fp.tree_sha})
    work.define_contract(
        cfg,
        ws,
        WRITER,
        work_id=wid,
        criteria=[
            {"code": "AC-1", "text": "Read by a person", "proof_class": "manual"}
        ],
    )
    inside: list[bool] = []
    real = {module: module.open_db for module in (work, receipts)}

    @contextmanager
    def items(*args: Any, write: bool = False) -> Generator[Any]:
        with real[work](*args, write=write) as db:
            inside.append(write)
            yield db
            inside.pop()

    @contextmanager
    def evidence(*args: Any, write: bool = False) -> Generator[Any]:
        # Whoever has the items never asks for this store to write to it.
        assert not (write and any(inside))
        with real[receipts](*args, write=write) as db:
            yield db

    monkeypatch.setattr(work, "open_db", items)
    monkeypatch.setattr(receipts, "open_db", evidence)
    with subprocess.Popen(
        [sys.executable, "-c", REJECTS, str(tmp_path), str(ws)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdin and other.stdout
        assert other.stdout.readline() == "ready\n"
        for n in range(25):
            work.record_proof_attempt(
                cfg,
                ws,
                WRITER,
                work_id=wid,
                criterion_codes=["AC-1"],
                evidence_kind="manual",
                note="Read",
                candidate_sha=fp.tree_sha,
                ok=True,
            )
            _failed_run(cfg, ws, fp, 100 + n, ok=bool(n % 2))
            with real[work](cfg, ws, write=True) as db:
                db.execute("UPDATE work_items SET certified=1 WHERE id=?", (wid,))
        said, _ = other.communicate("\n", timeout=60)
    assert other.returncode == 0 and int(said) > 0
