"""Offline preflight for a commit before it leaves the checkout."""

import json
import os
import signal
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from harness_core import leak
from harness_core.errors import HarnessError

DRIVER = Path("packages/harness-cli/tests/release_matrix.py")


def resources_match(source: Path, installed: Path) -> bool:
    """Compare packaged data with the release tree, including every input slice."""

    def resources(root: Path) -> dict[Path, bytes]:
        paths = [
            root / "skills/budgets.toml",
            root / "matrix/cases.json",
            root / "matrix/inventory.json",
            *(root / "matrix/inputs").glob("*.json"),
        ]
        result: dict[Path, bytes] = {}
        for path in paths:
            if path.resolve() != path.absolute() or not path.is_file():
                raise ValueError
            result[path.relative_to(root)] = path.read_bytes()
        return result

    try:
        return resources(source) == resources(installed)
    except OSError, ValueError:
        return False


def scan_outputs(
    rules: leak.Ruleset, tree: Path, wheels: tuple[Path, ...]
) -> tuple[leak.Hit, ...]:
    hits = list(leak.scan_tree(rules, tree).hits)
    for wheel in wheels:
        hits.extend(leak.scan_archive(rules, wheel, path=wheel.name).hits)
    return tuple(hits)


def execute(
    command: Sequence[str], cwd: Path, env: dict[str, str], timeout: float
) -> bytes:
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=timeout)
            if process.returncode:
                raise HarnessError("release_process_failed")
            return stdout
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                if process.poll() is None:
                    process.kill()
            process.wait()


def build(tree: Path, work: Path) -> tuple[tuple[Path, ...], Path]:
    """Build from the export and install alongside it, outside all source paths."""
    wheel_dir, lib = work / "wheels", work / "lib"
    env = {
        k: os.environ[k]
        for k in (
            "PATH",
            "HOME",
            "UV_CACHE_DIR",
            "XDG_CACHE_HOME",
            "UV_PYTHON_INSTALL_DIR",
            "TMPDIR",
        )
        if k in os.environ
    }
    env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_NO_PROGRESS="1")
    uv = ["uv", "--offline", "--no-config"]
    python = ["--python", sys.executable]
    execute(
        [
            *uv,
            "build",
            "--all-packages",
            "--wheel",
            "--out-dir",
            str(wheel_dir),
            *python,
        ],
        tree,
        env,
        60,
    )
    wheels = tuple(sorted(wheel_dir.glob("*.whl")))
    members = list((tree / "packages").glob("*/pyproject.toml"))
    if not wheels or len(wheels) != len(members):
        raise HarnessError("release_wheels_missing")
    config = tomllib.loads((tree / "pyproject.toml").read_text())
    pytest = next(
        x for x in config["dependency-groups"]["dev"] if x.startswith("pytest==")
    )
    execute(
        [
            *uv,
            "pip",
            "install",
            "--target",
            str(lib),
            "--link-mode",
            "copy",
            *python,
            *map(str, wheels),
            pytest,
        ],
        tree,
        env,
        60,
    )
    return wheels, lib


def observe(tree: Path, lib: Path, work: Path) -> dict[str, Any]:
    home = work / "home"
    home.mkdir()
    with TemporaryDirectory(
        dir="/dev/shm" if os.access("/dev/shm", os.W_OK | os.X_OK) else None
    ) as temp:
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "TMPDIR": temp,
            "PYTHONNOUSERSITE": "1",
        }
        # -I -S keeps user packages, editable installs and .pth files out.
        boot = "import runpy,sys;sys.path[:0]=[sys.argv[3],sys.argv[2]];runpy.run_path(sys.argv.pop(1),run_name='__main__')"
        raw = execute(
            [
                sys.executable,
                "-ISB",
                "-c",
                boot,
                str(tree / DRIVER),
                str(tree),
                str(lib),
            ],
            home,
            env,
            170,
        )
        return json.loads(raw)
