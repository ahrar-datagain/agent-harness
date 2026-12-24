"""Repository-scoped verification in a plain container of independent projects."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core import paths, radar, verify


def test_each_repo_owns_its_mapped_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ws = tmp_path / "workspace"
    api, web = ws / "backend", ws / "frontend"
    for repo in api, web:
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=10)
    (api / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (api / "pytest.ini").write_text("[pytest]\n")
    (web / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
    (ws / "app.py").write_text("raise AssertionError('foreign package')\n")
    monkeypatch.setenv("PYTHONPATH", str(ws))
    monkeypatch.setenv("VIRTUAL_ENV", str(ws / ".venv"))
    (api / "app.py").write_text("value = 7\n")
    (api / "models.py").write_text("model = 1\n")
    (api / "test_app.py").write_text(
        "import sys\nfrom pathlib import Path\n\nimport app\n\n\n"
        "def test_owner():\n"
        '    assert Path.cwd().name == "backend"\n'
        '    assert Path(sys.executable).parent == Path.cwd() / ".venv" / "bin"\n'
        "    assert app.value == 7\n"
    )
    (web / "widget.mjs").write_text("export const value = 9;")
    (web / "widget.test.mjs").write_text(
        'import test from "node:test"; import assert from "node:assert/strict";'
        'import {value} from "./widget.mjs";'
        'test("owner", () => {assert.equal(value,9);assert(process.cwd().endsWith("/frontend"));})'
    )
    targets = [
        "backend/app.py",
        "backend/models.py",
        "backend/test_app.py",
        "frontend/widget.mjs",
        "frontend/widget.test.mjs",
    ]
    cfg, actor = paths.resolve(), radar.current_actor()
    first = verify.verify_changed(cfg, ws, actor, targets)
    assert first["ok"] and not first["cached"], [
        step["output"] for step in first["steps"] if not step["ok"]
    ]
    assert {
        s["repo"] for s in first["steps"] if s["name"] in ("pytest-mapped", "node-test")
    } == {"frontend", "backend"}
    assert verify.verify_changed(cfg, ws, actor, targets)["cached"]
    (web / "package.json").unlink()
    missing = verify.verify_changed(cfg, ws, actor, targets)
    assert not missing["ok"] and not missing["cached"]
    assert missing["status"] == "unverified"
    assert "no test command known for frontend" in missing["steps"][-1]["output"]
    assert not missing["receipt"]["ok"]
    assert not verify.verify_changed(cfg, ws, actor, targets)["cached"]


def test_unknown_missing_and_declared_test_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli.radar import run_verify_changed

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "example"
    repo.mkdir()
    target = repo / "test_work.py"
    target.write_text("def test_run():\n    pass\n")
    args = ["--workspace", str(repo), "--json", target.name]
    assert run_verify_changed(args) == 3
    unknown = json.loads(capsys.readouterr().out)
    assert unknown["status"] == "unverified"
    assert not unknown["receipt"]["ok"] and not unknown["receipt"]["run_tests"]
    policy = repo / ".harness.toml"
    policy.write_text(
        '[verify.commands."."]\npytest = ["tools/bin/python", "-m", "pytest"]\n'
    )
    assert run_verify_changed(args) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable_runner"
    (repo / "tools").symlink_to(sys.prefix, target_is_directory=True)
    assert run_verify_changed(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"


def test_legacy_and_changed_mapped_inputs_are_not_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import receipts

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "single project"
    repo.mkdir()
    (repo / "pytest.ini").touch()
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "item.py").write_text("n = 2\n")
    target = repo / "test_item.py"
    target.write_text("def test_item():\n    pass\n")
    cfg, actor = paths.resolve(), radar.current_actor()
    files = ["item.py"]
    fp = receipts.compute_tree_fingerprint(repo, files)
    old = receipts.save_receipt(
        cfg,
        repo,
        actor,
        fingerprint=fp,
        targets=files,
        sensor_findings=[],
        steps=[{"name": "pytest-mapped", "ok": True, "repo": repo.name}],
        ok=True,
        duration_ms=5,
        run_tests=True,
    )
    assert receipts.get_receipt(cfg, repo, old["receipt_id"]) is not None
    assert not receipts.receipt_has_executed_tests(old)
    assert (
        receipts.lookup_fresh_receipt(cfg, repo, fingerprint=fp, require_tests=True)
        is None
    )
    first = verify.verify_changed(cfg, repo, actor, files)
    assert first["ok"] and not first["cached"]
    assert verify.verify_changed(cfg, repo, actor, files)["cached"]
    target.write_text("def test_item():\n    assert False\n")
    assert (
        receipts.lookup_latest_receipt_by_tree(
            cfg,
            repo,
            repo=fp.repo,
            tree_sha=fp.tree_sha,
            targets_hash=fp.targets_hash,
            require_tests=True,
        )
        is None
    )
    latest = verify.verify_changed(cfg, repo, actor, files)
    assert latest["status"] == "failed" and not latest["cached"]
