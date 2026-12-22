"""Exercise the actual Actions reuse decision offline, with a stub for the runs API."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness_core.mapped_runner import NODE_CI_LINES

ROOT = Path(__file__).resolve().parents[1]


def jobs() -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def test_pr_checks_the_candidate_sha_and_the_selected_node() -> None:
    config = jobs()
    for name in ("prepare", "parts", "check", "mapped-node"):
        (checkout,) = (
            s
            for s in config[name]["steps"]
            if s.get("uses", "").startswith("actions/checkout@")
        )
        assert (
            checkout["with"]["ref"]
            == "${{ github.event.pull_request.head.sha || github.sha }}"
        )
        assert checkout["with"]["persist-credentials"] is False
    assert config["prior"]["if"] == "github.event_name == 'push'"
    assert config["prepare"]["needs"] == "prior"
    assert "needs.prior.outputs.reuse != 'true'" in config["prepare"]["if"]
    assert config["prepare"]["steps"][1]["with"]["node-version-file"] == ".node-version"
    assert (ROOT / ".node-version").read_text().strip() == "26"
    assert config["check"]["name"] == "lock, lint, format, types, tests"
    assert config["mapped-node"]["name"] == "Mapped Node tests (${{ matrix.node }})"
    assert config["mapped-node"]["strategy"]["matrix"]["node"] == [
        str(line) for line in NODE_CI_LINES
    ]
    assert config["check"]["needs"] == ["prior", "prepare", "parts"]
    # These three jobs report only their own Node compatibility results.
    assert config["mapped-node"]["needs"] == "prior"
    node_steps = config["mapped-node"]["steps"]
    assert node_steps[1]["if"] == "env.REUSE == 'true'"
    assert all(step["if"] == "env.REUSE != 'true'" for step in node_steps[2:])
    for name in ("prepare", "parts", "mapped-node"):
        installs = [
            s for s in config[name]["steps"] if "uv python install" in s.get("run", "")
        ]
        assert len(installs) == 1 and installs[0]["timeout-minutes"] == 5
    for name in ("check", "mapped-node"):
        assert config[name]["if"] == "${{ always() }}"
        assert any(
            step.get("if") == "${{ cancelled() }}" and step.get("run") == "exit 1"
            for step in config[name]["steps"]
        )
        assert "needs.prior.result == 'success'" in config[name]["env"]["REUSE"]
    assert config["parts"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"part": [1, 2, 3, 4]},
    }
    assert config["parts"]["needs"] == "prepare"
    prepare = "\n".join(step.get("run", "") for step in config["prepare"]["steps"])
    assert "pytest_parts plan" in prepare and "--parts 4" in prepare
    assert "--separate-file tests/test_harness_v33.py" in prepare
    assert "--separate-file tests/test_ui_visual_proof.py" in prepare
    required = [
        line.split()[1]
        for line in prepare.splitlines()
        if line.strip().startswith("--require-pass ")
    ]
    assert len(set(required)) == 4
    for node in required:
        path, test = node.split("::")
        assert f"def {test}(" in (ROOT / path).read_text()
    for script in ("ux.test.mjs", "check.sh", "team.mjs"):
        assert prepare.count("integrations/playwright/" + script) == 1
    assert any(
        step.get("env", {}).get("HARNESS_PLAYWRIGHT_MODULE")
        for step in config["parts"]["steps"]
    )
    read = next(s for s in config["check"]["steps"] if "pattern" in s.get("with", {}))
    assert read["with"]["merge-multiple"] is False


def _step(job: str, name: str, env: dict[str, str]) -> int:
    step = next(s for s in jobs()[job]["steps"] if s.get("name") == name)
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        env=env,
        timeout=10,
    ).returncode


@pytest.mark.parametrize("state", ["success", "failure", "cancelled", "skipped", ""])
def test_failed_dependencies_cannot_make_a_required_name_green(
    tmp_path: Path, state: str
) -> None:
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.defpath,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "REUSE": "false",
        "PREPARE": state,
        "PARTS": state,
        "REVISION": "1" * 40,
        "ATTEMPT": "12-1",
        "DIGEST": "a" * 64,
        "RUNNER_TEMP": str(tmp_path),
    }
    assert (_step("check", "Check prerequisites", env) == 0) == (state == "success")
    # Even a complete set of artifacts cannot override a failed worker.
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o700)
    assert (_step("check", "Compare assignments and outcomes", env) == 0) == (
        state == "success"
    )
    fake.write_text("#!/bin/sh\nexit 1\n")
    assert _step("check", "Compare assignments and outcomes", env) != 0


def test_reuse_requires_the_prior_run_id_and_skipped_work(tmp_path: Path) -> None:
    env = {
        "PATH": os.defpath,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_SERVER_URL": "https://example.org",
        "GITHUB_REPOSITORY": "org/repo",
        "REUSE": "true",
        "PRIOR_RUN": "42",
        "PREPARE": "skipped",
        "PARTS": "skipped",
        "REVISION": "1" * 40,
    }
    assert _step("check", "Check prerequisites", env) == 0
    assert "/runs/42" in (tmp_path / "summary").read_text()
    for change in ({"PRIOR_RUN": ""}, {"PREPARE": "failure"}, {"PARTS": "cancelled"}):
        assert _step("check", "Check prerequisites", env | change) != 0


@pytest.mark.parametrize(
    "case",
    [
        "green",
        "wrong-sha",
        "missing-id",
        "failed",
        "cancelled",
        "pending",
        "different-event",
        "fork",
        "missing",
        "malformed",
        "outage",
    ],
)
def test_only_the_same_green_pr_run_replaces_the_push_suite(
    tmp_path: Path, case: str
) -> None:
    run = dict(
        head_sha="1" * 40,
        event="pull_request",
        status="completed",
        conclusion="success",
        head_repository={"id": 123},
        id=42,
    )
    if case == "missing-id":
        del run["id"]
    if case == "wrong-sha":
        run["head_sha"] = "2" * 40
    if case in ("failed", "cancelled"):
        run["conclusion"] = case
    if case == "pending":
        run["status"] = "in_progress"
    if case == "different-event":
        run["event"] = "push"
    if case == "fork":
        run["head_repository"] = {"id": 456}
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\n[ -n "$ANSWER" ] || exit 1\nprintf \'%s\' "$ANSWER"\n')
    gh.chmod(0o700)
    out = tmp_path / "out"
    answer = json.dumps({"workflow_runs": [] if case == "missing" else [run]})
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.defpath,
        "GITHUB_SHA": "1" * 40,
        "GITHUB_REPOSITORY_ID": "123",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_OUTPUT": str(out),
        "ANSWER": "" if case == "outage" else "?" if case == "malformed" else answer,
    }
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", jobs()["prior"]["steps"][0]["run"]],
        env=env,
        check=True,
        timeout=10,
    )
    assert ("reuse=true" in out.read_text().splitlines()) == (case == "green")
