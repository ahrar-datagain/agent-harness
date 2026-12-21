"""Exercise the launcher wiring without needing CI services or a browser."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = ".venv/bin/python -I -m harness_evidence.suite"


def _jobs(name: str) -> dict[str, Any]:
    path = ROOT / ".github/workflows" / name
    return yaml.safe_load(path.read_text())["jobs"]


@pytest.mark.parametrize("name", ["ci.yml", "macos-skills.yml"])
def test_launch_commands(name: str) -> None:
    jobs = _jobs(name)
    if name == "ci.yml":
        assert jobs["check"]["name"] == "lock, lint, format, types, tests"
        assert jobs["mapped-node"]["name"] == "Mapped Node tests (${{ matrix.node }})"
    scripts = [s["run"] for job in jobs.values() for s in job["steps"] if "run" in s]
    for script in scripts:
        subprocess.run(["bash", "-n"], input=script, text=True, timeout=5, check=True)
        if any(
            s in script
            for s in (
                "-m pytest",
                "no-sync pytest",
                "node --test",
                "check.sh",
                "team.mjs",
                "check_video_frames.py",
            )
        ):
            assert LAUNCH in script and "no-sync pytest" not in script
    commands = "\n".join(scripts)
    assert "--wheel-cache" in commands and "UV_CACHE_DIR" in commands
    if name == "ci.yml":
        assert "--browser-module" in commands and "--chrome-bin" in commands
        assert commands.count("--junitxml=") == 2
        assert "EXPECTED_NODE_BIN" in commands
