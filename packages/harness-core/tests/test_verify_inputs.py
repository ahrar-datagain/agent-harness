"""A passing mapped step describes the checkout that supplied its dependencies."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, receipts, verify, verify_plan
from harness_core.leak.repository import git


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "fixture"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "config", "user.name", "Fixture")
    git(folder, "config", "user.email", "test@example.org")
    (folder / ".git/info/exclude").write_text(".venv\n__pycache__/\n")
    (folder / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (folder / "pytest.ini").touch()
    (folder / "service.py").write_text("value = 1\n")
    (folder / "test_service.py").write_text(
        "import service\n\n\ndef test_contract(expected):\n    assert service.value == expected\n"
    )
    (folder / "conftest.py").write_text("""import pytest


@pytest.fixture
def expected():
    return 1
""")
    (folder / "note.md").write_text("before\n")
    git(
        folder,
        "add",
        "--",
        "service.py",
        "test_service.py",
        "conftest.py",
        "pytest.ini",
        "note.md",
    )
    git(folder, "commit", "-qm", "base")
    return folder


def _verify(repo: Path, *targets: str, whole: bool = False) -> dict[str, Any]:
    return verify.verify_changed(
        paths.resolve(),
        repo,
        radar.current_actor(),
        targets or ["service.py"],
        retry_flaky=False,
        whole_tree=whole,
    )


def _branch(repo: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    return receipts.lookup_latest_receipt_by_tree(
        paths.resolve(),
        repo,
        repo=record["repo"],
        tree_sha=record["tree_sha"],
        targets_hash=record["targets_hash"],
        require_tests=True,
    )


@pytest.mark.parametrize("kind", ["python", "node"])
def test_dirty_dependency_cannot_hide_a_failure(repo: Path, kind: str) -> None:
    target, helper = "service.py", repo / "conftest.py"
    if kind == "node":
        target, helper = "a.test.mjs", repo / "data.mjs"
        (repo / "package.json").write_text('{"scripts":{"test":"node --test"}}')
        (repo / target).write_text(
            'import test from "node:test"; import {strictEqual} from "node:assert";'
            'import {value} from "./data.mjs"; test("value",()=>strictEqual(value,1));'
        )
        helper.write_text("export const value = 1;\n")
        git(repo, "add", "--", target, helper.name, "package.json")
        git(repo, "commit", "-qm", "node")
    original = helper.read_text()
    first = _verify(repo, target)
    assert first["ok"] and not first["cached"]
    assert _verify(repo, target)["cached"]
    helper.write_text(original.replace("1", "209"))
    failed = _verify(repo, target)
    assert not failed["cached"] and not failed["ok"]
    assert failed["tree_sha"] == first["tree_sha"]
    assert "209" in failed["steps"][-1]["output"]
    helper.write_text(original)
    assert _verify(repo, target)["ok"]
    assert _verify(repo, target)["cached"]


def test_strict_check_reruns_with_new_ignored_fixture(repo: Path) -> None:
    folder = repo / "tests"
    folder.mkdir()
    git(repo, "mv", "test_service.py", "tests/test_service.py")
    git(repo, "commit", "-qm", "nested")
    (repo / ".git/info/exclude").write_text(".venv\n__pycache__/\n/tests/conftest.py\n")
    args = ["land-check", "--workspace", str(repo), "--strict", "service.py"]
    assert harness_cli.main(args) == 0
    helper = folder / "conftest.py"
    helper.write_text((repo / "conftest.py").read_text().replace("1", "209"))
    assert harness_cli.main(args) == 3
    helper.unlink()
    assert harness_cli.main(args) == 0


def test_stable_dirt_is_local_evidence_only(repo: Path) -> None:
    baseline = _verify(repo, whole=True)
    assert baseline["ok"] and _branch(repo, baseline["receipt"])
    doc = repo / "note.md"
    doc.write_text("uncommitted\n")
    seen = _verify(repo, whole=True)
    assert seen["ok"] and not seen["cached"]
    assert seen["tree_sha"] == baseline["tree_sha"]
    assert _verify(repo, whole=True)["cached"]
    assert _branch(repo, seen["receipt"]) is None
    doc.write_text("before\n")
    assert _branch(repo, seen["receipt"]) is None
    assert not _verify(repo, whole=True)["cached"]


def test_movement_does_not_fail_the_test_or_supply_reusable_proof(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    execute = verify_plan.Plan.execute

    def change(plan: verify_plan.Plan):
        (repo / "note.md").write_text("during\n")
        return execute(plan)

    with monkeypatch.context() as patch:
        patch.setattr(verify_plan.Plan, "execute", change)
        assert harness_cli.main(["verify", "--workspace", str(repo), "service.py"]) == 0
        assert "not reusable" in capsys.readouterr().out
    cfg = paths.resolve()
    with receipts.open_db(cfg, repo) as db:
        rid = db.execute("SELECT receipt_id FROM receipts").fetchone()[0]
    row = receipts.get_receipt(cfg, repo, rid)
    assert row and row["ok"] and receipts.receipt_refusal(repo, row, require_tests=True)
    (repo / "note.md").write_text("before\n")
    assert not _verify(repo)["cached"]
    assert _verify(repo)["cached"]


def test_legacy_mapped_result_without_input_binding(repo: Path) -> None:
    first = _verify(repo, whole=True)
    assert first["ok"]
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        db.execute(
            "UPDATE receipts SET steps_json=json_set(steps_json, '$[#-1].plan_hash', ?) WHERE receipt_id=?",
            ("a" * 64, first["receipt_id"]),
        )
    assert _branch(repo, first["receipt"]) is None
    assert not _verify(repo, whole=True)["cached"]
    assert _verify(repo, whole=True)["cached"]


def test_loader_probes_and_plain_directory_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "plain"
    root.mkdir()
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "pytest.ini").touch()
    (root / "test_plain.py").write_text("def test_ok():\n    pass\n")
    assert harness_cli.main(["verify", "--workspace", str(root), "test_plain.py"]) == 0
    assert "Without Git" in capsys.readouterr().out
    (root / "marker").touch()
    assert _verify(root, "test_plain.py")["cached"]
    (root / "conftest.py").write_text("raise ValueError('fixture changed')\n")
    failed = _verify(root, "test_plain.py")
    assert not failed["ok"] and not failed["cached"]


def test_index_bytes_modes_names_and_loader_ancestors(repo: Path) -> None:
    def state():
        return verify_plan.snapshot(
            repo, ["service.py"], ["src/more/test_mod.py"], ["src/more/test.mjs"]
        )

    initial = state()
    assert initial.scope == "tree"
    doc = repo / "note.md"
    doc.write_text("stage one")
    git(repo, "add", "--", doc.name)
    doc.write_text("working")
    first = state()
    doc.write_text("stage two")
    git(repo, "add", "--", doc.name)
    doc.write_text("working")
    second = state()
    assert first != second and first.scope == second.scope == "local"
    doc.chmod(0o755)
    assert state() != second
    git(repo, "mv", "--", doc.name, "new\n name.md")
    renamed = state()
    assert renamed != second and renamed.scope == "local"
    (repo / "new\n name.md").unlink()
    removed = state()
    assert removed != renamed and removed.scope == "local"
    (repo / "src/more").mkdir(parents=True)
    (repo / ".git/info/exclude").write_text(".venv\n/src/\n")
    for config in (
        "src/package.json",
        "src/more/pytest.ini",
        "src/pyproject.toml",
        "src/conftest.py",
    ):
        before = state()
        path = repo / config
        path.touch()
        assert state() != before
        path.write_text("ignored but loaded")
        assert state() != before
        path.unlink()
        assert state() == before


def test_unreadable_local_state_is_not_a_pass_for_reuse(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import verify_inputs

    assert _verify(repo)["ok"]

    def unavailable(_: Path) -> bytes:
        raise PermissionError

    monkeypatch.setattr(verify_inputs, "_contents", unavailable)
    (repo / "note.md").write_text("unreadable\n")
    result = _verify(repo)
    assert result["ok"] and not result["cached"]
    assert "not reusable" in result["steps"][-1]["reuse_error"]
    assert not _verify(repo)["cached"]


def test_inventory_cost_is_batched(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    clean = repo / "clean"
    clean.mkdir()
    sample = repo / "note.md"
    for i in range(10_000):
        os.link(sample, clean / str(i))
    git(repo, "add", "--", "clean")
    git(repo, "commit", "-qm", "clean paths")
    data = repo / "untracked"
    data.mkdir()
    template = data / "0"
    template.write_text("only in the checkout\n")
    blob = git(repo, "hash-object", "--", str(template)).decode().strip()
    commands: list[str] = []
    opened: list[Path] = []
    connects: list[str] = []
    launch = subprocess.Popen
    connect = sqlite3.connect
    original = builtins.open

    def track(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        commands.append(
            "status"
            if "status" in cmd
            else "check-ignore"
            if "check-ignore" in cmd
            else "unexpected"
        )
        return launch(cmd, *args, **kwargs)

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connects.append("sqlite")
        return connect(*args, **kwargs)

    def opened_file(path: Path, mode: str, **kwargs: Any) -> Any:
        opened.append(path)
        return original(path, mode, **kwargs)

    def measure(targets: int, dirty: int) -> None:
        commands.clear()
        opened.clear()
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", track)
            patch.setattr(sqlite3, "connect", trace)
            patch.setattr(builtins, "open", opened_file)
            snapshot = verify_plan.snapshot(
                repo, [f"clean/{n}" for n in range(targets)], ["test_service.py"], []
            )
        assert snapshot.scope == "local"
        assert commands == ["status", "check-ignore"] and not connects
        assert len(opened) == dirty and all(p.parent == data for p in opened)
        print(
            "inventory",
            targets,
            dirty,
            commands,
            len(opened),
            "opened, no SQL or clean opens",
        )

    measure(1, 1)
    measure(1000, 1)
    for i in range(1, 1000):
        os.link(template, data / str(i))
    measure(1, 1000)
    measure(1000, 1000)
    assert (
        git(repo, "cat-file", "--batch-check", data=(blob + "\n").encode())
        .decode()
        .strip()
        == f"{blob} missing"
    )


def test_output_paths_are_local_and_bounded(repo: Path) -> None:
    test = repo / "test_service.py"
    test.write_text(
        "from pathlib import Path\n\n\n"
        "def test_outputs():\n"
        "    for number in range(7):\n"
        "        Path(f'result-{number}').touch()\n"
    )
    # Keep the emitting test itself on the tree. Only its outputs move.
    git(repo, "commit", "-qm", "emitter", "--", test.name)
    result = _verify(repo)
    assert result["ok"] and not result["cached"]
    note = result["steps"][-1]["reuse_error"]
    assert "7" in note and "result-0" in note and "result-6" not in note
    assert str(repo) not in note
    proof = result["receipt"]["proof_plan"]
    assert proof["scope"] == "moved" and proof["path_count"] == 7
    assert proof["paths"] == []
    assert result["verification_proof"]["paths"] == ["result-0", "result-1", "result-2"]
    assert "result-0" not in str(result["receipt"]["steps"])
    assert verify.proof_refusals(repo, [(result["receipt"], True)]) == {
        (result["receipt_id"], True): "proof_surroundings_local"
    }
    from harness_core import telemetry

    with telemetry.open_db(paths.resolve(), write=False) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE meta LIKE '%result-0%' OR path LIKE '%result-0%'"
            ).fetchone()[0]
            == 0
        )
    assert not _verify(repo)["cached"]


def test_linked_parent_preserves_local_cache(repo: Path) -> None:
    alias = repo.parent / "linked"
    alias.symlink_to(repo.parent, target_is_directory=True)
    (repo / "note.md").write_text("outside selection\n")
    first = _verify(alias / repo.name)
    again = _verify(alias / repo.name)
    assert first["ok"] and not first["cached"]
    assert again["cached"] and again["receipt_id"] == first["receipt_id"]


@pytest.mark.parametrize("staged", [False, True])
def test_branch_proof_ignores_later_landing_edits(repo: Path, staged: bool) -> None:
    from harness_core import land

    git(repo, "switch", "-qc", "source")
    (repo / "service.py").write_text("value = 1  # source\n")
    git(repo, "commit", "-qm", "change", "--", "service.py")
    source = _verify(repo, whole=True)
    assert source["ok"]
    git(repo, "switch", "-q", "main")

    def preview() -> dict[str, Any]:
        return land.land_branch(
            paths.resolve(),
            repo,
            radar.current_actor(),
            "source",
            into_ref="main",
            run_tests=True,
        )

    assert preview()["receipt"]["receipt_id"] == source["receipt_id"]
    doc = repo / "note.md"
    doc.write_text("outside selection\n")
    if staged:
        git(repo, "add", "--", doc.name)
    assert _branch(repo, source["receipt"]) is None
    ready = preview()
    assert (
        ready["verdict"] == "READY"
        and ready["receipt"]["receipt_id"] == source["receipt_id"]
    )
    assert ready["receipt"]["portable_proof"] and not ready["receipt"]["cached"]
    assert (
        ready["verification_proof"]["grade"]
        == ready["receipt"]["proof_grade"]
        == "exact_tree"
    )
    assert not git(repo, "status", "--porcelain").strip().endswith(b"service.py")
    with receipts.open_db(paths.resolve(), repo, write=True) as db:
        db.execute("UPDATE receipts SET created_at=created_at-7200")
    blocked = preview()
    assert blocked["verdict"] == "BLOCKED" and not blocked["receipt"]
    assert "source checkout" in " ".join(blocked["reasons"])
    assert blocked["verification_proof"]["code"] == "proof_stale"


def test_plain_and_git_steps_get_their_own_input_notes(repo: Path) -> None:
    workspace = repo.parent
    (workspace / "pytest.ini").touch()
    (workspace / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (workspace / "test_plain.py").write_text("def test_local():\n    pass\n")
    result = _verify(workspace, "fixture/service.py", "test_plain.py")
    assert result["ok"]
    by_repo = {s["repo"]: s for s in result["steps"] if s["name"] == "pytest-mapped"}
    assert set(by_repo) == {workspace.name, repo.name}
    assert "Without Git" in by_repo[workspace.name]["input_note"]
    assert "input_note" not in by_repo[repo.name]
