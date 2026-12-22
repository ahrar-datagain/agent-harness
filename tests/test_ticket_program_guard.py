"""A build that is not the installed release never finds the ticket program by itself.

The ticket program is run only when something names it: the ``binary`` argument or ``HARNESS_COLOPHON_BIN``.
The installed release alone also looks for ``colophon`` on the path. A checkout, an export of a tree and a
wheel in a test or CI environment answer as where the program is not installed, so a test, a probe and CI
behave alike on every machine with nothing to remember.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from harness_cli import onboarding
from harness_core import colophon_tickets, installation, paths, radar, work

Env = tuple[paths.HarnessPaths, Path, radar.Actor, Path]
REVISION = "a" * 40


def _program_on_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ticket program that is signed in, first on the path, and writes down every call it gets."""
    calls = tmp_path / "ticket-calls"
    folder = tmp_path / "on-the-path"
    folder.mkdir()
    program = folder / "colophon"
    program.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1" = whoami ]; then\n'
        '  echo \'{"workspace": {"id": "ws-1"}, "person": {"name": "Somebody"}, "scopes": ["tickets"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'echo "DEMO-1"\n',
        encoding="utf-8",
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    return calls


@pytest.fixture
def env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_agent_environment: None,
) -> Env:
    for name, folder in (
        ("HOME", "home"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        monkeypatch.setenv(name, str(tmp_path / folder))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-guard-1")
    calls = _program_on_the_path(tmp_path, monkeypatch)
    ws = tmp_path / "some_workspace"
    ws.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
    ):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    (ws / "note").write_text("the work\n", encoding="utf-8")
    for args in (("add", "--", "note"), ("commit", "-q", "-m", "the work")):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    return paths.resolve(), ws, radar.current_actor(), calls


def _an_installation() -> tuple[paths.HarnessPaths, Path]:
    """A made-up home with a launcher, the prefix it points to, and a code file inside that prefix.

    The launcher is what `installation.installed` asks for: a regular file of this user's that it can run,
    at ``runtime/<prefix>/bin/harness`` under the data folder, with no link below that folder.
    """
    cfg = paths.resolve()
    prefix = cfg.data / "runtime" / "some-release"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "harness").write_text("#!/bin/sh\n", encoding="utf-8")
    (prefix / "bin" / "harness").chmod(0o755)
    (prefix / "release.json").write_text(
        json.dumps({"installed_revision": REVISION}), encoding="utf-8"
    )
    launcher = cfg.home / ".local" / "bin" / "harness"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(prefix / "bin" / "harness")
    code = prefix / "lib" / "python3" / "site-packages" / "harness_core" / "x.py"
    code.parent.mkdir(parents=True)
    code.write_text("", encoding="utf-8")
    return cfg, code


# ---- Which code is the installed release


def test_code_inside_the_launchers_prefix_is_the_installed_release(env: Env) -> None:
    _cfg, _ws, _actor, _calls = env
    cfg, inside = _an_installation()
    assert installation.installed(cfg).revision == REVISION
    assert installation.runs_from_installed(cfg, inside) is True
    # This test's own code is a checkout: the same launcher, another folder.
    assert (
        installation.runs_from_installed(cfg, Path(colophon_tickets.__file__)) is False
    )


def test_without_a_launcher_no_code_is_the_installed_release(env: Env) -> None:
    cfg, _ws, _actor, _calls = env
    assert installation.installed(cfg).prefix is None
    assert (
        installation.runs_from_installed(cfg, Path(colophon_tickets.__file__)) is False
    )


# ---- What finds the ticket program


def test_a_build_that_is_not_the_installed_release_looks_for_no_program_by_itself(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, calls = env
    assert colophon_tickets.resolve_binary() is None
    status = colophon_tickets.whoami()
    assert (status.available, status.authenticated) == (False, False)
    assert not calls.exists()

    # Named, it is used: by the variable, and by the argument, which wins.
    named = tmp_path / "named-program"
    other = tmp_path / "other-program"
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(named))
    assert colophon_tickets.resolve_binary() == str(named)
    assert colophon_tickets.resolve_binary(str(other)) == str(other)


def test_the_installed_release_looks_on_the_path(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, calls = env
    _installed_cfg, inside = _an_installation()
    monkeypatch.setattr(colophon_tickets, "_CODE", inside)
    found = colophon_tickets.resolve_binary()
    assert found is not None and Path(found).name == "colophon"
    assert colophon_tickets.whoami().authenticated is True
    assert calls.read_text(encoding="utf-8").split() == ["whoami", "--json"]


def test_the_reason_names_the_one_line_and_is_the_same_on_every_machine(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, _calls = env
    with_a_program = colophon_tickets.whoami().reason
    assert "HARNESS_COLOPHON_BIN" in with_a_program
    assert "not the installed release" in with_a_program
    # No program anywhere on the path: the build never looked there, so it says the same.
    monkeypatch.setenv("PATH", "/nonexistent")
    assert colophon_tickets.whoami().reason == with_a_program


def test_the_installed_release_with_no_program_says_what_it_says_today(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, _calls = env
    _installed_cfg, inside = _an_installation()
    monkeypatch.setattr(colophon_tickets, "_CODE", inside)
    monkeypatch.setenv("PATH", "/nonexistent")
    status = colophon_tickets.whoami()
    assert status.available is False
    assert status.reason == "colophon CLI not found on PATH"


# ---- The commands, in a build that is not the installed release


def test_a_start_a_close_and_a_sync_never_run_a_program_nobody_named(env: Env) -> None:
    cfg, ws, actor, calls = env
    # A new item, not asked to be offline: saved and waiting, as where no ticket program is installed.
    started = work.start_work(
        cfg, ws, actor, title="Made in a checkout", project_key="DEMO", now=1000
    )
    assert started["ok"] is True and started["item"]["synced"] is False
    assert "HARNESS_COLOPHON_BIN" in str(started.get("warning"))
    # An item that has a ticket key: its hand-in and its close ask who is signed in, and get the same answer.
    bound = work.start_work(cfg, ws, actor, ticket_key="DEMO-7", now=1100)
    work_id = str(bound["item"]["id"])
    handed = work.submit_work(
        cfg, ws, actor, work_id=work_id, raw_paths=["note"], now=1200
    )
    assert handed["ok"] is True and handed["comment_posted"] is False
    closed = work.done_work(
        cfg,
        ws,
        actor,
        work_id=work_id,
        unverified_close=True,
        unverified_reason="closed for the test",
        release_resources=False,
        now=1300,
    )
    assert closed["ok"] is True
    synced = work.sync_work(cfg, ws, actor, now=1400)
    assert synced["connected"] is False
    assert work.status_work(cfg, ws, actor)["colophon"]["available"] is False
    # The signed-in program on the path was not run once.
    assert not calls.exists()


def test_the_doctor_gives_the_line_that_names_the_program(env: Env) -> None:
    cfg, ws, _actor, calls = env
    (ticket_check,) = [
        check
        for check in onboarding.workspace_checks(ws, cfg)
        if check.code == "workspace.colophon"
    ]
    assert "not the installed release" in ticket_check.message
    assert ticket_check.next == 'export HARNESS_COLOPHON_BIN="$(command -v colophon)"'
    assert not calls.exists()


# ---- What it costs


def test_the_answer_is_worked_out_once_for_a_process_and_never_when_a_program_is_named(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, _calls = env
    looked: list[Path] = []
    real = installation.installed

    def counted(config: paths.HarnessPaths) -> installation.Installation:
        looked.append(config.home)
        return real(config)

    monkeypatch.setattr(installation, "installed", counted)
    # A home no earlier test in this process has asked about.
    for _ in range(10):
        assert colophon_tickets.resolve_binary() is None
    assert len(looked) == 1

    named = str(Path(os.environ["HOME"]).parent / "named-program")
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", named)
    monkeypatch.setenv("HOME", os.environ["HOME"] + "-another")
    for _ in range(10):
        assert colophon_tickets.resolve_binary() == named
    assert len(looked) == 1


# ---- The suite's own guard


def test_a_test_that_reaches_a_program_outside_its_own_folders_fails(
    tmp_path: Path,
) -> None:
    # Every test in this repository runs under the check in the root conftest.py. A program in the test's
    # own folders is a stand-in and passes; any other one is somebody's real program.
    stand_in = tmp_path / "stand-in"
    assert colophon_tickets.resolve_binary(str(stand_in)) == str(stand_in)
    somebodys = shutil.which("sh")
    assert somebodys is not None
    with pytest.raises(pytest.fail.Exception) as caught:
        colophon_tickets.resolve_binary(somebodys)
    assert "outside" in str(caught.value)
    # A program that cannot be run at all is nobody's: there is nothing to reach.
    assert colophon_tickets.resolve_binary("/no/such/program") == "/no/such/program"


def test_a_program_named_for_the_whole_shell_is_not_passed_on_to_a_test(
    tmp_path: Path,
) -> None:
    # Seen from inside a second run of this very test, started with somebody's program named in its
    # environment: the name is gone before the test starts, for it and for whatever it would start.
    if os.environ.get("GUARD_SECOND_RUN") == "1":
        assert "HARNESS_COLOPHON_BIN" not in os.environ
        assert colophon_tickets.resolve_binary() is None
        return
    somebodys = shutil.which("sh")
    assert somebodys is not None
    second = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"{__file__}::test_a_program_named_for_the_whole_shell_is_not_passed_on_to_a_test",
        ],
        env={
            **os.environ,
            "HARNESS_COLOPHON_BIN": somebodys,
            "GUARD_SECOND_RUN": "1",
        },
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert second.returncode == 0, second.stdout[-600:]
    assert "1 passed" in second.stdout
