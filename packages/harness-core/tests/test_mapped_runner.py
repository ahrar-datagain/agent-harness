"""Real Node test-runner progress, independent of user output."""

import json
from pathlib import Path

import pytest

from harness_core import paths, radar, verify


def _node_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "web"
    repo.mkdir()
    (repo / ".harness.toml").write_text("[verify]\ntest_idle_seconds = 3\n")
    (repo / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
    return repo


def test_node_requires_a_real_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _node_project(tmp_path, monkeypatch)
    test = repo / "skip.test.mjs"
    test.write_text('import test from "node:test"; test.skip("pending", () => {});')
    report = verify.verify_changed(paths.resolve(), repo, radar.current_actor(), [test])
    assert report["status"] == "unverified" and not report["ok"], report["steps"]


def test_node_progress_and_stalled_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _node_project(tmp_path, monkeypatch)
    script = repo / "busy.test.mjs"
    script.write_text(
        'import test from "node:test"; import { setTimeout } from "node:timers/promises";'
        'for (let i=0;i<5;i++) test("case "+i, () => setTimeout(800));'
    )
    cfg, actor = paths.resolve(), radar.current_actor()
    report = verify.verify_changed(cfg, repo, actor, [script])
    assert report["status"] == "passed", report["steps"]
    assert report["steps"][0]["duration_ms"] > 3000
    stuck = repo / "stuck.test.mjs"
    stuck.write_text(
        'import test from "node:test"; test("stall", () => new Promise(resolve => {'
        'setInterval(() => console.log("noise"), 100); setTimeout(resolve, 20000); }));'
    )
    report = verify.verify_changed(cfg, repo, actor, [script, stuck])
    assert report["status"] == "timeout", report["steps"]
    assert report["steps"][0]["active_file"] == stuck.name
    assert not report["receipt"]["ok"]
