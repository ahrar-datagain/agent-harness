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
    for name in ("check", "mapped-node"):
        job = config[name]
        assert job["needs"] == "prior"
        assert "needs.prior.outputs.reuse != 'true'" in job["if"]
        assert (
            job["steps"][0]["with"]["ref"]
            == "${{ github.event.pull_request.head.sha || github.sha }}"
        )
    assert config["prior"]["if"] == "github.event_name == 'push'"
    assert config["check"]["steps"][1]["with"]["node-version-file"] == ".node-version"
    assert (ROOT / ".node-version").read_text().strip() == "26"
    assert config["mapped-node"]["strategy"]["matrix"]["node"] == [
        str(line) for line in NODE_CI_LINES
    ]


@pytest.mark.parametrize(
    "case",
    [
        "green",
        "wrong-sha",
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
