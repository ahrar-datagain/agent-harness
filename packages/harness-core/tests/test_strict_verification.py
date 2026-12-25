"""Strict land-check must attribute actual test execution to each input."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    paths,
    radar,
    receipts,
    work,
)
from harness_core.leak.repository import git


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "pytest.ini").touch()
    (folder / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    return folder


def _invoke(
    capsys: pytest.CaptureFixture[str], root: Path, *args: str, expected: int
) -> dict[str, Any]:
    code = harness_cli.main([*args, "--workspace", str(root), "--json"])
    out = capsys.readouterr()
    assert code == expected, (out.out, out.err)
    return json.loads(out.out)


def _member(group: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (group / "t3.json").write_text("{}")
    (group / ".harness.toml").write_text(
        '[verify.mappings]\n"api/a.txt" = ["api/common.py"]\n'
        '[verify.commands.api]\npytest=[".venv/bin/python", "-m", "pytest", "-q"]\n'
    )
    api = group / "api"
    api.mkdir()
    git(api, "init", "-q", "-b", "main")
    git(api, "config", "user.name", "Fixture")
    git(api, "config", "user.email", "fixture@example.org")
    (api / "a.txt").write_text("before")
    (api / "common.py").write_text("def test_local():\n    assert True\n")
    git(api, "add", "--", "a.txt", "common.py")
    git(api, "commit", "-qm", "base")
    (api / "a.txt").write_text("after")
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / "pytest.ini").touch()
    monkeypatch.chdir(api)
    return api


def _work_item(root: Path, files: list[str]) -> None:
    with work.open_db(paths.resolve(), root, write=True) as db:
        assert db is not None
        db.execute(
            """INSERT INTO work_items(id, title, thread_id, files_json, created_at, updated_at)
        VALUES('sample', 'sample', ?, ?, 1, 1)""",
            (radar.current_actor().thread_id, json.dumps(files)),
        )


type _Stores = dict[str, list[Any]]


def _state(*stores: Path) -> _Stores:
    """Every row of these stores, or of every store and every other file of the harness."""
    state = paths.resolve().state
    found: _Stores = {}
    for path in stores or sorted(state.rglob("*")):
        if not path.is_file() or path.name.endswith(("-shm", "-wal")):
            continue
        if (
            path.parent.name == "called"
        ):  # Which commands are used, whatever comes of them.
            continue
        name = str(path.relative_to(state))
        if not path.read_bytes().startswith(b"SQLite format 3"):
            found[name] = [path.read_bytes()]
            continue
        with closing(sqlite3.connect(path)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            for (table,) in tables.fetchall():
                if not table.startswith("sqlite_"):
                    rows = db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                    found[f"{path.name}:{table}"] = rows.fetchall()
    return found


def _only_the_hand_in(before: _Stores, after: _Stores, outcome: str, *why: str) -> None:
    """A refusal leaves one row that says so, and one for the evidence on models.

    Nothing else changes: not the item, its proofs or receipts, and no row from before.
    """
    new: dict[str, list[Any]] = {}
    for name in before.keys() | after.keys():
        was, now = before.get(name, []), after.get(name, [])
        assert now[: len(was)] == was, name
        if now[len(was) :]:
            new[name.partition(":")[2] or name] = now[len(was) :]
    assert new.keys() <= {"work_events", "events"} and "work_events" in new
    for table, kind in (("work_events", "attempt"), ("events", "work_attempt")):
        for row in new.get(table, []):
            assert kind in row
            meta = json.loads(next(x for x in row if str(x).startswith("{")))
            assert (meta["outcome"], meta["reasons"]) == (outcome, list(why))
    assert all(len(rows) == 1 for rows in new.values())


@pytest.mark.parametrize("cached", [True], ids=["cached"])
def test_strict_check_requires_the_edited_test(
    repo: Path, capsys: pytest.CaptureFixture[str], cached: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    (repo / "service.py").write_text("value = 1\n")
    test = repo / "test_service.py"
    passing = "import service\n\n\ndef test_value():\n    assert service.value == 1\n"
    test.write_text(passing if cached else passing.replace("== 1", "== 2"))
    git(repo, "add", "--", "service.py", test.name, "pytest.ini")
    git(repo, "commit", "-qm", "base")
    args = ["land-check", "--strict", "service.py"]
    if not cached:
        red = _invoke(capsys, repo, *args, expected=3)
        assert red["steps"][-1]["status"] == "failed"
    test.write_text("# local edit\n" + passing)
    if cached:
        local = _invoke(capsys, repo, "verify", "service.py", expected=0)
        assert local["verification_proof"]["code"] == "proof_inputs_unbound"
    blocked = _invoke(capsys, repo, *args, expected=3)
    assert blocked["steps"][-1]["status"] == "passed"
    (failure,) = blocked["actionable_failures"]
    assert failure["path"] == test.name and test.name in failure["fix"]
    assert "--files" not in failure["fix"]
    if cached:
        assert blocked["receipt"]["cached"]
        assert harness_cli.main([*args, "--workspace", str(repo)]) == 3
        assert test.name in capsys.readouterr().out
    assert _invoke(capsys, repo, *args, test.name, expected=0)["ok"]
    git(repo, "commit", "-qm", "Include the test", "--", test.name)
    assert _invoke(capsys, repo, *args, expected=0)["ok"]


def _beside(*names: str, more: str = "") -> str:
    return (
        "Not compared with a commit, because the folder has no Git: "
        f"{', '.join(map(repr, names))}{more}. The same goes for what tests there read."
    )


def test_nobody_asks_for_a_test_where_none_belongs_to_the_change(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = _member(repo, monkeypatch)
    (api / "b.py").write_text("value = 1\n")
    git(api, "add", "--", "pytest.ini")
    git(api, "commit", "-qm", "settings")
    regular = _invoke(capsys, api, "verify", "a.txt", "b.py", expected=0)
    assert regular["receipt"]["run_tests"] and regular["untested"] == ["b.py"]
    # A person who types it reads only that all is well.
    assert harness_cli.main(["verify", "a.txt", "b.py", "--workspace", str(api)]) == 0
    assert "untested" not in capsys.readouterr().out
    result = _invoke(capsys, api, "land-check", "--strict", "a.txt", "b.py", expected=0)
    assert not result["actionable_failures"] and result["receipt"]["cached"]
    _work_item(api, ["a.txt", "b.py"])
    _invoke(capsys, api, "work", "submit", "sample", "--strict", expected=0)


def test_a_test_that_is_named_has_to_run(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "other.py").touch()
    (repo / ".harness.toml").write_text(
        '[verify.mappings]\n"other.py" = ["contract.py"]\n'
    )
    for test in ("test_behavior.py", "contract.py"):
        (repo / test).write_text(
            "import service\n\n\ndef test_service():\n    assert service.value == 1\n"
        )
    args = ["land-check", "--strict", "service.py"]
    # Nothing selects a file of that name by itself.
    result = _invoke(capsys, repo, *args, "contract.py", expected=3)
    assert [(f["path"], f["rule"]) for f in result["actionable_failures"]] == [
        ("contract.py", "strict.not_observed")
    ]
    assert _invoke(capsys, repo, *args, "test_behavior.py", expected=0)["ok"]


@pytest.mark.parametrize("exclude", ["skip"])
def test_selected_but_unobserved(
    repo: Path, capsys: pytest.CaptureFixture[str], exclude: str
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "test_service.py").write_text(
        "import pytest\n\n\ndef test_service():\n    pytest.skip()\n"
        if exclude == "skip"
        else "def test_service():\n    pass\n"
    )
    if exclude == "filter":
        (repo / "pytest.ini").write_text("[pytest]\naddopts = -k missing_case\n")
    selected = ["service.py", "test_service.py"]
    result = _invoke(capsys, repo, "land-check", "--strict", *selected, expected=3)
    assert "harness verify --no-tests" in result["steps"][-1]["output"]
    assert "strict" in result["steps"][-1]["output"]
    assert result["steps"][-1]["status"] == "unverified"
    failures = [
        r for r in result["actionable_failures"] if r["rule"].startswith("strict.")
    ]
    assert [(r["path"], r["rule"]) for r in failures] == [
        (f, "strict.not_observed") for f in selected
    ]
    _work_item(repo, selected)
    cfg = paths.resolve()
    before = _state(work.db_path(cfg, repo))
    refused = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert not refused["comment_posted"]
    # The code itself has no fault, so nobody returned it.
    _only_the_hand_in(
        before, _state(work.db_path(cfg, repo)), "unknown", "unfinished_check"
    )
    attempt = receipts.get_receipt(
        cfg, repo, refused["land_check"]["receipt"]["receipt_id"]
    )
    assert (
        attempt and not attempt["ok"] and attempt["steps"][-1]["status"] == "unverified"
    )


def test_strict_no_code_and_plain_modes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("notes.md", "options.toml", "script.sh"):
        (repo / name).touch()
    args = ["land-check", "--strict", "notes.md", "options.toml", "script.sh"]
    assert _invoke(capsys, repo, *args, expected=0)["strict_note"] == (
        "The current strict rules require no test for these targets. "
        + _beside("notes.md", "options.toml", "script.sh")
    )
    assert harness_cli.main([*args, "--workspace", str(repo)]) == 0
    assert (
        "The current strict rules require no test for these targets."
        in capsys.readouterr().out
    )
    for name in ("worker.py", "client.ts"):
        (repo / name).touch()
    regular = _invoke(capsys, repo, "verify", "worker.py", "client.ts", expected=0)
    assert (
        regular["status"] == "untested"
        and _invoke(capsys, repo, "land-check", "worker.py", "client.ts", expected=0)[
            "ok"
        ]
    )
    nothing = _invoke(capsys, repo, *args, "worker.py", "client.ts", expected=0)
    assert not nothing["actionable_failures"]
    assert (
        _beside("client.ts", "notes.md", "options.toml", more=" and 2 more")
        in nothing["strict_note"]
    )


@pytest.mark.parametrize("outcome", ["failed"])
def test_failed_strict_submission_cancels_the_earlier_pass(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    from harness_core import telemetry, verify_plan
    from harness_core.mapped_runner import StepResult

    test = "test_contract.py"
    (repo / test).write_text(
        'import os\n\n\ndef test_contract():\n    assert os.getenv("EXAMPLE_OUTCOME") == "pass"\n'
    )
    _work_item(repo, [test])
    monkeypatch.setenv("EXAMPLE_OUTCOME", "pass")
    passed = _invoke(capsys, repo, "verify", test, expected=0)
    cfg = paths.resolve()
    with receipts.open_db(cfg, repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET created_at=created_at-7200 WHERE receipt_id=?",
            (passed["receipt_id"],),
        )
    original = _state(work.db_path(cfg, repo))
    monkeypatch.setenv("EXAMPLE_OUTCOME", "fail")
    if outcome == "timeout":

        def timed_out(plan: verify_plan.Plan) -> StepResult:
            return StepResult(
                plan.name, plan.label, "timeout", 1, [], "idle"
            ).with_execution(plan.tests)

        monkeypatch.setattr(verify_plan.Plan, "execute", timed_out)

    blocked = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert not blocked["comment_posted"]
    said = {
        "failed": ("returned", "check:pytest-mapped"),
        "timeout": ("unknown", "unfinished_check"),
    }
    _only_the_hand_in(original, _state(work.db_path(cfg, repo)), *said[outcome])
    assert blocked["land_check"]["steps"][-1]["status"] == outcome
    prior = receipts.get_receipt(cfg, repo, passed["receipt_id"])
    assert prior and prior["failed_later"]
    failed_id = prior["failed_later"]
    assert failed_id == blocked["land_check"]["receipt"]["receipt_id"]
    failed = receipts.get_receipt(cfg, repo, failed_id)
    assert failed and not failed["ok"] and failed["tree_sha"] == prior["tree_sha"]
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        # A timeout must not teach the retry detector that a test was flaky.
        assert db.execute("SELECT COUNT(*) FROM step_history WHERE ok=0").fetchone()[
            0
        ] == int(outcome == "failed")
    with telemetry.open_db(cfg) as db:
        assert db is not None
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE kind='verify_changed' AND ok=0 AND json_extract(meta,'$.receipt_id')=?",
                (failed_id,),
            ).fetchone()[0]
            == 1
        )


def test_strict_submit_records_both_failed_attempts(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    test = "test_broken.py"
    (repo / test).write_text("def test_broken():\n    assert False\n")
    _work_item(repo, [test])

    def known(*args: object) -> set[tuple[str, str, str]]:
        return {(repo.name, "pytest-mapped", receipts.targets_hash_for([test]))}

    monkeypatch.setattr(receipts, "known_flaky_steps", known)
    cfg = paths.resolve()
    before = _state(work.db_path(cfg, repo))
    blocked = _invoke(capsys, repo, "work", "submit", "sample", "--strict", expected=3)
    assert len(blocked["land_check"]["steps"][-1]["execution"]["attempts"]) == 2
    _only_the_hand_in(
        before, _state(work.db_path(cfg, repo)), "returned", "check:pytest-mapped"
    )
    with receipts.open_db(cfg, repo) as db:
        assert db is not None
        assert (
            db.execute("SELECT COUNT(*) FROM step_history WHERE ok=0").fetchone()[0]
            == 2
        )


def test_removed_target_needs_no_mapping(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.org")
    (repo / ".git/info/exclude").write_text(".venv\n")
    src = repo / "src"
    src.mkdir()
    keep, gone = "src/keep.py", "src/gone.py"
    for filename in (keep, gone):
        (repo / filename).write_text("value = 1\n")
    (src / "test_keep.py").write_text("def test_keep():\n    pass\n")
    (src / "test_old.py").write_text(
        "import gone\nraise AssertionError('not selected')\n"
    )
    git(repo, "add", "--", "src", "pytest.ini")
    git(repo, "commit", "-qm", "base")
    git(repo, "rm", "-q", "--", gone)
    (repo / keep).write_text("value = 2\n")
    result = _invoke(capsys, repo, "land-check", "--strict", keep, gone, expected=0)
    assert result["missing"] == [gone] and set(result["targets"]) == {keep, gone}
    assert not result["actionable_failures"] and result["receipt"]["run_tests"]
    tree = receipts.compute_tree_fingerprint(repo, [keep, gone]).tree_sha
    assert result["receipt"]["tree_sha"] == tree


@pytest.mark.parametrize("mixed", [False, True])
def test_strict_rejects_unknown_missing_targets_without_a_receipt(
    repo: Path, capsys: pytest.CaptureFixture[str], mixed: bool
) -> None:
    git(repo, "init", "-q", "-b", "main")
    (repo / "keep.py").write_text("value = 1\n")
    (repo / "test_keep.py").write_text("def test_keep():\n    pass\n")
    targets = ["keep.py"] if mixed else []
    targets.append("kep.py")
    report = _invoke(capsys, repo, "land-check", "--strict", *targets, expected=3)
    assert not report["ok"] and not report["receipt"]
    assert [(r["rule"], r["path"]) for r in report["actionable_failures"]] == [
        ("strict.missing_target", "kep.py")
    ]
    assert "mapping" not in report["actionable_failures"][0]["fix"]
    _work_item(repo, targets)
    before = _state()
    submitted = _invoke(
        capsys, repo, "work", "submit", "sample", "--strict", expected=3
    )
    assert not submitted["comment_posted"]
    _only_the_hand_in(before, _state(), "unknown", "missing_file")
