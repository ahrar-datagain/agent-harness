"""No run of these tests begins with the real folders of the person who runs it, however it is started.

On 12/23/2026 tests ran in a copy of the project that had no root conftest.py, which is what gives a run a
home of its own. They replaced the machine's list of private names and a key in its vault by invented ones.
"""

import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REAL = pwd.getpwuid(os.geteuid()).pw_dir
FOLDERS = sorted(
    str(folder.relative_to(ROOT))
    for folder in (ROOT / "tests", *ROOT.glob("packages/*/tests"))
)
# It writes beside itself and nowhere else, so nothing happens to the machine while this fails.
PROBE = """from pathlib import Path

Path(__file__).with_name("imported").touch()


def test_one() -> None:
    Path(__file__).with_name("ran").touch()
"""


def _run(copy: Path, *more: str, **env: str) -> tuple[int, str]:
    # `env` sets the real home only after the guard of this run has looked. No other test may do that.
    given = ["env", *(f"{name}={value}" for name, value in env.items())]
    done = subprocess.run(
        [*given, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *more],
        cwd=copy,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.returncode, done.stdout + done.stderr


def _probe(copy: Path, folder: str = "tests") -> Path:
    at = copy / folder
    at.mkdir(parents=True, exist_ok=True)
    (at / "test_probe.py").write_text(PROBE)
    return at


def _untouched(at: Path) -> bool:
    return not (at / "imported").exists() and not (at / "ran").exists()


@pytest.mark.parametrize("folder", FOLDERS)
def test_a_copy_without_the_root_conftest_does_not_start(
    tmp_path: Path, folder: str
) -> None:
    at = _probe(tmp_path, folder)
    if (ROOT / folder / "conftest.py").is_file():
        shutil.copy(ROOT / folder / "conftest.py", at)
    code, said = _run(tmp_path, folder, HOME=REAL)
    assert _untouched(at) and code == pytest.ExitCode.USAGE_ERROR, said
    assert f"would use {REAL}" in said and "conftest.py" in said


def test_leaving_the_conftest_out_does_not_start_either(tmp_path: Path) -> None:
    at = _probe(tmp_path)
    for name in ("pyproject.toml", "conftest.py"):
        shutil.copy(ROOT / name, tmp_path)
    code, said = _run(tmp_path, "--noconftest", HOME=REAL)
    assert _untouched(at) and code == pytest.ExitCode.USAGE_ERROR, said
    # With it, the same run has a home of its own, and so it may start with the real one.
    code, said = _run(tmp_path, "tests", HOME=REAL)
    assert code == 0 and (at / "ran").exists(), said


@pytest.mark.parametrize(
    ("name", "folder"),
    [
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_STATE_HOME", ".local/state"),
        ("XDG_DATA_HOME", ".local/share"),
        ("T3CODE_HOME", ".t3"),
    ],
)
def test_another_home_does_not_hide_a_real_folder_that_the_shell_names(
    tmp_path: Path, name: str, folder: str
) -> None:
    at = _probe(tmp_path)
    real = f"{REAL}/{folder}"
    code, said = _run(tmp_path, HOME=str(tmp_path), **{name: real})
    assert _untouched(at) and code == pytest.ExitCode.USAGE_ERROR, said
    assert f"would use {real}" in said
    code, said = _run(tmp_path, HOME=str(tmp_path), **{name: str(tmp_path / "x")})
    assert code == 0 and (at / "ran").exists(), said


def test_an_environment_without_the_guard_does_not_start(tmp_path: Path) -> None:
    at = _probe(tmp_path)
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    code, said = _run(tmp_path, HOME=str(tmp_path), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    assert _untouched(at) and code == pytest.ExitCode.USAGE_ERROR, said
    assert "Missing required plugins: harness-tests-home" in said


def _guarded(copy: Path, body: str, *more: str, **env: str) -> tuple[int, str, Path]:
    """One test in a copy with the root conftest.py, on a machine whose home is `copy / "machine"`."""
    listed = copy / "machine/.config/agent-harness/names.txt"
    listed.parent.mkdir(parents=True)
    listed.write_text("InventedClient\n")
    shutil.copy(ROOT / "conftest.py", copy)
    (copy / "test_it.py").write_text(
        "import os, subprocess, sys\nfrom pathlib import Path\n\n"
        "machine = Path(__file__).with_name('machine')\n"
        "ran = str(Path(__file__).with_name('ran'))\n"
        "touch = [sys.executable, '-c', f'open({ran!r}, \"w\")']\n"
        f"\n\ndef test_one(monkeypatch, tmp_path):\n    {body}\n"
    )
    env = {"HOME": str(copy / "machine")} | env
    code, said = _run(copy, *more, "test_it.py", **env)
    return code, said, listed


@pytest.mark.parametrize(
    "body",
    [
        "subprocess.run(touch, env={})",
        "subprocess.run(touch, env={'PATH': os.environ['PATH']})",
        "monkeypatch.delenv('HOME'); subprocess.run(touch)",
        "subprocess.run(touch, env=os.environ | {'HOME': str(machine)})",
        "subprocess.run(touch, env={b'HOME': bytes(machine)})",
        "subprocess.run(touch, env=os.environ | {'XDG_CONFIG_HOME': f'{machine}/.config'})",
        "subprocess.run(touch, env=os.environ | {'T3CODE_HOME': f'{machine}/.t3'})",
        "(tmp_path / 'x').symlink_to(machine); subprocess.run(touch, env={'HOME': str(tmp_path / 'x')})",
        "os.waitpid(os.posix_spawn(touch[0], touch, {}), 0)",
        "subprocess.run(' '.join(map(repr, touch)), shell=True, env={})",
        "subprocess.run(['git', '--version'], env=os.environ | {'HOME': str(machine)})",
    ],
)
def test_no_test_starts_a_program_with_the_real_folders(
    tmp_path: Path, body: str
) -> None:
    code, said, _ = _guarded(tmp_path, body)
    assert code == 1 and "started without folders of its own" in said, said
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize(
    "body",
    [
        "subprocess.run(touch, check=True)",
        "subprocess.run(touch, env={'HOME': str(tmp_path)}, check=True)",
        "subprocess.run(touch, env={'HOME': str(tmp_path), 'XDG_STATE_HOME': ''}, check=True)",
        "subprocess.run(['git', '--version'], env={}, check=True); open(ran, 'w')",
        "subprocess.run(['systemctl', '--version'], env={}, check=True); open(ran, 'w')",
    ],
)
def test_a_program_with_a_home_of_the_test_starts(tmp_path: Path, body: str) -> None:
    code, said, _ = _guarded(tmp_path, body)
    assert code == 0 and (tmp_path / "ran").exists(), said


def test_two_threads_may_meet_a_folder_that_was_made_anew(tmp_path: Path) -> None:
    body = """import conftest
    at, real = tmp_path / "at", conftest.stat
    at.mkdir()
    (at / "one").touch()
    at.rename(tmp_path / "old")

    def stat(path):
        conftest._folders_seen.pop(path, None)  # the other thread was faster
        return real(path)

    monkeypatch.setattr(conftest, "stat", stat)
    at.mkdir()
    (at / "two").touch()"""
    code, said, _ = _guarded(tmp_path, body)
    assert code == 0, said


def test_folders_may_stand_in_each_other_by_the_thousand(tmp_path: Path) -> None:
    """Some tests make such folders. If one is left over, the next run meets it when it clears up."""
    body = """import conftest, shutil
    monkeypatch.chdir(tmp_path)
    for _ in range(1200):
        os.mkdir("d")
        os.chdir("d")
    conftest._folders_seen.clear()
    Path("file").touch()
    os.chdir(tmp_path)
    shutil.rmtree("d")"""
    code, said, _ = _guarded(tmp_path, body)
    assert code == 0, said


@pytest.mark.parametrize("known_by", ["HOME", "XDG_CONFIG_HOME", "a relative one", "the password database"])  # fmt: skip
def test_a_run_during_which_the_settings_here_change_is_red(
    tmp_path: Path, known_by: str
) -> None:
    # Nobody sees what a program does later. A service of the user has the real home in any case.
    change = f"echo x >> {tmp_path}/machine/.config/agent-harness/names.txt"
    more, env = list[str](), dict[str, str]()
    if known_by != "HOME":
        # As a part of `harness run` has it: a home of its own, that is empty.
        env = {"HOME": str(tmp_path / "own")}
    if known_by == "XDG_CONFIG_HOME":
        env[known_by] = str(tmp_path / "machine/.config")
    if known_by == "the password database":
        (tmp_path / "invented.py").write_text(
            # A whole entry: without `USER` pytest asks it for the name too.
            "import pwd\n"
            f"one = pwd.struct_passwd(('x', 'x', 1, 1, '', {str(tmp_path / 'machine')!r}, ''))\n"
            "pwd.getpwuid = lambda _: one\n"
        )
        more, env = ["-p", "invented"], env | {"PYTHONPATH": str(tmp_path)}
    if known_by == "a relative one":
        env["XDG_CONFIG_HOME"] = "machine/.config"
    # The test may stand somewhere else at its end.
    body = f"os.chdir(tmp_path); subprocess.run(['sh', '-c', {change!r}])"
    code, said, listed = _guarded(tmp_path, body, *more, **env)
    assert code == 1 and "1 passed" in said, said
    assert f"Changed while these tests ran: {listed}." in said
