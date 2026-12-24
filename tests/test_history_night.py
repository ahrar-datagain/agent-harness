"""Whether the text is kept up, the line about it at every session start, and the timer. All words are invented."""

import json
import os
import sqlite3
import stat
import threading
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    files,
    handoff,
    history,
    history_days,
    history_find,
    history_known,
    history_night,
    history_state,
    history_t3,
    paths,
    radar,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes
from harness_core.memory import stores

NIGHT = datetime(2026, 3, 11, 0, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)
_T3 = "orchestration_v2_projection_"


class Desk:
    """One thread in T3, the settings, the text, and made-up programs."""

    def __init__(self, tmp: Path) -> None:
        self.tmp, self.work = tmp, tmp / "garden"
        self.db = tmp / "t3" / "userdata" / "statev2.sqlite"
        self.root = tmp / "state" / "agent-harness" / "history-text"
        self.record = self.root / "state.json"
        self.settings = tmp / "config" / "agent-harness" / "history.toml"
        self.bin = tmp / "bin"

    def program(self, name: str, body: str) -> None:
        self.bin.mkdir(exist_ok=True)
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA synchronous=OFF")
            db.execute(statement, args)
            db.commit()

    def say(self, text: str) -> None:
        self.sql(
            f"INSERT INTO {_T3}messages VALUES(?,'t1','r','assistant',0,?,NULL,?)",
            text,
            "2026-03-10T10:00:00.000Z",
            json.dumps({"text": text}),
        )

    def run(self, now: datetime = NIGHT, **over: Any) -> history.Report:
        homes = Homes(self.tmp / "codex", self.tmp / "claude")
        return history.write(homes, now=now, **over)


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, t3_tables: str) -> Desk:
    for name, folder in (
        ("T3CODE_HOME", "t3"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_DATA_HOME", "data"),
        ("CODEX_HOME", "codex"),
        ("CLAUDE_CONFIG_DIR", "claude"),
    ):
        monkeypatch.setenv(name, str(tmp_path / folder))
    found = Desk(tmp_path)
    found.settings.parent.mkdir(parents=True)
    found.db.parent.mkdir(parents=True)
    (found.work / ".git").mkdir(parents=True)
    found.settings.write_text('time_zone = "UTC"\n')
    stamp = (NIGHT - 24 * HOUR).timestamp()
    os.utime(found.settings, (stamp, stamp))
    quick = partial(files.atomic_write, durable=False)
    for module in (history_days, history_state, history_known):
        monkeypatch.setattr(module, "atomic_write", quick)
    monkeypatch.setenv("PATH", f"{found.bin}:{os.environ['PATH']}")
    with closing(sqlite3.connect(found.db)) as db:
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(t3_tables)
        db.execute(f"INSERT INTO {_T3}threads VALUES('t1','p1','Bed',NULL,NULL,'{{}}')")
        db.commit()
    return found


def _killed(*_: Any, **__: Any) -> Any:
    raise SystemExit


# --- the one answer ------------------------------------------------------------------------------------------------


def test_a_good_night(desk: Desk) -> None:
    desk.say("Water the beans.")
    desk.run()
    found = history_night.health(NIGHT + 5 * HOUR)
    assert found.state == "good" and found.good == NIGHT and not found.bad
    assert history_night.health(NIGHT + 25 * HOUR).state == "good"


def test_a_run_that_never_started(desk: Desk) -> None:
    found = history_night.health(NIGHT)
    assert found.state == "late" and "No run was started yet." in found.what
    desk.run()
    found = history_night.health(NIGHT + 27 * HOUR)
    assert found.state == "late" and found.bad
    assert found.what == "No run was started since 11 Mar 00:30. Is the timer on?"


def test_a_state_that_something_else_changed_is_said_and_never_a_guess(
    desk: Desk, manager: Path
) -> None:
    history_night.apply()
    desk.run()
    whole = json.loads(desk.record.read_text())
    whole["state"]["run"]["good"] = "2026-03-20T00:00:00+00:00"
    desk.record.write_text(json.dumps(whole))
    found = history_night.health(NIGHT + HOUR)
    assert found.state == "failed" and "history_state_damaged" in found.what
    assert "Tell your user" in history_night.line(now=NIGHT + HOUR)


@pytest.mark.parametrize("how", ["lost", "shut", "table"])
def test_what_waiting_does_not_help_is_said_on_the_first_morning(
    desk: Desk, manager: Path, how: str
) -> None:
    history_night.apply()
    desk.run()
    (path,) = (desk.root.parent / "history-secrets").iterdir()
    if how == "lost":
        path.unlink()
    elif how == "shut":
        if os.geteuid() == 0:
            pytest.skip("root may read everything")
        path.chmod(0)
    if how != "table":
        # Before any night has tried.
        found = history_night.health(NIGHT + HOUR)
        assert found.state == "failed" and found.asks
    else:
        desk.sql(f"ALTER TABLE {_T3}threads RENAME COLUMN title TO name")
    with pytest.raises(HarnessError):
        desk.run(NIGHT + 24 * HOUR)
    line = history_night.line(now=NIGHT + 25 * HOUR)
    if path.exists():
        path.chmod(0o600)
    says = {
        "lost": "history_secrets_lost",
        "shut": f"history-secrets/{path.name} cannot",
    }
    assert says.get(how, "t3_run_schema") in line and "Tell your user" in line
    assert history_night.health(NIGHT + 25 * HOUR).state == "failed"


def test_a_record_that_is_no_json(desk: Desk) -> None:
    desk.run()
    desk.record.write_text("{")
    assert history_night.health(NIGHT + HOUR).state == "failed"


def test_a_clock_that_goes_back_hides_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.run()
    for earlier in (timedelta(0), HOUR, 48 * HOUR):
        with monkeypatch.context() as patch:
            patch.setattr(history_t3, "revisions", _killed)
            with pytest.raises(SystemExit):
                desk.run(NIGHT - earlier)
        assert history_night.health(NIGHT + HOUR).state == "died", earlier
        desk.run()
        assert history_night.health(NIGHT + HOUR).state == "good"
    # A run that is dated ahead says nothing about how old the text is.
    desk.run(NIGHT + 120 * HOUR)
    found = history_night.health(NIGHT + 48 * HOUR)
    assert found.state == "late" and "still to come" in found.what and found.asks


def test_a_run_that_died(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.run()
    with monkeypatch.context() as patch:
        # A kill leaves no time to write anything down.
        patch.setattr(history_t3, "revisions", _killed)
        with pytest.raises(SystemExit):
            desk.run(NIGHT + 24 * HOUR)
    found = history_night.health(NIGHT + 25 * HOUR)
    assert found.state == "died"
    assert found.what == "The run of 12 Mar 00:30 never finished."


def test_a_run_at_work_is_no_failure(desk: Desk) -> None:
    desk.run()
    seen: list[str] = []

    def look() -> bool:
        seen.append(history_night.health(NIGHT + 40 * HOUR).state)
        said = history_find.status()["health"]
        assert said == "A run is writing the text since 12 Mar 16:30."
        return False

    desk.say("Water the beans.")
    desk.run(NIGHT + 40 * HOUR, stop=look)
    assert set(seen) == {"running"}


@pytest.mark.parametrize("break_it", ["table", "settings"])
def test_a_run_that_stopped_with_a_reason(desk: Desk, break_it: str) -> None:
    desk.run()
    if break_it == "table":
        desk.sql(f"ALTER TABLE {_T3}threads RENAME COLUMN title TO name")
    else:
        desk.settings.write_text("time_zone = 5\n")
    with pytest.raises(HarnessError):
        desk.run(NIGHT + 24 * HOUR)
    found = history_night.health(NIGHT + 25 * HOUR)
    code = "t3_run_schema" if break_it == "table" else "history_config_invalid"
    assert found.state == "failed" and code in found.what
    # The next good run makes it good again.
    if break_it == "table":
        desk.sql(f"ALTER TABLE {_T3}threads RENAME COLUMN name TO title")
        desk.run(NIGHT + 26 * HOUR)
        assert history_night.health(NIGHT + 27 * HOUR).state == "good"


def test_a_busy_source_is_no_failure_until_it_is_late(
    desk: Desk, manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_night.apply()
    desk.run()

    def busy(*_: object, **__: object) -> None:
        raise HarnessError("history_source_busy")

    with monkeypatch.context() as patch:
        patch.setattr(history_t3, "revisions", busy)
        for n in range(4):
            with pytest.raises(HarnessError):
                desk.run(NIGHT + (24 + n / 3) * HOUR)
            assert "busy" not in history_night.line(now=NIGHT + (24.1 + n / 3) * HOUR)
    assert (
        "No run went well since 11 Mar 00:30. T3 was busy at every try, last 12 Mar 01:30."
        in history_night.line(now=NIGHT + 27 * HOUR)
    )


def test_a_stopped_run_is_shown_and_is_no_failure_until_it_is_late(desk: Desk) -> None:
    desk.run()
    desk.say("Water the beans.")
    assert desk.run(NIGHT + 5 * HOUR, stop=lambda: True).stopped
    found = history_night.health(NIGHT + 6 * HOUR)
    assert found.state == "stopped" and not found.bad and found.good == NIGHT
    assert found.what == "The run of 11 Mar 05:30 was stopped. The next one goes on."
    found = history_night.health(NIGHT + 30 * HOUR)
    assert found.state == "late" and "The last one was stopped." in found.what


# --- a reader without the right to write ----------------------------------------------------------------------------


@contextmanager
def _read_only(folder: Path) -> Generator[None]:
    """What a session finds whose sandbox may read the state and write nothing."""
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    before = {p: stat.S_IMODE(p.stat().st_mode) for p in (folder, *folder.rglob("*"))}
    for path in before:
        path.chmod(0o500 if path.is_dir() else 0o400)
    try:
        yield
    finally:
        for path, mode in before.items():
            path.chmod(mode)


@pytest.mark.parametrize("hours", [1, 27, 60])
def test_a_session_that_can_only_read_says_the_same(
    desk: Desk, manager: Path, hours: int
) -> None:
    history_night.apply()
    desk.say("Water the beans.")
    desk.run()
    now = NIGHT + hours * HOUR
    full = history_night.health(now), history_night.line(now=now), history_find.status()
    state = desk.root.parent
    there = {p for p in state.rglob("*")}
    with _read_only(state):
        seen = (
            history_night.health(now),
            history_night.line(now=now),
            history_find.status(),
        )
        assert seen == full and len(history_find.find(["beans"]).hits) == 1
        assert {p for p in state.rglob("*")} == there
    assert full[0].state == ("good" if hours == 1 else "late")


def test_a_run_at_work_is_seen_with_the_right_to_read_alone(desk: Desk) -> None:
    desk.run()
    lock = desk.root / ".lock"
    with files.exclusive_lock(lock), _read_only(desk.root):
        assert files.lock_is_held(lock)
        assert history_night.health(NIGHT + 40 * HOUR).state == "running"
    assert not files.lock_is_held(lock)
    assert not files.lock_is_held(desk.root / "no such file")


def test_a_reader_that_fails_never_speaks_of_the_night(
    desk: Desk, manager: Path
) -> None:
    history_night.apply()
    desk.run()
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    now = NIGHT + 27 * HOUR
    for path in (desk.record, desk.root / ".lock", desk.settings):
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        found, line = history_night.health(now), history_night.line(now=now)
        path.chmod(mode)
        assert found.state == "unknown" and not found.bad, path
        assert "says nothing about the night" in found.what
        assert "If other sessions say so too, tell your user" in line


# --- the line at session start -------------------------------------------------------------------------------------


def test_where_it_is_not_set_up_nothing_is_read_or_said(
    desk: Desk, manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_night.apply()
    desk.run()
    desk.settings.unlink()
    # Whatever an earlier set-up left there.
    desk.record.write_text("{")

    def reads(*_: Any) -> Any:
        raise AssertionError("it was read")

    monkeypatch.setattr(history_state, "read_state", reads)
    assert history_night.health(NIGHT).state == "off"
    assert history_night.line(now=NIGHT + 60 * HOUR) == ""


_LOOK = (
    'Look there before you ask your user again: `harness history find "a phrase" word`.'
)


def test_where_no_night_is_switched_on_nothing_is_said(desk: Desk) -> None:
    desk.run()
    assert history_night.line(now=NIGHT + 60 * HOUR) == ""


def test_every_session_hears_of_the_text_and_how_to_search_it(
    desk: Desk, manager: Path
) -> None:
    history_night.apply()
    text = "History: what was said in T3, Codex and Claude is plain text"
    assert history_night.line(now=NIGHT).startswith(
        f"{text}. {_LOOK} No run was started yet."
    )
    desk.run()
    assert (
        history_night.line(now=NIGHT + 5 * HOUR)
        == f"{text} up to 11 Mar 00:30. {_LOOK}"
    )


def test_the_first_night_informs_and_the_second_one_asks(
    desk: Desk, manager: Path
) -> None:
    history_night.apply()
    desk.run()
    first = history_night.line(now=NIGHT + 27 * HOUR)
    assert "The next run tries again." in first and _LOOK in first
    assert "\n" not in first and "Tell your user" not in first
    second = history_night.line(now=NIGHT + 51 * HOUR)
    assert "Tell your user" in second and "harness history status" in second


@pytest.mark.parametrize("what", ["folder", "file"])
def test_what_cannot_be_opened_is_named_on_the_first_morning(
    desk: Desk, manager: Path, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """What lies there cannot be cleaned or found. So nothing goes on without it, and a person hears where it is and what to
    do."""
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    history_night.apply()
    desk.say("Water the beans.")
    desk.run()
    (path,) = desk.root.rglob("2026-*.txt")
    desk.say("Pick them.")
    shut = path.parent if what == "folder" else path
    where = str(shut.relative_to(desk.root.parent))
    mode = stat.S_IMODE(shut.stat().st_mode)
    shut.chmod(0)
    try:
        for words in (["write"], ["find", "beans"]):
            assert harness_cli.main(["history", *words]) == 1
            err = capsys.readouterr().err
            assert "right to read it" in err and err.splitlines()[-1] == f"  {where}"
        with pytest.raises(HarnessError, match="history_text_unreadable"):
            desk.run(NIGHT + 24 * HOUR)
        line = history_night.line(now=NIGHT + 30 * HOUR)
    finally:
        shut.chmod(mode)
    assert (
        f"{where} cannot be read, so no run can go on. Its owner needs the right to read it. "
        "Then run `harness history write`. Tell your user"
    ) in line
    desk.run(NIGHT + 31 * HOUR)
    assert history_night.line(now=NIGHT + 32 * HOUR).endswith(_LOOK)
    assert "Pick them." in path.read_text()


def test_the_brief_and_the_hand_off_carry_the_line(desk: Desk, manager: Path) -> None:
    history_night.apply()
    config = paths.resolve()
    desk.run(datetime.now(UTC))
    line = history_night.line()
    assert line.endswith(_LOOK)
    text, _ = radar.build_brief(config, desk.work, quiet_if_clean=True)
    assert line in text.splitlines()
    actor = radar.Actor("worker-a", "claudeAgent", True)
    for full in (True, False):
        state = handoff.collect_state(config, desk.work, actor, full=full)
        assert state["history"] == line
    whole: dict[str, Any] = {
        "draft": True,
        "runtime": None,
        "observations": None,
        "verification": [],
    }
    packet = handoff.render(state | whole, handoff.safe_point(state), None)
    assert f"## What was said before\n\n{line}\n" in packet


# --- the timer -----------------------------------------------------------------------------------------------------

_SYSTEMCTL = """echo "$@" >>"{log}"
case "$*" in
 *enable\\ --now*) [ -e "{tmp}/stuck" ] || {{ echo enabled >"{tmp}/enabled"; echo active >"{tmp}/active"; }};;
 *disable\\ --now*) [ -e "{tmp}/stuck" ] || {{ echo disabled >"{tmp}/enabled"; echo inactive >"{tmp}/active"; }};;
 *is-active*.service*) cat "{tmp}/service" 2>/dev/null || echo inactive;;
 *is-enabled*) cat "{tmp}/enabled" 2>/dev/null;;
 *is-active*) cat "{tmp}/active" 2>/dev/null;;
esac"""


def _yes(*_: object) -> bool:
    return True


def _no(*_: object) -> bool:
    return False


@pytest.fixture
def manager(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A made-up systemctl that remembers what it was asked, and an installed release."""
    log = desk.tmp / "systemctl.log"
    desk.program("systemctl", _SYSTEMCTL.format(log=log, tmp=desk.tmp))
    monkeypatch.setattr(history_night, "runs_from_installed", _yes)
    return log


def _units(desk: Desk) -> dict[str, str]:
    folder = desk.tmp / "config" / "systemd" / "user"
    return {p.name: p.read_text() for p in folder.glob("*")} if folder.is_dir() else {}


def test_the_night_is_one_step(
    desk: Desk, manager: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.settings.write_text('time_zone = "Asia/Kolkata"\nnightly = "06:00"\n')
    assert harness_cli.main(["history", "nightly"]) == 0
    assert "OnCalendar=*-*-* 06:00:00 Asia/Kolkata" in capsys.readouterr().out
    assert not _units(desk) and not manager.exists()
    assert harness_cli.main(["history", "nightly", "--apply"]) == 0
    units = _units(desk)
    assert sorted(units) == ["harness-history.service", "harness-history.timer"]
    for part in (
        "Nice=19",
        "IOSchedulingClass=idle",
        "TimeoutStartSec=2h",
        "RestartPreventExitStatus=1 2",
        '/.local/bin/harness" history write\n',
    ):
        assert part in units["harness-history.service"]
    assert "Persistent=true" in units["harness-history.timer"]
    asked = manager.read_text()
    assert "--user daemon-reload" in asked
    assert "--user enable --now harness-history.timer" in asked
    assert harness_cli.main(["history", "nightly", "--apply"]) == 0
    assert _units(desk) == units and history_night.timer() == "ok"
    assert harness_cli.main(["history", "nightly", "--remove"]) == 0
    assert "off and removed" in capsys.readouterr().out and not _units(desk)
    assert harness_cli.main(["history", "nightly", "--remove"]) == 0
    assert capsys.readouterr().out == "No timer.\n"


def test_the_timer_goes_without_any_settings(desk: Desk, manager: Path) -> None:
    history_night.apply()
    desk.settings.unlink()
    assert harness_cli.main(["history", "nightly", "--remove"]) == 0
    assert not _units(desk)


@pytest.mark.parametrize("how", ["stuck", "no answer", "at work"])
def test_a_timer_that_is_not_off_keeps_its_files_and_that_is_said(
    desk: Desk, manager: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    history_night.apply()
    if how == "stuck":
        (desk.tmp / "stuck").touch()
    elif how == "no answer":
        desk.program("systemctl", "exit 1")
    else:
        (desk.tmp / "service").write_text("activating\n")
    assert harness_cli.main(["history", "nightly", "--remove"]) == 1
    out, err = capsys.readouterr()
    code = "history_run_at_work" if how == "at work" else "history_timer_on"
    assert err.startswith(code) and "removed" not in out and len(_units(desk)) == 2


def test_doctor_sees_a_timer_that_is_off_or_old(desk: Desk, manager: Path) -> None:
    assert history_night.timer() == "none"
    history_night.apply()
    assert history_night.timer() == "ok"
    for name, word in (("enabled", "disabled"), ("active", "inactive")):
        path = desk.tmp / name
        good = path.read_text()
        path.write_text(f"{word}\n")
        assert history_night.timer() == "off"
        path.write_text(good)
    path = desk.tmp / "config" / "systemd" / "user" / "harness-history.timer"
    path.write_text(path.read_text().replace("06:00", "07:00"))
    assert history_night.timer() == "old"


def test_another_terminal_finds_the_same_timer(
    desk: Desk, manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_night.apply()
    monkeypatch.setenv("PATH", f"{desk.bin}:/usr/bin:/bin:/elsewhere")
    assert history_night.timer() == "ok"
    with monkeypatch.context() as patch:
        # The timer would read another T3 than this session does.
        patch.setenv("T3CODE_HOME", str(desk.tmp / "another"))
        assert history_night.timer() == "elsewhere"
    # A folder where the program looks by itself needs no line.
    monkeypatch.setenv("T3CODE_HOME", str(paths.resolve().home / ".t3"))
    assert "T3CODE_HOME" not in "".join(history_night.units().values())


def test_a_file_of_somebody_else_is_not_touched(desk: Desk, manager: Path) -> None:
    path = desk.tmp / "config" / "systemd" / "user" / "harness-history.timer"
    path.parent.mkdir(parents=True)
    path.write_text("[Timer]\n")
    for act in (history_night.apply, history_night.remove):
        with pytest.raises(HarnessError, match="history_unit_foreign"):
            act()
    assert path.read_text() == "[Timer]\n"


def test_a_checkout_installs_no_timer(
    desk: Desk,
    manager: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(history_night, "runs_from_installed", _no)
    assert harness_cli.main(["history", "nightly", "--apply"]) == 1
    assert "installed" in capsys.readouterr().err and not _units(desk)


def test_paths_with_odd_letters_stay_whole(
    desk: Desk, manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(desk.tmp / 'a "b" 100%'))
    history_night.apply()
    text = _units(desk)["harness-history.service"]
    assert 'a \\"b\\" 100%%"' in text


def test_a_run_that_finds_another_at_work_says_try_again(desk: Desk) -> None:
    desk.run()
    held, over = threading.Event(), threading.Event()

    def another() -> None:
        with files.exclusive_lock(desk.root / ".lock"):
            held.set()
            over.wait(30)

    other = threading.Thread(target=another)
    other.start()
    held.wait(30)
    try:
        assert harness_cli.main(["history", "write"]) == 75
    finally:
        over.set()
        other.join()
    assert history_night.health(NIGHT + HOUR).state == "good"


@pytest.mark.parametrize(
    ("readers", "who", "may"),
    [
        (None, "claude", True),
        (None, "shell", True),
        (None, "codex", False),
        (None, "antigravity", False),
        (None, "t3", False),
        ('["any"]', "codex", True),
        ('["any"]', "agent", True),
        ('["claude", "codex"]', "codex", True),
        ('["claude", "codex"]', "shell", False),
        ("[]", "claude", False),
    ],
)
def test_one_setting_says_who_is_shown_the_text_and_who_hears_of_it(
    desk: Desk,
    manager: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    readers: str | None,
    who: str,
    may: bool,
) -> None:
    monkeypatch.setattr(stores, "caller", lambda: who)
    if readers:
        desk.settings.write_text(f'time_zone = "UTC"\nreaders = {readers}\n')
    history_night.apply()
    desk.say("Water the beans.")
    desk.run()
    assert bool(history_night.line(now=NIGHT + HOUR)) is may
    assert harness_cli.main(["history", "find", "beans"]) == (0 if may else 1)
    out, err = capsys.readouterr()
    assert ("Water the beans." in out) is may and "Water" not in err
    assert err.startswith("history_not_for_caller") is not may


@pytest.mark.parametrize("readers", ['"any"', '["gemini"]', "[1]", "true"])
def test_readers_nobody_knows_stop_the_run_and_the_search(
    desk: Desk, manager: Path, readers: str
) -> None:
    desk.run()
    history_night.apply()
    desk.settings.write_text(f'time_zone = "UTC"\nreaders = {readers}\n')
    for act in (desk.run, lambda: history_find.find(["beans"])):
        with pytest.raises(HarnessError, match="history_config_invalid"):
            act()
    assert "history_config_invalid" in history_night.line(now=NIGHT + HOUR)
