"""A test never reaches the state of the machine it runs on."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core import paths

ROOT = Path(__file__).resolve().parents[1]


def _run(folder: Path, body: str) -> str:
    """One test in a run of its own, on a machine whose home is `folder / "machine"`."""
    home = folder / "machine"
    for name in (".local/state/agent-harness", ".t3/userdata", ".t3/caches"):
        (home / name).mkdir(parents=True)
    (home / ".local/state/agent-harness/selection.sqlite3").write_bytes(b"")
    (home / ".t3/userdata/settings.json").write_text("{}")
    file = folder / "test_it.py"
    file.write_text(body)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "T3CODE_"))}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "conftest",
            "-p",
            "no:cacheprovider",
        ]
        + ["--import-mode=importlib", f"--basetemp={folder / 'run'}", str(file)],
        cwd=folder,
        # The shell that starts a run may name the folders itself.
        env=env
        | {"HOME": str(home), "PYTHONPATH": str(ROOT)}
        | {"XDG_STATE_HOME": str(home / ".local/state")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    left = sorted(p.name for p in home.rglob("*") if p.is_file())
    assert left == ["selection.sqlite3", "settings.json"], "something was written"
    return done.stdout + done.stderr


@pytest.mark.parametrize(
    "call",
    [
        "sqlite3.connect(real / '.local/state/agent-harness/selection.sqlite3')",
        "sqlite3.connect((real / '.local/state/agent-harness/new.sqlite3').as_uri(), uri=True)",
        "open(real / '.t3/userdata/settings.json')",
        "os.open(str(real / '.local/state/agent-harness/x'), os.O_CREAT | os.O_WRONLY)",
        "(real / '.local/state/agent-harness/folder').mkdir()",
        "os.replace(__file__, real / '.local/state/agent-harness/moved')",
        "(real / '.t3/userdata/settings.json').unlink()",
    ],
)
def test_the_real_state_is_refused_even_if_the_code_hides_it(
    tmp_path: Path, call: str
) -> None:
    out = _run(
        tmp_path,
        f"""
import os, pwd, sqlite3
from pathlib import Path

def test_one():
    real = Path({str(tmp_path / "machine")!r})
    try:
        {call}
    except Exception:
        return
    raise AssertionError("the call went through")
""",
    )
    assert "1 error" in out and "belongs to the machine it runs on" in out, out
    assert "the call went through" not in out


def test_a_test_starts_with_a_home_of_its_own(tmp_path: Path) -> None:
    out = _run(
        tmp_path,
        """
import os, subprocess, sys
from pathlib import Path
from harness_core import paths, selection
from harness_core.errors import HarnessError

def test_one(monkeypatch, tmp_path):
    machine = Path(__file__).with_name("machine")
    assert not paths.resolve().state.is_relative_to(machine)
    assert not any(k in os.environ for k in ("XDG_STATE_HOME", "T3CODE_HOME"))
    child = "import pathlib; print(pathlib.Path.home())"
    told = subprocess.check_output([sys.executable, "-c", child], text=True).strip()
    assert told == str(Path.home()) and not Path(told).is_relative_to(machine)
    with selection._store(write=True, create=True):
        pass
    # Either variable alone is enough, whatever the shell had set.
    monkeypatch.setenv("HOME", str(tmp_path / "a"))
    assert paths.resolve().state.is_relative_to(tmp_path / "a")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "b"))
    assert paths.resolve().state.is_relative_to(tmp_path / "b")

def test_two():
    assert not paths.resolve().state.exists()
""",
    )
    assert "2 passed" in out, out


def test_this_run_is_kept_out_too() -> None:
    assert paths.resolve().state.is_relative_to(Path.home())
    assert Path.home().parent.name == "homes"
