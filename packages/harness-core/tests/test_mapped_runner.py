"""Mapped runner progress and execution evidence, independent of user output."""

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import mapped_runner, paths, radar, receipts, verify, verify_plan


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


def _reporter_events(tmp_path: Path, stream: list[dict[str, Any]]) -> list[list[str]]:
    import os
    import subprocess

    script = """const {default: run}=await import(process.argv[1]);
    async function* replay() {
      for (const event of JSON.parse(process.argv[2])) {
        if (event.cut) throw new Error("cut stream");
        yield event;
      }
    }
    try { for await (const _ of run(replay())) {} }
    catch (error) { if (error.message !== "cut stream") throw error; }"""
    output = subprocess.check_output(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            mapped_runner.NODE_REPORTER.as_uri(),
            json.dumps(stream),
        ],
        cwd=tmp_path,
        env={**os.environ, "HARNESS_PROGRESS_FD": "1", "HARNESS_NODE_INLINE": "0"},
        timeout=15,
        text=True,
    )
    return [json.loads(line) for line in output.splitlines()]


def test_interleaved_worker_summaries(tmp_path: Path) -> None:
    # Native two-file order on 24.22.2: a reports before its wrapper finishes,
    # z reports after both wrappers finish. The aggregate has no file.
    def worker(phase: str, name: str) -> dict[str, Any]:
        return {
            "type": phase,
            "data": {"name": name, "file": str(tmp_path / name), "nesting": 0},
        }

    def summary(name: str, success: bool = True) -> dict[str, Any]:
        return {
            "type": "test:summary",
            "data": {
                "file": str(tmp_path / name),
                "entryFile": str(tmp_path / name),
                "success": success,
                "counts": {"tests": 1, "passed": int(success)},
            },
        }

    a, z = "a.test.mjs", "z.test.mjs"
    start = [worker("test:dequeue", a), worker("test:dequeue", z)]
    end = [worker("test:complete", a), worker("test:complete", z)]
    stream = [
        *start,
        summary(a),
        *end,
        summary(z),
        summary("unknown.test.mjs"),
        {
            "type": "test:summary",
            "data": {"success": True, "counts": {"passed": 2, "tests": 2}},
        },
    ]
    events = _reporter_events(tmp_path, stream)
    assert sorted(f for phase, f in events if phase == "executed") == [a, z], events
    assert [f for phase, f in events if phase == "worker_done"] == [a, z]
    assert events[-1] == ["finished", ""]
    cut = _reporter_events(
        tmp_path, [*start, summary(a), *end, {"cut": True}, summary(z)]
    )
    assert not any(phase in ("finished", "executed") for phase, _ in cut)


@pytest.mark.parametrize(
    ("results", "expected"), [([True, True], 1), ([True, False], 0), ([False, True], 1)]
)
def test_latest_worker_summary_wins(
    tmp_path: Path, results: list[bool], expected: int
) -> None:
    name = "retry.test.mjs"
    worker = {"name": name, "file": str(tmp_path / name), "nesting": 0}
    stream: list[dict[str, Any]] = [{"type": "test:dequeue", "data": worker}]
    for success in results:
        stream.append(
            {
                "type": "test:summary",
                "data": {
                    "file": str(tmp_path / name),
                    "success": success,
                    "counts": {"tests": 1, "passed": int(success)},
                },
            }
        )
    stream.append({"type": "test:complete", "data": worker})
    events = _reporter_events(tmp_path, stream)
    assert events.count(["executed", name]) == expected, events


def test_two_passing_worker_files(tmp_path: Path) -> None:
    files = ["a.test.mjs", "z.test.mjs"]
    for name in files:
        (tmp_path / name).write_text(
            'import test from "node:test"; test("ok", () => {});'
        )
    step = mapped_runner.run_node(
        tmp_path, "project", ["node", "--test", "--test-concurrency=2"], files, 15
    )
    assert step.ok and step.execution is not None, step
    assert step.execution["attempts"][0]["complete"]


@pytest.mark.parametrize("with_entry_file", [False, True], ids=["node22", "node24"])
def test_worker_and_case_events_have_different_meanings(
    tmp_path: Path, with_entry_file: bool
) -> None:
    """Replay the relevant fields from the two native event streams on either runtime."""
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
    summary = {
        "file": file,
        "success": True,
        "counts": {"passed": 1, "tests": 1, "skipped": 0},
    }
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
    events = _reporter_events(tmp_path, stream)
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
        'import test from "node:test"; test("skip", {skip: ""}, () => {});',
        'import test from "node:test"; test("todo", {todo: ""}, () => {});',
    ):
        test.write_text(content)
        empty = verify.verify_changed(
            paths.resolve(), repo, radar.current_actor(), [test]
        )
        assert empty["status"] == "unverified", empty["steps"]


def test_future_node_requires_actual_file_evidence(tmp_path: Path) -> None:
    from harness_core.mapped_runner import run_node

    # A version stub replays the native reporter protocol with the real
    # reporter module and supervisor, independently of the installed line.
    node = tmp_path / "future-node"
    node.write_text("""#!/bin/sh
if [ "$1" = --version ]; then echo v28.0.0; exit 0; fi
for arg in "$@"; do
  case "$arg" in --test-reporter=file:*) reporter=${arg#--test-reporter=};; esac
done
exec node --input-type=module -e '
  import {existsSync, readFileSync} from "node:fs";
  const {default: run}=await import(process.argv[1]);
  async function* replay() {
    yield* JSON.parse(readFileSync("stream.json"));
    if (existsSync("cut")) throw new Error("cut stream");
  }
  for await (const _ of run(replay())) {}
' "$reporter"
""")
    node.chmod(0o700)
    target = tmp_path / "target.test.mjs"
    worker = {"name": target.name, "file": str(target), "nesting": 0}
    summary = {
        "file": str(target),
        "counts": {"passed": 1, "tests": 1},
        "success": True,
    }

    def replay(data: dict[str, Any], *, inline: bool = False):
        command = [str(node), "--test"]
        if inline:
            command.append("--test-isolation=none")
            events = [{"type": "test:complete", "data": data}]
        else:
            events = [
                {"type": "test:dequeue", "data": worker},
                {"type": "test:summary", "data": data},
                {"type": "test:complete", "data": worker},
            ]
        (tmp_path / "stream.json").write_text(json.dumps(events))
        return run_node(tmp_path, "project", command, [target.name], 10)

    for invalid in (
        {"counts": {"passed": 1}},
        {"file": str(target)},
        {**summary, "counts": {"passed": "1", "tests": 1}},
        {**summary, "success": False},
    ):
        result = replay(invalid)
        assert not result.ok and result.status == "unverified", result
        assert "outside CI matrix" in result.runtime
    compatible = replay(summary)
    assert compatible.ok and "outside CI matrix" in compatible.runtime, compatible
    case = {
        "file": str(target),
        "name": "case",
        "details": {"passed": True, "type": "test"},
    }
    assert replay(case, inline=True).status == "unverified"
    assert replay({**case, "line": 2, "column": 1, "testNumber": 1}, inline=True).ok
    # The same valid summary as the passing control is provisional until EOF.
    (tmp_path / "cut").touch()
    cut = replay(summary)
    assert cut.status == "unverified" and cut.execution is not None
    assert "cut stream" in cut.output
    attempt = cut.execution["attempts"][0]
    assert not attempt["stream_complete"] and not attempt["complete"]
    assert attempt.get("observed_indexes") == []


def test_node_receipt_requires_same_reporter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _node_project(tmp_path, monkeypatch)
    test = repo / "case.test.mjs"
    test.write_text('import test from "node:test"; test("case", () => {});')
    reporter = tmp_path / "reporter.mjs"
    reporter.write_bytes(mapped_runner.NODE_REPORTER.read_bytes())
    monkeypatch.setattr(mapped_runner, "NODE_REPORTER", reporter)
    cfg, actor = paths.resolve(), radar.current_actor()
    assert verify.verify_changed(cfg, repo, actor, [test])["ok"]
    assert verify.verify_changed(cfg, repo, actor, [test])["cached"]
    reporter.write_text("export default async function* quiet() { yield ''; }")
    result = verify.verify_changed(cfg, repo, actor, [test])
    assert not result["cached"] and result["status"] == "unverified"


def test_pytest_skipped_file_is_not_credited(tmp_path: Path) -> None:
    files = ["test_skipped.py", "test_real.py"]
    (tmp_path / files[0]).write_text(
        "import pytest\n\ndef test_skip(): pytest.skip()\n"
    )
    (tmp_path / files[1]).write_text("def test_ok(): pass\n")
    result = mapped_runner.run_pytest(
        tmp_path, "sample", [sys.executable, "-m", "pytest"], files, 30
    )
    assert result.status == "unverified"
    evidence = result.to_dict()["execution"]
    assert evidence["schema"] == 1 and evidence["selected_count"] == 2
    assert result.command[-2:] == files
    attempt = evidence["attempts"][0]
    assert attempt["stream_complete"] and not attempt["complete"]
    assert attempt["observed_indexes"] == [1]


def test_failing_call_is_observed_but_later_files_are_unknown(tmp_path: Path) -> None:
    files = ["test_fail.py", "test_never.py"]
    (tmp_path / files[0]).write_text("def test_failure(): assert False\n")
    (tmp_path / files[1]).write_text("def test_next(): pass\n")
    result = mapped_runner.run_pytest(
        tmp_path, "sample", [sys.executable, "-m", "pytest", "-x"], files, 30
    )
    assert result.status == "failed"
    attempt = result.to_dict()["execution"]["attempts"][0]
    assert not attempt["complete"] and attempt["observed_indexes"] == [0]


def test_retry_retains_both_attempts_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
    files = ["test_first.py", "test_second.py"]
    (repo / files[0]).write_text(
        "from pathlib import Path\n\n\ndef test_once():\n"
        '    marker = Path("marker")\n    if not marker.exists():\n        marker.touch()\n        assert False\n'
    )
    (repo / files[1]).write_text("def test_ok():\n    pass\n")
    cfg, actor = paths.resolve(), radar.current_actor()
    key = (repo.name, "pytest-mapped", receipts.targets_hash_for(files))

    def known_flaky(*_: object) -> set[tuple[str, str, str]]:
        return {key}

    monkeypatch.setattr(receipts, "known_flaky_steps", known_flaky)
    report = verify.verify_changed(cfg, repo, actor, files)
    assert report["ok"] and report["flaky_warnings"], report["steps"]
    step = report["steps"][-1]
    first, last = step["execution"]["attempts"]
    assert first["status"] == "failed" and first["observed_indexes"] == [0]
    assert last["status"] == "passed" and last["complete"] and last["stream_complete"]
    assert "observed_indexes" not in last
    assert step["command"][-2:] == files
    assert "selected" not in step["execution"]
    cached = verify.verify_changed(cfg, repo, actor, files)
    assert cached["cached"] and cached["steps"][-1]["execution"] == step["execution"]
    assert cached["receipt_id"] == report["receipt_id"]
    # Existing successful steps with no execution object retain their cache
    # eligibility. Never invent file evidence when returning the older row.
    with receipts.open_db(cfg, repo, write=True) as db:
        assert db is not None
        db.execute(
            "UPDATE receipts SET steps_json=json_remove(steps_json, '$[#-1].execution') WHERE receipt_id=?",
            (report["receipt_id"],),
        )
    legacy = verify.verify_changed(cfg, repo, actor, files)
    assert legacy["cached"] and "execution" not in legacy["steps"][-1]


def test_node_without_positive_event_is_unknown(tmp_path: Path) -> None:
    test = "negative.test.mjs"
    (tmp_path / test).write_text(
        'import test from "node:test"; test("failure", () => { throw Error(); });'
    )
    result = mapped_runner.run_node(tmp_path, "sample", ["node", "--test"], [test], 30)
    assert result.status == "failed", result
    attempt = result.to_dict()["execution"]["attempts"][0]
    assert attempt["stream_complete"] and not attempt["complete"]
    assert attempt["observed_indexes"] == [] and "not_run" not in attempt


def test_truncated_stream_keeps_only_complete_positive_frames(tmp_path: Path) -> None:
    files = ["test_one.py", "test_two.py"]
    script = """import os
fd = int(os.environ["HARNESS_PROGRESS_FD"])
os.write(fd, b'["executed","test_one.py"]\\n["executed","foreign.py"]\\n["executed","test_two')
"""
    result = mapped_runner.run_pytest(
        tmp_path, "sample", [sys.executable, "-c", script], files, 10
    )
    assert result.status == "unverified"
    attempt = result.to_dict()["execution"]["attempts"][0]
    assert not attempt["stream_complete"] and not attempt["complete"]
    assert attempt["observed_indexes"] == [0]


def test_missing_runner_and_version_probe_keep_selection(tmp_path: Path) -> None:
    files = ["case.test.mjs"]
    no_command = verify_plan.Plan("node-test", tmp_path, "sample", [], files, "", 5)
    no_binary = mapped_runner.run_node(
        tmp_path, "sample", ["./missing", "--test"], files, 5
    )
    for step in (no_command.execute(), no_binary):
        assert not step.ok and step.execution is not None
        assert step.execution.get("selected") == files
        attempt = step.execution["attempts"][0]
        assert not attempt["stream_complete"] and not attempt["complete"]
        assert attempt.get("observed_indexes") == []


def test_complete_batch_stores_paths_once(tmp_path: Path) -> None:
    script = """import json, os, sys
fd = int(os.environ["HARNESS_PROGRESS_FD"])
for name in reversed(sys.argv[sys.argv.index("--") + 1:]):
    os.write(fd, (json.dumps(["executed", name]) + chr(10)).encode())
os.write(fd, b'["finished",""]' + bytes([10]))
"""
    for count in (1, 1000):
        files = [f"tests/test_{i:04}.py" for i in range(count)]
        step = mapped_runner.run_pytest(
            tmp_path, "sample", [sys.executable, "-c", script], files, 10
        )
        assert step.ok and step.execution is not None
        assert step.command[-count:] == files
        assert (
            step.execution["selected_count"] == count
            and "selected" not in step.execution
        )
        assert step.execution["attempts"][0]["complete"]
        assert "observed_indexes" not in step.execution["attempts"][0]
        assert json.dumps(step.to_dict()).count("tests/test_") == count


def test_mapped_pytest_keeps_source_assertions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    (tmp_path / "service.py").write_text(
        "def check():\n    assert False, 'source assertion still runs'\n"
    )
    (tmp_path / "test_service.py").write_text(
        "import service\n\n\ndef test_contract():\n    service.check()\n"
    )
    result = mapped_runner.run_pytest(
        tmp_path, "sample", [sys.executable, "-m", "pytest"], ["test_service.py"], 30
    )
    assert result.status == "failed"
    assert "source assertion still runs" in result.output


def test_mapped_pytest_uses_declared_warning_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONWARNINGS", "error")
    (tmp_path / "test_warning.py").write_text(
        "import warnings\n\n\ndef test_warning():\n    warnings.warn('sample warning')\n"
    )
    command = [sys.executable, "-m", "pytest"]
    files = ["test_warning.py"]
    default = mapped_runner.run_pytest(tmp_path, "sample", command, files, 30)
    assert default.status == "passed" and "sample warning" in default.output
    declared = mapped_runner.run_pytest(
        tmp_path, "sample", [*command, "-Werror"], files, 30
    )
    assert (
        declared.status == "failed" and "UserWarning: sample warning" in declared.output
    )


def test_mapped_pytest_uses_declared_plugin_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    metadata = tmp_path / "sample-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: sample\nVersion: 1.0\n"
    )
    (metadata / "entry_points.txt").write_text(
        "[pytest11]\nsample_plugin = sample_plugin\n"
    )
    (tmp_path / "sample_plugin.py").write_text(
        "import pytest\n\n\ndef pytest_configure():\n    pytest.sample_plugin = True\n"
    )
    (tmp_path / "test_plugin.py").write_text(
        "import pytest\n\n\ndef test_plugin():\n    assert hasattr(pytest, 'sample_plugin'), 'plugin missing'\n"
    )
    command = [sys.executable, "-m", "pytest"]
    files = ["test_plugin.py"]
    normal = mapped_runner.run_pytest(tmp_path, "sample", command, files, 30)
    assert normal.status == "passed", normal.output
    disabled = mapped_runner.run_pytest(
        tmp_path, "sample", [*command, "--disable-plugin-autoload"], files, 30
    )
    assert disabled.status == "failed" and "plugin missing" in disabled.output


def test_mapped_pytest_environment_upgrade_misses_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import verify_inputs

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "sample"
    repo.mkdir()
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "pytest.ini").touch()
    (repo / "test_service.py").write_text("def test_local():\n    pass\n")

    def check() -> dict[str, Any]:
        result = verify.verify_changed(
            paths.resolve(), repo, radar.current_actor(), ["test_service.py"]
        )
        assert result["ok"]
        return result

    with monkeypatch.context() as old:
        old.setattr(
            verify_plan, "PYTEST_LOCAL_DOMAIN", verify_inputs.DOMAIN, raising=False
        )
        previous = check()
    assert previous["steps"][-1]["plan_hash"].startswith("mapped-v2:")
    renewed = check()
    assert not renewed["cached"] and renewed["receipt_id"] != previous["receipt_id"]
    assert renewed["steps"][-1]["plan_hash"].startswith("mapped-pytest-v3:")
    again = check()
    assert again["cached"] and again["receipt_id"] == renewed["receipt_id"]
