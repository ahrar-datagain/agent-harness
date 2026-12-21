"""A verification receipt is proof only while today's settings would still accept it."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, radar, receipts, verify, verify_policy, work
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

WRITER = radar.Actor("writer", "codex", True)
TARGET = ["api/a.txt"]
RERUN = " Run `harness work verify` again."


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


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


def _settings(group: Path, *tests: str, option: str = "-q") -> None:
    """The container's settings: the tests the source requires, and how they are run."""
    (group / ".harness.toml").write_text(
        '[verify.mappings]\n"api/a.txt" = '
        + json.dumps([f"api/{name}" for name in tests])
        + '\n[verify.commands.api]\npytest = [".venv/bin/python", "-m", "pytest", "'
        + option
        + '"]\n'
    )


@pytest.fixture
def group(tmp_path: Path) -> Path:
    """A plain container folder with the settings file and one repository in it.

    The settings are outside the repository, so changing them leaves its tree as it was.
    """
    root = tmp_path / "group"
    api = root / "api"
    api.mkdir(parents=True)
    _settings(root, "common.py")
    _git(api, "init", "-q", "-b", "main")
    (api / "a.txt").write_text("content")
    for name in ("common.py", "other.py"):
        (api / name).write_text("def test_local():\n    assert True\n")
    _git(api, "add", "--", "a.txt", "common.py", "other.py")
    _git(api, "commit", "-qm", "base")
    # The runner is this interpreter's environment, kept out of the tree.
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / ".git/info/exclude").write_text(".venv\n")
    return root


def _run(
    cfg: paths.HarnessPaths,
    group: Path,
    now: int,
    *,
    ok: bool = True,
    tests: bool = True,
    targets: list[str] | None = None,
) -> dict[str, Any]:
    """The receipt a run of today's plan for the source leaves, without running it."""
    paths_ = TARGET if targets is None else targets
    steps: list[dict[str, Any]] = []
    if tests:
        plans, _ = verify.plan_tests(
            group, verify.group_by_repo(group, paths_), verify_policy.load(group)
        )
        steps = [
            {
                "name": plan.name,
                "repo": plan.label,
                "status": "passed" if ok else "failed",
                "ok": ok,
                "plan_hash": plan.signature,
                "command": [*plan.command, *plan.tests],
                "duration_ms": 1.0,
            }
            for batch in plans.values()
            for plan in batch
        ]
    return receipts.save_receipt(
        cfg,
        group,
        WRITER,
        fingerprint=receipts.compute_tree_fingerprint(group, paths_),
        targets=paths_,
        sensor_findings=[],
        steps=steps,
        ok=ok,
        duration_ms=1.0,
        run_tests=tests,
        now=now,
    )


def _open(
    cfg: paths.HarnessPaths, group: Path, now: int, proof_class: str = "test"
) -> str:
    wid = work.start_work(
        cfg,
        group,
        WRITER,
        title=f"Example {now}",
        offline=True,
        raw_files=TARGET,
        now=now,
    )["item"]["id"]
    work.define_contract(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": proof_class}],
        now=now,
    )
    return wid


def _attach(
    cfg: paths.HarnessPaths, group: Path, wid: str, receipt_id: str, now: int
) -> dict[str, Any]:
    return work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=receipt_id,
        ok=True,
        now=now,
    )


def _decide(
    cfg: paths.HarnessPaths, group: Path, wid: str, now: int, **flags: Any
) -> dict[str, Any]:
    return work.evaluate_completion_decision(
        cfg, group, WRITER, work_id=wid, now=now, **flags
    )


def _counts(decided: dict[str, Any]) -> bool:
    """The close passes and the receipt is the machine proof of the criteria.

    Whether the item is also certified is another question: that needs an independent
    evaluation, which these items do not have.
    """
    proof = decided["certification"]["basis"]["proof"]
    return decided["ok"] and proof["machine"] == decided["satisfied_count"] > 0


def _strict(cfg: paths.HarnessPaths, group: Path, now: int) -> dict[str, Any] | None:
    return receipts.lookup_fresh_receipt(
        cfg,
        group,
        fingerprint=receipts.compute_tree_fingerprint(group, TARGET),
        require_tests=True,
        now=now,
    )


@pytest.mark.parametrize("change", ["a second required test", "another runner option"])
def test_a_receipt_stops_counting_when_the_settings_ask_for_other_tests_or_another_runner(
    cfg: paths.HarnessPaths, group: Path, change: str
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1001)
    _attach(cfg, group, wid, passed["receipt_id"], 1001)
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    assert _strict(cfg, group, 1002)
    counted = _decide(cfg, group, wid, 1002)
    assert _counts(counted)
    # The settings change. The repository's tree does not.
    if change == "a second required test":
        _settings(group, "common.py", "other.py")
    else:
        _settings(group, "common.py", option="-x")
    assert receipts.compute_tree_fingerprint(group, TARGET) == tree
    # The strict lookup no longer accepts the receipt, and neither does the decision.
    assert _strict(cfg, group, 1003) is None
    for required in (False, True):
        refused = _decide(cfg, group, wid, 1003, require_proof=required)
        assert not refused["ok"] and not refused["certified_eligible"]
        assert refused["satisfied_count"] == 0
        assert refused["unresolved"] == [
            {
                "code": "AC-1",
                "proof_class": "test",
                "reason": "invalid_verification_receipt",
            }
        ]
        # The line says what stopped counting, why, and the one command that restores it.
        assert refused["reasons"] == [
            f"AC-1: verification receipt {passed['receipt_id']} no longer counts: the"
            " tests or the runner that today's settings require for its paths are not"
            " the ones it ran." + RERUN
        ]
    # A run of today's plan, attached, is proof again.
    again = _run(cfg, group, 1004)
    _attach(cfg, group, wid, again["receipt_id"], 1005)
    assert _counts(_decide(cfg, group, wid, 1006))


def test_work_done_refuses_a_stale_receipt_and_work_verify_restores_the_proof(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # Real producers: the mapped test is run, and its receipt attached, by `work verify`.
    wid = _open(cfg, group, 1000)
    first = work.verify_work(cfg, group, WRITER, work_id=wid)
    assert first["ok"] and len(first["auto_proof_attempts"]) == 1
    assert first["verify"]["steps"][-1]["command"][-1] == "common.py"
    _settings(group, "common.py", "other.py")
    refused = work.done_work(cfg, group, WRITER, work_id=wid)
    assert not refused["ok"] and refused["status"] != "done"
    assert refused["reasons"] == [
        f"AC-1: verification receipt {first['verify']['receipt_id']} no longer counts:"
        " the tests or the runner that today's settings require for its paths are not"
        " the ones it ran." + RERUN
    ]
    # The one command the line names runs both tests and attaches the new receipt.
    again = work.verify_work(cfg, group, WRITER, work_id=wid)
    assert again["ok"] and not again["verify"]["cached"]
    assert again["verify"]["steps"][-1]["command"][-2:] == ["common.py", "other.py"]
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert closed["status"] == "done" and _counts(closed["decision"])


def test_a_later_failed_run_of_the_same_check_cancels_a_receipt(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1001)
    _attach(cfg, group, wid, passed["receipt_id"], 1001)
    # A quick recheck without tests is not a failure. As a cache the strict lookup now
    # reruns, because it takes the newest row. As proof the tested pass still stands.
    _run(cfg, group, 1010, tests=False)
    assert _strict(cfg, group, 1011) is None
    # A failed run of other paths on the same tree is another check.
    elsewhere = _run(cfg, group, 1012, ok=False, tests=False, targets=["api/common.py"])
    assert elsewhere["tree_sha"] == passed["tree_sha"]
    assert _counts(_decide(cfg, group, wid, 1013))
    # The same check on the same paths and tree fails later.
    failed = _run(cfg, group, 1020, ok=False)
    refused = _decide(cfg, group, wid, 1021)
    assert not refused["ok"] and refused["satisfied_count"] == 0
    assert refused["reasons"] == [
        f"AC-1: verification receipt {passed['receipt_id']} no longer counts: a later"
        " run of the same check on the same paths and tree failed"
        f" ({failed['receipt_id']})." + RERUN
    ]
    # A pass without tests recorded after the failure clears nothing.
    _run(cfg, group, 1030, tests=False)
    assert _decide(cfg, group, wid, 1031)["reasons"] == refused["reasons"]
    # A tested pass newer than the failure, attached, counts.
    again = _run(cfg, group, 1040)
    _attach(cfg, group, wid, again["receipt_id"], 1041)
    assert _counts(_decide(cfg, group, wid, 1042))


def test_within_one_second_the_run_recorded_later_is_the_later_one(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1000)
    _attach(cfg, group, wid, passed["receipt_id"], 1000)
    _run(cfg, group, 1000, ok=False)
    assert not _decide(cfg, group, wid, 1000)["ok"]
    # A tested pass recorded after that failure, in the same second, is not cancelled by it.
    again = _run(cfg, group, 1000)
    _attach(cfg, group, wid, again["receipt_id"], 1000)
    assert _counts(_decide(cfg, group, wid, 1000))


def test_a_receipt_that_would_not_count_is_refused_when_it_is_attached(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1001)
    _settings(group, "common.py", "other.py")
    with pytest.raises(HarnessError) as stale:
        _attach(cfg, group, wid, passed["receipt_id"], 1002)
    assert stale.value.code == "verification_receipt_invalid"
    assert stale.value.detail == {
        "receipt_id": passed["receipt_id"],
        "reason": "test_plan_changed",
        "hint": "run_harness_work_verify_again",
    }
    _settings(group, "common.py")
    _run(cfg, group, 1003, ok=False)
    with pytest.raises(HarnessError) as cancelled:
        _attach(cfg, group, wid, passed["receipt_id"], 1004)
    assert cancelled.value.detail["reason"] == "failed_later"
    again = _run(cfg, group, 1005)
    assert _attach(cfg, group, wid, again["receipt_id"], 1006)
    assert _counts(_decide(cfg, group, wid, 1007))


def test_a_run_without_tests_counts_only_where_tests_are_not_asked_for(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    quick = _run(cfg, group, 1000, tests=False)
    record = receipts.get_receipt(cfg, group, quick["receipt_id"])
    assert record is not None and record["failed_later"] == ""
    assert receipts.receipt_refusal(group, record, require_tests=True) == (
        "no_executed_tests"
    )
    assert receipts.receipt_refusal(group, record, require_tests=False) == ""
    # A criterion checked by hand may rest on it. A test criterion may not.
    by_hand = _open(cfg, group, 1001, proof_class="manual")
    _attach(cfg, group, by_hand, quick["receipt_id"], 1002)
    assert _decide(cfg, group, by_hand, 1003)["ok"]
    tested = _open(cfg, group, 1004)
    with pytest.raises(HarnessError) as refused:
        _attach(cfg, group, tested, quick["receipt_id"], 1005)
    assert refused.value.detail["reason"] == "no_executed_tests"


def test_settings_that_cannot_be_planned_refuse_the_close_and_say_what_to_run(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1001)
    _attach(cfg, group, wid, passed["receipt_id"], 1001)
    # The settings now require a test that does not exist.
    _settings(group, "common.py", "missing.py")
    with pytest.raises(HarnessError) as broken:
        _strict(cfg, group, 1002)
    # The decision does not raise: whoever reads it is told which receipt, why and what to do.
    refused = _decide(cfg, group, wid, 1003)
    assert not refused["ok"] and not refused["certified_eligible"]
    assert refused["reasons"] == [
        f"AC-1: verification receipt {passed['receipt_id']} cannot be checked against"
        f" today's settings ({broken.value.code}). Fix the settings, then run"
        " `harness work verify`."
    ]


def test_the_decision_reads_the_same_however_many_runs_or_criteria_share_the_receipt(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passed = _run(cfg, group, 1000)
    wid = _open(cfg, group, 1001)
    _attach(cfg, group, wid, passed["receipt_id"], 1001)
    connect = sqlite3.connect
    planned = verify.matches_receipt

    def measure() -> tuple[dict[str, Any], tuple[int, int], int]:
        opened: list[int] = []
        statements: list[str] = []
        rebuilt: list[int] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        def count(ws: Path, rec: dict[str, Any]) -> bool:
            rebuilt.append(1)
            return planned(ws, rec)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            patch.setattr(verify, "matches_receipt", count)
            decided = _decide(cfg, group, wid, 2000)
        return decided, (len(opened), len(statements)), len(rebuilt)

    one = measure()
    assert _counts(one[0]) and one[2] == 1
    # A thousand later runs without tests on the same paths and tree, and a thousand
    # criteria that all rest on the one receipt.
    numbers = json.dumps(list(range(2, 1002)))
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
                 policy_hash,run_tests,ok,targets_json,steps_json,created_at)
               SELECT 'later-'||value,repo,tree_sha,targets_hash,files_digest,policy_hash,
                 0,1,targets_json,'[]',created_at+value
               FROM receipts, json_each(?) WHERE receipt_id=?""",
            (numbers, passed["receipt_id"]),
        )
    codes = [f"AC-{n}" for n in range(1, 1001)]
    work.define_contract(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criteria=[
            {"code": code, "text": "Checks pass", "proof_class": "test"}
            for code in codes
        ],
        now=1500,
    )
    work.record_proof_attempt(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criterion_codes=codes,
        evidence_kind="receipt",
        evidence_ref=passed["receipt_id"],
        ok=True,
        now=1501,
    )
    many = measure()
    assert _counts(many[0]) and many[0]["satisfied_count"] == 1000
    # The same connections and statements, and the plan is rebuilt once.
    assert many[1] == one[1] and many[2] == 1
    print("decision connections and statements at 1 and at 1,000:", one[1], many[1])
