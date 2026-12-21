"""Real Node test-runner progress, independent of user output."""

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, radar, verify


def assert_ran_selected_node(step: dict[str, Any]) -> None:
    import os

    expected = os.environ.get("EXPECTED_NODE_BIN") or shutil.which("node")
    assert step["command"][0] == expected
    assert expected and expected in step["runtime"] and "Node v" in step["runtime"]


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
    assert report["status"] == "unverified" and not report["ok"], [
        step["output"] for step in report["steps"] if not step["ok"]
    ]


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
    assert report["status"] == "passed", [
        step["output"] for step in report["steps"] if not step["ok"]
    ]
    assert report["steps"][0]["duration_ms"] > 3000
    assert_ran_selected_node(report["steps"][0])
    stuck = repo / "stuck.test.mjs"
    stuck.write_text(
        'import test from "node:test"; test("stall", () => new Promise(resolve => {'
        'setInterval(() => console.log("noise"), 100); setTimeout(resolve, 20000); }));'
    )
    report = verify.verify_changed(cfg, repo, actor, [script, stuck])
    assert report["status"] == "timeout", [
        step["output"] for step in report["steps"] if not step["ok"]
    ]
    assert report["steps"][0]["active_file"] == stuck.name
    assert not report["receipt"]["ok"]


def test_old_node_has_version_specific_reason(tmp_path: Path) -> None:
    from harness_core.mapped_runner import run_node

    node = tmp_path / "node"
    node.write_text("#!/bin/sh\necho v22.9.0\n")
    node.chmod(0o700)
    result = run_node(tmp_path, "sample", [str(node), "--test"], ["case.test.mjs"], 10)
    assert result.status == "unverified"
    assert "22.9.0" in result.output and "22.10.0" in result.output, result.output


@pytest.mark.parametrize("with_entry_file", [False, True], ids=["node22", "node24"])
def test_worker_and_case_events_have_different_meanings(
    tmp_path: Path, with_entry_file: bool
) -> None:
    """Replay the relevant fields from the two native event streams on either runtime."""
    import os
    import subprocess

    from harness_core import mapped_runner

    reporter = (
        Path(mapped_runner.__file__).with_name("_verify_plugins") / "node_progress.mjs"
    )
    relative = "entry.test.mjs"
    file = str(tmp_path / relative)
    worker = {"file": file, "name": relative, "line": 1, "column": 1, "nesting": 0}
    case = {
        "file": str(tmp_path / "imported.mjs"),
        "name": "ok",
        "line": 2,
        "column": 1,
        "nesting": 0,
    }
    summary = {"file": file, "counts": {"passed": 1, "skipped": 0}}
    if with_entry_file:
        case["entryFile"] = file
        summary["entryFile"] = file
    stream = [
        {"type": "test:dequeue", "data": worker},
        {"type": "test:dequeue", "data": case},
        {
            "type": "test:complete",
            "data": {**case, "details": {"type": "test", "passed": True}},
        },
        {"type": "test:summary", "data": summary},
        {
            "type": "test:complete",
            "data": {**worker, "details": {"type": "test", "passed": True}},
        },
        {"type": "test:summary", "data": {"counts": {"passed": 1}}},
    ]
    script = """const {default: run}=await import(process.argv[1]);
    for await(const _ of run(JSON.parse(process.argv[2]))) {}"""
    output = subprocess.check_output(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            reporter.as_uri(),
            json.dumps(stream),
        ],
        cwd=tmp_path,
        env={**os.environ, "HARNESS_PROGRESS_FD": "1"},
        timeout=15,
        text=True,
    )
    events = [json.loads(line) for line in output.splitlines()]
    assert [file for phase, file in events if phase == "executed"] == [relative], events
    assert [file for phase, file in events if phase == "worker"] == [relative], events


def test_node_without_process_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _node_project(tmp_path, monkeypatch)
    (repo / ".harness.toml").write_text(
        '[verify.commands."."]\nnode = ["node", "--test", "--test-isolation=none"]\n'
    )
    test = repo / "inline.test.mjs"
    test.write_text('import test from "node:test"; test("inline", () => {});')
    result = verify.verify_changed(paths.resolve(), repo, radar.current_actor(), [test])
    step = result["steps"][0]
    assert result["ok"], step["output"]
    assert_ran_selected_node(step)
    for content in (
        'console.log("no test");',
        'import test from "node:test"; test.skip("skip", () => {});',
    ):
        test.write_text(content)
        empty = verify.verify_changed(
            paths.resolve(), repo, radar.current_actor(), [test]
        )
        assert empty["status"] == "unverified", empty["steps"]
