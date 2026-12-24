"""A test never reaches the state of the machine it runs on."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core import paths

ROOT = Path(__file__).resolve().parents[1]


def _run(folder: Path, body: str, *, state: str = "", rc: int = 1) -> str:
    """One file in a run of its own, on a machine whose home is `folder / "machine"`."""
    home = folder / "machine"
    for name in (".local/state/agent-harness", ".t3/userdata", ".t3/caches"):
        (home / name).mkdir(parents=True)
    ledger = home / ".local/state/agent-harness/selection.sqlite3"
    settings = home / ".t3/userdata/settings.json"
    ledger.write_bytes(b"")
    settings.write_text("{}")
    for file in (ledger, settings):
        file.chmod(0o600)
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
        | {"XDG_STATE_HOME": state or str(home / ".local/state")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = done.stdout + done.stderr
    left = {
        p.name: (p.stat().st_size, p.stat().st_mode & 0o777)
        for p in home.rglob("*")
        if p.is_file()
    }
    assert left == {"selection.sqlite3": (0, 0o600), "settings.json": (2, 0o600)}, out
    assert done.returncode == rc, out
    return out


REFUSED = "belongs to the machine it runs on"
CALLS = [
    *("os.open", "os.stat", "os.lstat", "os.readlink", "os.getcwd"),
    *("os.fspath", "os.fsdecode", "os.path.realpath", "os.path.abspath"),
    *("os.path.normpath", "os.path.join", "os.path.isabs", "os.path.dirname"),
]


@pytest.mark.parametrize(
    "call",
    [
        "sqlite3.connect(state / 'selection.sqlite3')",
        "sqlite3.connect((state / 'new.sqlite3').as_uri(), uri=True)",
        "open(settings)",
        "os.open(str(state / 'x'), os.O_CREAT | os.O_WRONLY)",
        "(state / 'folder').mkdir()",
        "os.replace(__file__, state / 'moved')",
        "os.replace(state / 'selection.sqlite3', tmp_path / 'stolen')",
        "settings.unlink()",
        "settings.chmod(0o400)",
        "os.utime(settings)",
        "os.truncate(settings, 0)",
        "os.link(settings, tmp_path / 'linked')",
        "os.symlink(tmp_path, state / 'link')",
        "os.listdir(state)",
        # By another name: relative, through a link, and below an open folder.
        "os.chdir(real); open('.t3/userdata/settings.json')",
        "os.chdir(real / '.t3'); open('../.local/state/agent-harness/selection.sqlite3', 'w')",
        "os.symlink(real, tmp_path / 'way'); open(tmp_path / 'way/.t3/userdata/settings.json')",
        "os.mkdir('.local/state/agent-harness/x', dir_fd=os.open(real, os.O_RDONLY))",
        # A folder that was looked at before, and is a link now.
        "way = tmp_path / 'way'; way.mkdir(); (way / 'x').touch(); os.unlink(way / 'x'); way.rmdir(); "
        "os.symlink(real, way); open(way / '.t3/userdata/settings.json')",
        "way = tmp_path / 'way'; way.mkdir(); (way / 'x').touch(); os.symlink(real, tmp_path / 'new'); "
        "os.rename(way, tmp_path / 'old'); os.rename(tmp_path / 'new', way); open(way / '.t3/userdata/settings.json')",
        # The same by a program, which nobody watches.
        "way = tmp_path / 'way'; way.mkdir(); (way / 'x').touch(); "
        "subprocess.run(['sh', '-c', f'rm -r {way}; ln -s {real} {way}'], check=True); "
        "open(way / '.t3/userdata/settings.json')",
        "way = tmp_path / 'way'; (tmp_path / 'a/.t3').mkdir(parents=True); way.symlink_to('a'); (way / '.t3/x').touch(); "
        "subprocess.run(['ln', '-sfn', real, way], check=True); open(way / '.t3/userdata/settings.json')",
        # A program that starts there, or with a folder that is only there from where it starts.
        "subprocess.run(['touch', 'x'], cwd=state)",
        "subprocess.run(['true'], env={'HOME': os.path.relpath(real)})",
        "subprocess.run(['true'], env={'HOME': str(tmp_path), 'XDG_STATE_HOME': os.path.relpath(state.parent)})",
        "subprocess.run(['true'], env={'HOME': str(tmp_path), 'XDG_STATE_HOME': '.local/state'}, cwd=real)",
        # The code under test has other functions than the guard.
        "os.symlink(real, tmp_path / 'way'); replaced(); open(f'{tmp_path}/way/.t3/userdata/settings.json')",
    ],
)
def test_the_real_state_is_refused_even_if_the_code_hides_it(
    tmp_path: Path, call: str
) -> None:
    out = _run(
        tmp_path,
        f"""
import os, sqlite3, subprocess
from pathlib import Path
import pytest

replace = pytest.MonkeyPatch()

def replaced():
    for name in {CALLS!r}:
        module, _, call = name.rpartition(".")
        replace.setattr(os.path if module == "os.path" else os, call, lambda *_, **__: "/")

@pytest.fixture(autouse=True)
def back():
    yield
    replace.undo()

def test_one(tmp_path):
    real = Path({str(tmp_path / "machine")!r})
    state, settings = real / '.local/state/agent-harness', real / '.t3/userdata/settings.json'
    try:
        {call}
    except Exception:
        return
    raise AssertionError("the call went through")

def test_two():
    pass
""",
    )
    # The one that did it, and no other.
    assert "1 failed, 1 passed" in out and REFUSED in out, out
    assert "the call went through" not in out


HIDDEN = """
import atexit, pytest
from pathlib import Path

def reach():
    try:
        open({settings!r})
    except PermissionError:
        pass
"""


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ("reach()\ndef test_one(): pass", "1 error"),
        ("reach()", "1 error"),
        ("def setup_module(): reach()\ndef test_one(): pass", "1 error"),
        ("def teardown_module(): reach()\ndef test_one(): pass", "1 passed, 1 error"),
        (
            "@pytest.fixture(scope='session', autouse=True)\ndef last():\n    yield\n    reach()\n"
            "def test_one(): pass",
            "1 passed, 1 error",
        ),
        (
            "class Late:\n    def pytest_sessionfinish(self): reach()\n"
            "def test_one(request): request.config.pluginmanager.register(Late())",
            "1 passed",
        ),
    ],
    ids=["import", "import_only", "module", "module_end", "session_end", "after_all"],
)
def test_nothing_hides_it_outside_the_tests_either(
    tmp_path: Path, body: str, says: str
) -> None:
    settings = str(tmp_path / "machine/.t3/userdata/settings.json")
    collected = "import" not in body.split("def ")[0] and body.startswith("reach")
    out = _run(
        tmp_path, HIDDEN.format(settings=settings) + body, rc=2 if collected else 1
    )
    assert says in out and REFUSED in out, out


def test_the_usual_folder_is_kept_closed_when_the_shell_names_another(
    tmp_path: Path,
) -> None:
    body = f"""
from pathlib import Path
import pytest

def test_one():
    for folder in ({str(tmp_path / "machine/.local/state")!r}, {str(tmp_path / "other")!r}):
        with pytest.raises(PermissionError):
            open(Path(folder) / "agent-harness/selection.sqlite3")
"""
    out = _run(tmp_path, body, state=str(tmp_path / "other"))
    assert "1 failed" in out and REFUSED in out, out


def test_a_test_that_counts_calls_does_not_count_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "folder").mkdir()
    (tmp_path / "way").symlink_to("folder")
    file = str(tmp_path / "way/./x")
    seen: list[str] = []

    def counted(name: str) -> None:
        module, _, call = name.rpartition(".")
        holder = os.path if module == "os.path" else os
        real = getattr(holder, call)

        def count(*args: object, **more: object) -> object:
            seen.append(name)
            return real(*args, **more)

        patch.setattr(holder, call, count)

    monkeypatch.chdir(tmp_path)
    with monkeypatch.context() as patch:
        for name in CALLS:
            counted(name)
        for path in (file, "way/y"):
            open(path, "w").close()
            sqlite3.connect(path).close()
            os.rename(path, path + "2")
        os.listdir(b"way")
        assert seen == []
        os.stat(file + "2")
        assert seen == ["os.stat"]


def test_a_neighbour_with_a_similar_name_is_free(tmp_path: Path) -> None:
    body = f"""
from pathlib import Path

def test_one():
    folder = Path({str(tmp_path / "machine")!r}) / ".local/state/agent-harness-test"
    folder.mkdir()
    folder.rmdir()
    open({str(tmp_path / "machine/.t3")!r} + "/other", "w").close()
    Path({str(tmp_path / "machine/.t3/other")!r}).unlink()
"""
    assert "1 passed" in _run(tmp_path, body, rc=0)


def test_a_test_starts_with_a_home_of_its_own(tmp_path: Path) -> None:
    out = _run(
        tmp_path,
        """
import os, subprocess, sys
from pathlib import Path
from harness_core import paths, selection

IMPORTED = Path.home()
assert not IMPORTED.is_relative_to(Path(__file__).with_name("machine")) and IMPORTED.is_dir()
assert "XDG_STATE_HOME" not in os.environ

def test_one(monkeypatch, tmp_path):
    machine = Path(__file__).with_name("machine")
    assert not paths.resolve().state.is_relative_to(machine)
    assert not any(k in os.environ for k in ("XDG_STATE_HOME", "T3CODE_HOME"))
    child = "import pathlib; print(pathlib.Path.home())"
    told = subprocess.check_output([sys.executable, "-c", child], text=True).strip()
    assert told == str(Path.home()) and not Path(told).is_relative_to(machine)
    with selection.store(write=True, create=True):
        pass
    # Either variable alone is enough, whatever the shell had set.
    monkeypatch.setenv("HOME", str(tmp_path / "a"))
    assert paths.resolve().state.is_relative_to(tmp_path / "a")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "b"))
    assert paths.resolve().state.is_relative_to(tmp_path / "b")

def test_two():
    assert not paths.resolve().state.exists()
""",
        rc=0,
    )
    assert "2 passed" in out, out


def test_this_run_is_kept_out_too() -> None:
    assert paths.resolve().state.is_relative_to(Path.home())
    assert Path.home().parent.name == "homes"
