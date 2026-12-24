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
import tempfile
from pathlib import Path

import pytest

from harness_cli import onboarding
from harness_core import colophon_tickets, installation, paths, radar, ui_proof, work
from harness_core.errors import HarnessError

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


def _record_in_state(prefix: Path, state: str) -> None:
    """Leave the release record of an installation in one of the states a real one can be found in."""
    record = prefix / "release.json"
    if state == "missing":
        record.unlink()
    elif state == "a_value_that_is_no_revision":
        record.write_text(json.dumps({"installed_revision": "soon"}), encoding="utf-8")
    elif state == "not_json":
        record.write_text("{ half a record", encoding="utf-8")
    elif state == "closed_to_its_owner":
        record.chmod(0o000)
    else:
        assert state == "a_link"
        elsewhere = prefix.parent.parent.parent / "kept-elsewhere.json"
        record.rename(elsewhere)
        record.symlink_to(elsewhere)


# What `installed` answers for each state of the record, as it did before the launcher's step was given a
# function of its own: the skills inventory reads these, and they have not moved.
RECORD_STATES = {
    "missing": "installed_revision_unavailable",
    "a_value_that_is_no_revision": "installed_revision_unavailable",
    "not_json": "runtime_unreadable",
    "closed_to_its_owner": "runtime_unreadable",
    "a_link": "runtime_unreadable",
}


@pytest.mark.parametrize("state", RECORD_STATES)
def test_the_release_record_is_not_asked_whether_code_is_the_installed_release(
    env: Env, state: str
) -> None:
    _cfg, _ws, _actor, _calls = env
    if state == "closed_to_its_owner" and os.geteuid() == 0:
        pytest.skip("nothing is closed to root")
    cfg, inside = _an_installation()
    prefix = cfg.data / "runtime" / "some-release"
    _record_in_state(prefix, state)
    # The launcher and its prefix say which code is installed. A record nobody can read names no
    # revision, and takes nothing away from the installation being one.
    assert installation.runs_from_installed(cfg, inside) is True
    assert (
        installation.runs_from_installed(cfg, Path(colophon_tickets.__file__)) is False
    )
    found = installation.installed(cfg)
    assert (found.revision, found.reason) == (None, RECORD_STATES[state])
    assert found.prefix == (
        prefix.resolve() if found.reason == "installed_revision_unavailable" else None
    )


def test_a_launcher_that_cannot_be_read_gives_no_answer_and_none_is_kept(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, _calls = env
    if os.geteuid() == 0:
        pytest.skip("nothing is closed to root")
    cfg, inside = _an_installation()
    monkeypatch.setattr(colophon_tickets, "_CODE", inside)
    runtime = cfg.data / "runtime"
    runtime.chmod(0o000)
    try:
        # Not "no": nobody can tell. The program is not looked for, and the question stays open.
        assert installation.runs_from_installed(cfg, inside) is None
        assert colophon_tickets.resolve_binary() is None
    finally:
        runtime.chmod(0o755)
    assert installation.runs_from_installed(cfg, inside) is True
    found = colophon_tickets.resolve_binary()
    assert found is not None and Path(found).name == "colophon"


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
    assert ticket_check.next == colophon_tickets.NAME_THE_PROGRAM
    assert not calls.exists()


# What the shell holds after the printed line has run: its status, the value, and whether it was exported.
AFTERWARDS = (
    '\nstatus=$?\nprintf "%s|%s|" "$status" "$HARNESS_COLOPHON_BIN"\n'
    'env | grep -c "^HARNESS_COLOPHON_BIN=" || true\n'
)


def _typed(shell: str, before: str, path: str) -> tuple[list[str], str]:
    """Run the line the doctor prints in a shell, as a person pastes it. What it left, and what it said."""
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} on this machine")
    ran = subprocess.run(
        [shell, "-c", before + colophon_tickets.NAME_THE_PROGRAM + AFTERWARDS],
        env={"PATH": path, "HOME": os.environ["HOME"]},
        capture_output=True,
        text=True,
        timeout=30,
    )
    return ran.stdout.strip().split("|"), ran.stderr


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_the_line_the_doctor_gives_names_the_program_or_fails_out_loud(
    tmp_path: Path, shell: str
) -> None:
    folder = tmp_path / "on-the-path"
    folder.mkdir()
    program = folder / "colophon"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    system = "/usr/bin:/bin"

    # The program is on the path: it is named by its path, and exported.
    left, said = _typed(shell, "", f"{folder}:{system}")
    assert left == ["0", str(program), "1"] and said == ""

    # It is not: the line says so, fails, and exports nothing. Running it again changes nothing.
    left, said = _typed(shell, "", system)
    assert left == ["1", "", "0"]
    assert "colophon is not on the path" in said


def test_the_line_the_doctor_gives_never_exports_an_alias(tmp_path: Path) -> None:
    folder = tmp_path / "on-the-path"
    folder.mkdir()
    program = folder / "colophon"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    system = "/usr/bin:/bin"
    alias = "shopt -s expand_aliases\nalias colophon='echo not-a-program'\n"

    # An alias is the person's shorthand, not a program the harness can run. With the program on the
    # path as well, the program is named; with the alias alone, nothing is.
    left, said = _typed("bash", alias, f"{folder}:{system}")
    assert left == ["0", str(program), "1"] and said == ""
    left, said = _typed("bash", alias, system)
    assert left == ["1", "", "0"]
    assert "colophon is not on the path" in said


# ---- Every place that finds no program says why


def test_a_ticket_call_with_no_program_says_why(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, calls = env
    not_named = {"reason": "program_not_named", "name_it_with": "HARNESS_COLOPHON_BIN"}
    with pytest.raises(HarnessError) as caught:
        colophon_tickets.list_sites()
    assert (caught.value.code, caught.value.detail) == (
        "colophon_not_installed",
        not_named,
    )
    # The visual proof reads a design spec's address by its name, with a ticket call of its own.
    with pytest.raises(HarnessError) as caught:
        ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            routes_list=["/"],
            base_url="http://127.0.0.1:1",
            spec_slug="some-spec",
        )
    assert (caught.value.code, caught.value.detail) == (
        "colophon_not_installed",
        not_named,
    )
    assert not calls.exists()

    # The installed release looks on the path, so there the reason is that nothing is on it.
    _installed_cfg, inside = _an_installation()
    monkeypatch.setattr(colophon_tickets, "_CODE", inside)
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(HarnessError) as caught:
        colophon_tickets.list_sites()
    assert caught.value.detail == {"reason": "not_on_path"}


# ---- What it costs


def test_the_answer_is_worked_out_once_for_a_process_and_never_when_a_program_is_named(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, _ws, _actor, _calls = env
    looked: list[Path] = []
    real = installation.launcher_prefix

    def counted(
        config: paths.HarnessPaths,
    ) -> tuple[Path | None, Path | None, str | None]:
        looked.append(config.home)
        return real(config)

    monkeypatch.setattr(installation, "launcher_prefix", counted)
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


UNRELATED_FOLDERS = (
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)


@pytest.mark.parametrize("unrelated", UNRELATED_FOLDERS)
def test_only_the_home_and_the_data_folder_decide_which_code_is_installed(
    env: Env, monkeypatch: pytest.MonkeyPatch, unrelated: str
) -> None:
    _cfg, _ws, _actor, _calls = env
    _installed_cfg, inside = _an_installation()
    monkeypatch.setattr(colophon_tickets, "_CODE", inside)
    right = os.environ.get(unrelated)
    # The launcher is under the home and the installation under the data folder. A setting for any other
    # folder plays no part, also when it is wrong at the first time of asking.
    monkeypatch.setenv(unrelated, "relative/and-wrong")
    found = colophon_tickets.resolve_binary()
    assert found is not None and Path(found).name == "colophon"
    if right is None:
        monkeypatch.delenv(unrelated)
    else:
        monkeypatch.setenv(unrelated, right)
    assert colophon_tickets.resolve_binary() == found


def test_a_process_keeps_its_answer_until_it_ends(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _ws, _actor, _calls = env
    code = cfg.data / "runtime" / "some-release" / "lib" / "harness_core" / "x.py"
    monkeypatch.setattr(colophon_tickets, "_CODE", code)
    assert colophon_tickets.resolve_binary() is None
    # A limit, stated in the docs: an installation made while a process runs is seen by the next process.
    _an_installation()
    assert colophon_tickets.resolve_binary() is None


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
    # The system's temporary folder is everybody's: only the folder pytest made for this run is its own.
    with tempfile.TemporaryDirectory() as elsewhere:
        program = Path(elsewhere) / "program"
        program.write_text("#!/bin/sh\n", encoding="utf-8")
        program.chmod(0o755)
        with pytest.raises(pytest.fail.Exception):
            colophon_tickets.resolve_binary(str(program))
    # A program that cannot be run at all is nobody's: there is nothing to reach.
    assert colophon_tickets.resolve_binary("/no/such/program") == "/no/such/program"


def test_a_program_named_for_the_whole_shell_is_not_passed_on_to_a_test(
    tmp_path: Path,
) -> None:
    # Seen from inside a second run of this very test, started with a value in its environment: whatever
    # was named outside the run's own folders is gone before the test starts, for it and for whatever
    # it would start. A test never depends on the shell that started the run.
    expected = os.environ.get("GUARD_SECOND_RUN")
    if expected == "gone":
        assert "HARNESS_COLOPHON_BIN" not in os.environ
        assert colophon_tickets.resolve_binary() is None
        return
    if expected is not None:
        assert os.environ.get("HARNESS_COLOPHON_BIN") == expected
        assert colophon_tickets.resolve_binary() == expected
        return
    somebodys = shutil.which("sh")
    assert somebodys is not None
    inherited = {
        "somebodys_program": somebodys,
        "the_same_with_spaces_around_it": f"  {somebodys}  ",
        "a_path_that_does_not_exist": "/nonexistent/named-by-the-caller",
        "nothing_but_spaces": "   ",
        "a_bare_name": "colophon",
    }
    for case, (name, value) in enumerate(inherited.items()):
        _second_run(tmp_path / f"second-{case}", value, "gone", name)
    # What lies under the run's own folder is the run's own, and is passed on as it is.
    own = tmp_path / "second-own"
    _second_run(
        own, str(own / "a-stand-in"), str(own / "a-stand-in"), "under_the_runs_folder"
    )


def _second_run(base: Path, value: str, expected: str, name: str) -> None:
    second = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={base}",
            f"{__file__}::test_a_program_named_for_the_whole_shell_is_not_passed_on_to_a_test",
        ],
        env={
            **os.environ,
            "HARNESS_COLOPHON_BIN": value,
            "GUARD_SECOND_RUN": expected,
        },
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert second.returncode == 0, (name, second.stdout[-600:])
    assert "1 passed" in second.stdout, name
