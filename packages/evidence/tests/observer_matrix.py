"""Offline observer check. Run from an export with the harness's locked interpreter."""

import argparse
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from harness_cli import main
from harness_core import terminal
from harness_core.leak.repository import git
from harness_evidence.pytest_events import TESTED_PYTEST

ROOT = Path(__file__).resolve().parents[3]


def child(cwd: Path, *args: str) -> str:
    proc = subprocess.Popen(
        args,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=180)
        if proc.returncode:
            raise RuntimeError("offline observer probe failed")
        return out.decode()
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def command(*args: str) -> str:
    with (
        contextlib.redirect_stdout(io.StringIO()) as out,
        contextlib.redirect_stderr(io.StringIO()),
    ):
        if main(args) != 0:
            raise RuntimeError("fixture command failed")
        return out.getvalue()


def exercise(base: Path, version: str) -> None:
    project = base / "project"
    project.mkdir()
    home = base / "home"
    home.mkdir(mode=0o700)
    env = base / "env"
    program = env / "bin" / "python"
    child(base, "uv", "--no-config", "--offline", "venv", "--python", version, str(env))
    fixture = dict(
        HOME=str(home),
        TMPDIR=str(base),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        PATH=str(program.parent) + os.pathsep + os.environ["PATH"],
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        HARNESS_TEST_INTERPRETER=str(program),
    )
    with (
        contextlib.chdir(project),
        patch.dict(os.environ, fixture),
        patch.object(terminal, "refusal", return_value=None),
        patch("builtins.input", return_value="y"),
    ):
        for name in tuple(os.environ):
            if name.startswith(
                ("XDG_", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
            ) or name in ("PYTEST_ADDOPTS", "VIRTUAL_ENV"):
                del os.environ[name]
        git(project, "init", "-q", "--template=")
        (project / "tests").mkdir()
        (project / "tests" / "test_example.py").write_text(
            "def test_one(): pass\ndef test_two(): pass\n"
        )
        (project / "pytest.ini").write_text("[pytest]\ntestpaths = tests\nreruns = 2\n")

        def commit(*names: str) -> None:
            git(project, "add", "--", *names)
            git(
                project,
                "-c",
                "user.name=Example",
                "-c",
                "user.email=example@example.com",
                "commit",
                "-qm",
                "fixture",
            )

        commit("tests", "pytest.ini")
        command("project", "propose", "--suite", "pytest")
        commit(".agent-harness/project.toml")
        approvals = 0
        for n, target in enumerate(TESTED_PYTEST):
            print("checking Python", version, "pytest", target, flush=True)
            child(
                base,
                "uv",
                "--no-config",
                "--offline",
                "pip",
                "install",
                "--python",
                str(program),
                "pytest==" + target,
            )
            actual = child(
                base,
                str(program),
                "-I",
                "-c",
                "import sys,pytest;print(sys.version.split()[0],pytest.__version__)",
            ).strip()
            if not (actual.startswith(version + ".") and actual.endswith(" " + target)):
                raise RuntimeError("wrong project runtime")
            if n == 0:
                choices = command("check", "approve")
                if (
                    "testpaths=" not in choices
                    or "norecursedirs=" in choices
                    or "reruns (declared but not in effect)" not in choices
                ):
                    raise RuntimeError("unexpected settings")
                approvals += 1
            sentence = (
                "2 of 2 reported passed without observation."
                if version == "3.11"
                else "2 of 2 passed."
            )
            if sentence not in command("check") or sentence not in command("status"):
                raise RuntimeError("an upgrade changed an unchanged suite")
            # The harness stays on its own Python. The real observer hooks are
            # loaded by the current project interpreter via run_suite.
            output = child(
                ROOT,
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=no",
                "-rN",
                "-p",
                "no:cacheprovider",
                "--basetemp=" + str(base / "scratch"),
                "packages/evidence/tests/test_pytest_events.py",
            )
            if (
                " passed" not in output
                or " skipped" in output
                or " deselected" in output
            ):
                raise RuntimeError("incomplete test selection")
            print(
                "verified",
                actual,
                "approval count",
                approvals,
                output.splitlines()[-1],
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", choices=("3.11", "3.12", "3.13"), required=True)
    chosen = parser.parse_args().python
    with tempfile.TemporaryDirectory() as work:
        try:
            exercise(Path(work).resolve(), chosen)
        except Exception as exc:
            print("Observer check failed.", type(exc).__name__, file=sys.stderr)
            raise SystemExit(1) from None
