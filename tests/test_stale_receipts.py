"""A verification receipt is proof only while today's settings would still accept it."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, radar, receipts, verify, verify_policy, work
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

WRITER = radar.Actor("writer", "codex", True)
TARGET = ["api/a.txt"]


def _rerun(wid: str) -> str:
    """The one command a refused receipt's line names: a new run for that item."""
    return f" Run `harness work verify {wid} --no-cache`."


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
    # A run of the tests leaves nothing behind in the repository.
    (api / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    _git(api, "add", "--", "a.txt", "common.py", "other.py", "pytest.ini")
    _git(api, "commit", "-qm", "base")
    # The runner is this interpreter's environment, kept out of the tree.
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / ".git/info/exclude").write_text(".venv\n")
    return root


def _run(
    cfg: paths.HarnessPaths,
    group: Path,
    *,
    ok: bool = True,
    tests: bool = True,
    targets: list[str] | None = None,
) -> dict[str, Any]:
    """A run of the source's check, as the store holds it afterwards.

    A tested pass is a real run of today's plan: proof is read from what such a run
    records, and nothing written by hand has that. A failed run and a pass without
    tests are no proof of anything, so their rows are written directly.
    """
    paths_ = TARGET if targets is None else targets
    if ok and tests:
        ran = verify.verify_changed(
            cfg, group, WRITER, paths_, use_cache=False, retry_flaky=False
        )
        assert ran["ok"] and ran["receipt"]["run_tests"], ran
        return ran["receipt"]
    steps: list[dict[str, Any]] = []
    if tests:
        plans, _ = verify.plan_tests(
            group, verify.group_by_repo(group, paths_), verify_policy.load(group)
        )
        steps = [
            {
                "name": plan.name,
                "repo": plan.label,
                "status": "failed",
                "ok": False,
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
    )


def _open(
    cfg: paths.HarnessPaths,
    group: Path,
    title: str = "Example",
    proof_class: str = "test",
) -> str:
    wid = work.start_work(
        cfg, group, WRITER, title=title, offline=True, raw_files=TARGET
    )["item"]["id"]
    work.define_contract(
        cfg,
        group,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": proof_class}],
    )
    return wid


def _attach(
    cfg: paths.HarnessPaths, group: Path, wid: str, receipt_id: str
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
    )


def _decide(
    cfg: paths.HarnessPaths, group: Path, wid: str, **flags: Any
) -> dict[str, Any]:
    return work.evaluate_completion_decision(cfg, group, WRITER, work_id=wid, **flags)


def _counts(decided: dict[str, Any]) -> bool:
    """The close passes and the receipt is the machine proof of the criteria.

    Whether the item is also certified is another question: that needs an independent
    evaluation, which these items do not have.
    """
    proof = decided["certification"]["basis"]["proof"]
    return decided["ok"] and proof["machine"] == decided["satisfied_count"] > 0


def _again(cfg: paths.HarnessPaths, group: Path) -> dict[str, Any]:
    """What `harness verify` does next: it reuses the newest run of the check if that still passes for today, or runs."""
    return verify.verify_changed(cfg, group, WRITER, TARGET, retry_flaky=False)


@pytest.mark.parametrize("change", ["a second required test", "another runner option"])
def test_a_receipt_stops_counting_when_the_settings_ask_for_other_tests_or_another_runner(
    cfg: paths.HarnessPaths, group: Path, change: str
) -> None:
    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    tree = receipts.compute_tree_fingerprint(group, TARGET)
    # A new run reuses it, and the decision counts it.
    reused = _again(cfg, group)
    assert reused["cached"] and reused["receipt_id"] == passed["receipt_id"]
    counted = _decide(cfg, group, wid)
    assert _counts(counted)
    # The settings change. The repository's tree does not.
    if change == "a second required test":
        _settings(group, "common.py", "other.py")
    else:
        _settings(group, "common.py", option="-x")
    assert receipts.compute_tree_fingerprint(group, TARGET) == tree
    # The decision no longer counts the receipt.
    for required in (False, True):
        refused = _decide(cfg, group, wid, require_proof=required)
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
            " the ones it ran." + _rerun(wid)
        ]
    # A new run does not reuse it either: it runs today's plan, and that run, attached,
    # is proof again.
    again = _again(cfg, group)
    assert again["ok"] and not again["cached"]
    _attach(cfg, group, wid, again["receipt_id"])
    assert _counts(_decide(cfg, group, wid))


def test_work_done_refuses_a_stale_receipt_and_work_verify_restores_the_proof(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    # The mapped test is run, and its receipt attached, by `work verify`.
    wid = _open(cfg, group)
    first = work.verify_work(cfg, group, WRITER, work_id=wid)
    assert first["ok"] and len(first["auto_proof_attempts"]) == 1
    assert first["verify"]["steps"][-1]["command"][-1] == "common.py"
    _settings(group, "common.py", "other.py")
    refused = work.done_work(cfg, group, WRITER, work_id=wid)
    assert not refused["ok"] and refused["status"] != "done"
    assert refused["reasons"] == [
        f"AC-1: verification receipt {first['verify']['receipt_id']} no longer counts:"
        " the tests or the runner that today's settings require for its paths are not"
        " the ones it ran." + _rerun(wid)
    ]
    # The one command the line names runs both tests and attaches the new receipt.
    again = work.verify_work(cfg, group, WRITER, work_id=wid, use_cache=False)
    assert again["ok"] and not again["verify"]["cached"]
    assert again["verify"]["steps"][-1]["command"][-2:] == ["common.py", "other.py"]
    closed = work.done_work(cfg, group, WRITER, work_id=wid)
    assert closed["status"] == "done" and _counts(closed["decision"])


def test_a_later_failed_run_of_the_same_check_cancels_a_receipt(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    # A quick recheck without tests is not a failure. A new run does not reuse it,
    # because it takes the newest run of the check and that one ran no test. As proof
    # the tested pass still stands.
    quick = verify.verify_changed(
        cfg, group, WRITER, TARGET, run_tests=False, use_cache=False, retry_flaky=False
    )
    assert quick["ok"] and not quick["receipt"]["run_tests"]
    assert not _again(cfg, group)["cached"]
    # A failed run of other paths on the same tree is another check.
    elsewhere = _run(cfg, group, ok=False, tests=False, targets=["api/common.py"])
    assert elsewhere["tree_sha"] == passed["tree_sha"]
    assert _counts(_decide(cfg, group, wid))
    # The same check on the same paths and tree fails later.
    failed = _run(cfg, group, ok=False)
    refused = _decide(cfg, group, wid)
    assert not refused["ok"] and refused["satisfied_count"] == 0
    assert refused["reasons"] == [
        f"AC-1: verification receipt {passed['receipt_id']} no longer counts: a later"
        " run that was given one of its files failed on the same tree"
        f" ({failed['receipt_id']})." + _rerun(wid)
    ]
    # A pass without tests recorded after the failure clears nothing.
    _run(cfg, group, tests=False)
    assert _decide(cfg, group, wid)["reasons"] == refused["reasons"]
    # A tested pass newer than the failure, attached, counts.
    again = _run(cfg, group)
    assert again["receipt_id"] != passed["receipt_id"]
    _attach(cfg, group, wid, again["receipt_id"])
    assert _counts(_decide(cfg, group, wid))


def _with_web(group: Path) -> Path:
    """A second repository beside the first, with two files of its own."""
    web = group / "web"
    web.mkdir()
    _git(web, "init", "-q", "-b", "main")
    for name in ("b.txt", "c.txt"):
        (web / name).write_text("content")
    _git(web, "add", ".")
    _git(web, "commit", "-qm", "base")
    return web


def _cancelled_by(cfg: paths.HarnessPaths, group: Path, run: dict[str, Any]) -> str:
    return receipts.get_receipts(cfg, group, [run["receipt_id"]])[run["receipt_id"]][
        "failed_later"
    ]


@pytest.mark.parametrize(
    "passed, failed, cancels",
    [
        (["api/a.txt"], ["api/a.txt", "api/other.py"], True),
        (["api/a.txt", "api/other.py"], ["api/other.py"], True),
        (["api/a.txt"], ["api/a.txt", "web/b.txt"], True),
        (["api/a.txt", "web/b.txt"], ["web/b.txt"], True),
        (["api/a.txt", "web/b.txt"], ["web/b.txt", "web/c.txt"], True),
        (["api/a.txt"], ["api"], True),
        (["api"], ["api/a.txt"], True),
        (["api/a.txt"], ["api/other.py"], False),
        # A name that only begins like the other.
        (["api/a.txt"], ["api/a"], False),
        (["api/a.txt", "web/b.txt"], ["web/c.txt", "api/other.py"], False),
    ],
)
def test_a_later_failure_that_was_given_one_of_its_files_cancels_a_run(
    cfg: paths.HarnessPaths,
    group: Path,
    passed: list[str],
    failed: list[str],
    cancels: bool,
) -> None:
    _with_web(group)
    before = _run(cfg, group, ok=False, tests=False, targets=failed)
    ran = _run(cfg, group, tests=False, targets=passed)
    # A failure recorded before the run says nothing about it.
    assert _cancelled_by(cfg, group, ran) == ""
    after = _run(cfg, group, ok=False, tests=False, targets=failed)
    assert _cancelled_by(cfg, group, ran) == (after["receipt_id"] if cancels else "")
    # The newest failure is the one that is named, and a newer run is not cancelled.
    last = _run(cfg, group, ok=False, tests=False, targets=failed)
    assert _cancelled_by(cfg, group, ran) == (last["receipt_id"] if cancels else "")
    assert (
        _cancelled_by(cfg, group, _run(cfg, group, tests=False, targets=passed)) == ""
    )
    assert before["receipt_id"] != after["receipt_id"]


def test_a_failure_cancels_only_where_the_tree_is_still_the_one_it_failed_on(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    web = _with_web(group)
    ran = _run(cfg, group, tests=False, targets=["api/a.txt", "web/b.txt"])
    # The second repository moves on. Its file fails there, in another tree.
    (web / "c.txt").write_text("changed")
    _git(web, "commit", "-qam", "next")
    _run(cfg, group, ok=False, tests=False, targets=["web/b.txt"])
    _run(cfg, group, ok=False, tests=False, targets=["api/other.py", "web/b.txt"])
    assert _cancelled_by(cfg, group, ran) == ""
    # The first repository is as it was, and its file is among the ones that failed.
    failed = _run(cfg, group, ok=False, tests=False, targets=["api/a.txt", "web/b.txt"])
    assert failed["tree_sha"] != ran["tree_sha"]
    assert _cancelled_by(cfg, group, ran) == failed["receipt_id"]


def test_a_cancelled_run_is_reused_by_nobody(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passed = _run(cfg, group)
    # A run in place stores its settings together with what it compared. The lookups are
    # asked under that same name.

    def stored(_ws: Path) -> str:
        return str(passed["policy_hash"])

    monkeypatch.setattr(receipts, "_policy_hash", stored)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    seen = receipts.compute_tree_fingerprint(group, TARGET)
    where: dict[str, Any] = dict(
        repo=seen.repo, tree_sha=seen.tree_sha, targets_hash=seen.targets_hash
    )

    def reused() -> list[bool]:
        """By a check in place, by a lookup of the tree, and as proof of a branch."""
        found = (
            receipts.lookup_fresh_receipt(cfg, group, fingerprint=seen),
            receipts.lookup_latest_receipt_by_tree(cfg, group, **where),
            receipts.source_proof(cfg, group, **where),
        )
        return [record is not None for record in found]

    assert reused() == [True, True, True]
    failed = _run(cfg, group, ok=False, targets=["api/a.txt", "api/other.py"])
    assert reused() == [False, False, False]
    why: dict[str, Any] = {}
    receipts.source_proof(cfg, group, **where, diagnostic=why)
    assert why["code"] == "failed_later" and failed["receipt_id"] in why["message"]
    assert _decide(cfg, group, wid)["reasons"] == [
        f"AC-1: verification receipt {passed['receipt_id']} no longer counts: a later"
        " run that was given one of its files failed on the same tree"
        f" ({failed['receipt_id']})." + _rerun(wid)
    ]
    # So a plain check runs again instead of repeating the old answer. That run is reused.
    assert not _again(cfg, group)["cached"]
    assert _again(cfg, group)["cached"]


def test_a_store_from_before_a_run_kept_each_tree_is_read_as_it_is(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    _with_web(group)
    both = ["api/a.txt", "web/b.txt"]
    ran = _run(cfg, group, tests=False, targets=both)
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute("ALTER TABLE receipts DROP COLUMN trees_json")
    older = sqlite3.connect(receipts.db_path(cfg, group))
    older.execute(
        """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
             policy_hash,ok,targets_json,created_at)
           SELECT 'older',repo,tree_sha,'other',files_digest,policy_hash,0,'["api/a.txt"]',
                  created_at FROM receipts"""
    )
    older.commit()
    older.close()
    # An older build names the trees of several repositories together. That name is
    # compared as it is, and read without being changed first.
    assert _cancelled_by(cfg, group, ran) == "older"
    # The first write of this build adds what is missing, and the row keeps its meaning.
    _run(cfg, group, tests=False)
    assert _cancelled_by(cfg, group, ran) == "older"


@pytest.mark.parametrize("planned", [True, False], ids=["its_plan", "no_plan"])
def test_a_failure_an_older_build_recorded_for_two_repositories_cancels_a_run_of_one(
    cfg: paths.HarnessPaths, group: Path, planned: bool
) -> None:
    _with_web(group)
    both = ["api/a.txt", "web/b.txt"]
    ran = _run(cfg, group, tests=False)
    trees = receipts.compute_tree_fingerprint(group, both).repo_trees

    def fails(targets: list[str], trees: dict[str, str]) -> str:
        """As that build left it: one name for both, and their trees in the plan alone."""
        failed = _run(cfg, group, ok=False, tests=False, targets=targets)
        members = [{"owner": m, "repo": m, "tree": tree} for m, tree in trees.items()]
        plan = json.dumps({"version": 1, "members": members}) if planned else None
        with receipts.open_db(cfg, group, write=True) as db:
            db.execute(
                "UPDATE receipts SET trees_json=NULL, proof_plan_json=? WHERE receipt_id=?",
                (plan, failed["receipt_id"]),
            )
        return failed["receipt_id"]

    fails(["api/other.py", "web/b.txt"], trees)
    assert _cancelled_by(cfg, group, ran) == ""
    # On which tree it failed is known from the plan. Without one it can be this one.
    moved = fails(both, {**trees, "api": "0" * 40})
    assert _cancelled_by(cfg, group, ran) == ("" if planned else moved)
    failed = fails(both, trees)
    assert _cancelled_by(cfg, group, ran) == failed
    # A newer run is not held by it.
    assert _cancelled_by(cfg, group, _run(cfg, group, tests=False)) == ""


@pytest.mark.parametrize("damaged", ["", "not json", '{"a": 1}', "[" * 100_000])
def test_a_failure_whose_paths_cannot_be_read_cancels_every_run_before_it_on_that_tree(
    cfg: paths.HarnessPaths, group: Path, damaged: str
) -> None:
    ran = _run(cfg, group, tests=False)
    failed = _run(cfg, group, ok=False, tests=False, targets=["api/other.py"])
    assert _cancelled_by(cfg, group, ran) == ""
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE receipts SET targets_json=? WHERE receipt_id=?",
            (damaged, failed["receipt_id"]),
        )
    assert _cancelled_by(cfg, group, ran) == failed["receipt_id"]
    # A newer run is not held by it.
    assert _cancelled_by(cfg, group, _run(cfg, group, tests=False)) == ""


def test_later_failures_cost_one_statement_however_many_there_are(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_web(group)
    both = ["api/a.txt", "web/b.txt"]
    ran = _run(cfg, group, tests=False, targets=both)
    failed = _run(cfg, group, ok=False, tests=False, targets=both)
    connect = sqlite3.connect

    def measure(ids: list[str]) -> tuple[set[str], int]:
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            found = receipts.get_receipts(cfg, group, ids)
        return {r["failed_later"] for r in found.values()}, len(statements)

    one = measure([ran["receipt_id"]])
    with receipts.open_db(cfg, group, write=True) as db:
        for name, copied in (("run-", ran), ("bad-", failed)):
            db.execute(
                """INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,
                     policy_hash,ok,targets_json,trees_json,created_at)
                   SELECT ?||value,repo,tree_sha,targets_hash,files_digest,policy_hash,ok,
                          targets_json,trees_json,created_at
                     FROM receipts, json_each(?) WHERE receipt_id=?""",
                (name, json.dumps(list(range(1000))), copied["receipt_id"]),
            )
    many = measure([ran["receipt_id"], *(f"run-{n}" for n in range(1000))])
    assert one == ({failed["receipt_id"]}, one[1])
    assert many == ({"bad-999"}, one[1])
    print("statements at 1 and at 1,000 runs and failures:", one[1], many[1])


def test_within_one_second_the_run_recorded_later_is_the_later_one(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    def in_one_second() -> None:
        """Every run so far carries the same time: only the order of recording tells them apart."""
        with receipts.open_db(cfg, group, write=True) as db:
            assert db is not None
            db.execute("UPDATE receipts SET created_at = ?", (int(time.time()),))

    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    _run(cfg, group, ok=False)
    in_one_second()
    assert not _decide(cfg, group, wid)["ok"]
    # A tested pass recorded after that failure, in the same second, is not cancelled by it.
    again = _run(cfg, group)
    in_one_second()
    _attach(cfg, group, wid, again["receipt_id"])
    assert _counts(_decide(cfg, group, wid))


@pytest.mark.parametrize("limit", ["days", "number"])
def test_a_failed_run_is_not_removed_before_the_pass_it_cancels(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    day = 86_400
    passed = _run(cfg, group)
    failed = _run(cfg, group, ok=False)
    recorded = passed["created_at"]

    def left(now: int) -> list[str]:
        with receipts.open_db(cfg, group, write=True) as db:
            receipts._prune_conn(db, now=now)  # pyright: ignore[reportPrivateUsage]
            rows = db.execute("SELECT receipt_id FROM receipts ORDER BY rowid")
            return [r["receipt_id"] for r in rows]

    # The clock had stepped back two days before the failure was recorded.
    with receipts.open_db(cfg, group, write=True) as db:
        db.execute(
            "UPDATE receipts SET created_at=? WHERE receipt_id=?",
            (recorded - 2 * day, failed["receipt_id"]),
        )
    if limit == "number":
        # One too many: the one recorded first goes, whatever time the other carries.
        monkeypatch.setattr(receipts, "MAX_RECEIPTS", 1)
        assert left(recorded) == [failed["receipt_id"]]
        return
    # By its own time the failure is past its thirty days first. The pass is not.
    assert left(recorded + 29 * day) == [passed["receipt_id"], failed["receipt_id"]]
    seen = receipts.get_receipts(cfg, group, [passed["receipt_id"]])
    assert seen[passed["receipt_id"]]["failed_later"] == failed["receipt_id"]
    assert left(recorded + 31 * day) == []


def test_a_receipt_that_would_not_count_is_refused_when_it_is_attached(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _settings(group, "common.py", "other.py")
    with pytest.raises(HarnessError) as stale:
        _attach(cfg, group, wid, passed["receipt_id"])
    assert stale.value.code == "verification_receipt_invalid"
    assert stale.value.detail == {
        "receipt_id": passed["receipt_id"],
        "reason": "test_plan_changed",
    }
    # What to do is said to the person, in words, with the command for this item.
    assert isinstance(stale.value, work.LocalRefusal)
    assert _rerun(wid).strip() in stale.value.said
    _settings(group, "common.py")
    _run(cfg, group, ok=False)
    with pytest.raises(HarnessError) as cancelled:
        _attach(cfg, group, wid, passed["receipt_id"])
    assert cancelled.value.detail["reason"] == "failed_later"
    again = _run(cfg, group)
    assert _attach(cfg, group, wid, again["receipt_id"])
    assert _counts(_decide(cfg, group, wid))


def test_a_run_without_tests_counts_only_where_tests_are_not_asked_for(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    quick = _run(cfg, group, tests=False)
    record = receipts.get_receipt(cfg, group, quick["receipt_id"])
    assert record is not None and record["failed_later"] == ""
    assert receipts.receipt_refusal(group, record, require_tests=True) == (
        "no_executed_tests"
    )
    assert receipts.receipt_refusal(group, record, require_tests=False) == ""
    # A criterion checked by hand may rest on it. A test criterion may not.
    by_hand = _open(cfg, group, "By hand", proof_class="manual")
    _attach(cfg, group, by_hand, quick["receipt_id"])
    assert _decide(cfg, group, by_hand)["ok"]
    tested = _open(cfg, group, "Tested")
    with pytest.raises(HarnessError) as refused:
        _attach(cfg, group, tested, quick["receipt_id"])
    assert refused.value.detail["reason"] == "no_executed_tests"


def test_settings_that_cannot_be_planned_refuse_the_close_and_say_what_to_run(
    cfg: paths.HarnessPaths, group: Path
) -> None:
    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    # The settings now require a test that does not exist.
    _settings(group, "common.py", "missing.py")
    with pytest.raises(HarnessError) as broken:
        _again(cfg, group)
    assert broken.value.code == "workspace_policy_invalid"
    assert broken.value.detail["key"] == "verify.mappings"
    # The decision does not raise. Whoever reads it is told which receipt no longer
    # counts and what to run, and that run is the one that names the broken setting.
    refused = _decide(cfg, group, wid)
    assert not refused["ok"] and not refused["certified_eligible"]
    assert refused["reasons"] == [
        f"AC-1: verification receipt {passed['receipt_id']} no longer counts: the"
        " tests or the runner that today's settings require for its paths are not"
        " the ones it ran." + _rerun(wid)
    ]


def test_the_decision_reads_the_same_however_many_runs_or_criteria_share_the_receipt(
    cfg: paths.HarnessPaths, group: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passed = _run(cfg, group)
    wid = _open(cfg, group)
    _attach(cfg, group, wid, passed["receipt_id"])
    connect = sqlite3.connect
    matcher = verify.proof_refusals

    def measure() -> tuple[dict[str, Any], tuple[int, int], list[int]]:
        opened: list[int] = []
        statements: list[str] = []
        asked: list[int] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            opened.append(1)
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        def count(ws: Path, asks: Any) -> dict[tuple[str, bool], str]:
            asked.append(len(asks))
            return matcher(ws, asks)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", trace)
            patch.setattr(verify, "proof_refusals", count)
            decided = _decide(cfg, group, wid)
        return decided, (len(opened), len(statements)), asked

    one = measure()
    # The proof matcher is asked once, about the one receipt.
    assert _counts(one[0]) and one[2] == [1]
    # A thousand later runs without tests on the same paths and tree, and a thousand
    # criteria that all rest on the one receipt.
    numbers = json.dumps(list(range(2, 1002)))
    with receipts.open_db(cfg, group, write=True) as db:
        assert db is not None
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
    )
    many = measure()
    assert _counts(many[0]) and many[0]["satisfied_count"] == 1000
    # The same connections and statements, and the matcher is still asked once, about
    # the one receipt.
    assert many[1] == one[1] and many[2] == [1]
    print("decision connections and statements at 1 and at 1,000:", one[1], many[1])
