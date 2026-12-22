"""Whether last night's text is whole, and who hears it when it is not. Every name and message here is invented."""

import hashlib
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
    history,
    history_night,
    history_store,
    history_t3,
    paths,
    radar,
)
from harness_core.coordination import commands, delivery
from harness_core.coordination.store import Store, actor_for_thread
from harness_core.errors import HarnessError

LEAD, TURN = "thread-lead", "run-for-the-message"
NIGHT = datetime(2026, 3, 11, 0, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)
THREADS = "orchestration_v2_projection_threads"
RUNS = "orchestration_v2_projection_runs"


class Desk:
    """A project with a lead, a bridge to T3 that writes down what it is asked to send, and the text."""

    def __init__(self, tmp: Path) -> None:
        self.tmp, self.work = tmp, tmp / "garden"
        self.db = tmp / "t3" / "userdata" / "statev2.sqlite"
        self.root = tmp / "state" / "agent-harness" / "history"
        self.settings = tmp / "config" / "agent-harness" / "history.toml"
        self.outbox, self.bin = tmp / "sent.jsonl", tmp / "bin"

    def configure(self, *more: str) -> None:
        lines = ('time_zone = "UTC"', *more)
        self.settings.write_text("\n".join(lines) + "\n")

    def program(self, name: str, body: str) -> None:
        self.bin.mkdir(exist_ok=True)
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(statement, args)
            db.commit()

    def thread(self, **payload: Any) -> None:
        self.sql(f"DELETE FROM {THREADS} WHERE thread_id=?", LEAD)
        body = json.dumps(payload)
        self.sql(f"INSERT INTO {THREADS} VALUES(?,'p1','Lead',NULL,NULL,?)", LEAD, body)

    def lead(self, *, known: bool = True) -> None:
        """Enrol the project. A lead that never connected has no thread on record."""
        config = paths.resolve()
        store = Store(config, self.work)
        commands.initialize(store, actor_for_thread(LEAD), name="Garden")
        # The harness's own bridge, approved for this project. What it would do in T3 is written down instead.
        bundle = b"// a made-up bridge"
        name = hashlib.sha256(bundle).hexdigest()
        place = config.data / "t3-client" / name / "deliver.mjs"
        place.parent.mkdir(parents=True, exist_ok=True)
        files.atomic_write(place, bundle)
        binding = delivery.team_binding(store)
        files.ensure_private_dir(binding.parent)
        bound = {"protocol": "team-v1", "workspace": str(store.root), "projectId": "p1"}
        bound |= {"digest": name, "version": "0.1.17"}
        files.atomic_write(binding, json.dumps(bound).encode())
        if known:
            with store.open(write=True) as db:
                who = actor_for_thread(LEAD)
                db.execute("INSERT INTO routes(actor,thread) VALUES(?,?)", (who, LEAD))

    def say(self, text: str, at: str = "2026-03-10T10:00:00.000Z") -> None:
        self.sql(
            "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,'r','assistant',0,?,NULL,?)",
            text,
            LEAD,
            at,
            json.dumps({"text": text}),
        )

    def run(self, now: datetime = NIGHT, **over: Any) -> history.Report:
        return history.write(now=now, **over)

    def report(self, now: datetime) -> history_night.Told:
        return history_night.report(send=True, now=now)

    def bridge(self, delivery: str = "queued") -> None:
        """What T3 answers from now on. Nothing means that the bridge fails."""
        item = json.dumps({"threadId": LEAD, "runId": TURN, "delivery": delivery})
        answer = f"printf '%s\\n' '{{\"index\":0,\"item\":{item}}}'"
        note = f'cat >>"{self.outbox}"; printf "\\0" >>"{self.outbox}"'
        self.program("node", f"{note}; {answer}" if delivery else "exit 1")

    def packets(self) -> list[dict[str, Any]]:
        """What the bridge was given."""
        if not self.outbox.exists():
            return []
        return [json.loads(p) for p in self.outbox.read_text().split("\0") if p]

    def sent(self) -> list[str]:
        """The messages that reached T3."""
        return [packet["notices"][0]["text"] for packet in self.packets()]

    def line(self, now: datetime, thread: str = "another") -> str:
        return history_night.line(self.work, thread, now=now)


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
    found.configure(f'report_to = "{found.work}"')
    monkeypatch.setattr(
        history_store, "atomic_write", partial(files.atomic_write, durable=False)
    )
    found.program("t3", "echo t3 v0.1.17")
    found.bridge()
    monkeypatch.setenv("PATH", f"{found.bin}:{os.environ['PATH']}")
    with closing(sqlite3.connect(found.db)) as db:
        db.executescript(t3_tables)
        db.commit()
    found.thread()
    return found


# --- the one answer ------------------------------------------------------------------------------------------------


def test_a_good_night(desk: Desk) -> None:
    desk.say("Water the beans.")
    assert desk.run().whole
    found = history_night.health(NIGHT + 5 * HOUR)
    assert found.state == "good" and found.good == NIGHT and not found.bad
    assert history_night.health(NIGHT + 25 * HOUR).state == "good"


def test_a_run_that_never_started(desk: Desk) -> None:
    assert history_night.health(NIGHT).state == "late"
    assert "No run has ended yet" in history_night.health(NIGHT).what
    desk.run()
    found = history_night.health(NIGHT + 27 * HOUR)
    assert found.state == "late" and found.bad
    assert found.what == "No run was started since 11 Mar 00:30. Is the timer on?"


@pytest.mark.parametrize(
    "damage",
    [
        {"good": "2026-03-10"},
        {"good": {"run": 1, "at": "2026-03-10"}},
        {"good": {"run": "1", "at": "2026-03-10T00:00:00+00:00"}},
        {"last": 7},
        {"last": {"run": 1, "at": "yesterday"}},
        {"last": {"run": 1, "at": "2026-03-10T00:00:00+00:00", "unknown": 5}},
        {"last": {"run": 1, "at": "2026-03-10T00:00:00+00:00", "behind": "many"}},
        {"failed": []},
        {"run": None},
        {"started": 12},
    ],
)
def test_a_record_that_makes_no_sense_is_said_and_healed(
    desk: Desk, damage: dict[str, Any]
) -> None:
    desk.lead()
    desk.run()
    path = desk.root / "state.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | damage))
    now = NIGHT + HOUR
    found = history_night.health(now)
    assert (
        found.state == "failed" and "record of the nightly run is damaged" in found.what
    )
    assert desk.line(now) and desk.report(now).sent
    desk.run(NIGHT + 2 * HOUR)
    assert history_night.health(NIGHT + 3 * HOUR).state == "good"


def test_a_clock_that_goes_back_hides_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.lead()
    desk.run()

    def killed(*_: Any, **__: Any) -> Any:
        raise SystemExit

    for earlier in (timedelta(0), HOUR, 48 * HOUR):
        with monkeypatch.context() as patch:
            patch.setattr(history_t3, "revisions", killed)
            with pytest.raises(SystemExit):
                desk.run(NIGHT - earlier)
        assert history_night.health(NIGHT + HOUR).state == "died", earlier
        desk.run()
        assert history_night.health(NIGHT + HOUR).state == "good"
    # A run that is dated ahead says nothing about how old the text is.
    desk.run(NIGHT + 120 * HOUR)
    found = history_night.health(NIGHT + 48 * HOUR)
    assert found.state == "late" and "still to come" in found.what
    # Nor does a message to the lead that was noted by a wrong clock silence the next one.
    assert desk.report(NIGHT + 48 * HOUR).sent
    path = desk.root.parent / "history-report.json"
    note = json.loads(path.read_text())
    path.write_text(json.dumps(note | {"at": "2027-01-01T00:00:00+00:00"}))
    desk.report(NIGHT + 49 * HOUR)
    assert len(desk.sent()) == 2


def test_a_run_that_died(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.run()

    def killed(*_: Any, **__: Any) -> Any:
        raise SystemExit

    with monkeypatch.context() as patch:
        # A kill leaves no time to write anything down.
        patch.setattr(history_t3, "revisions", killed)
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
        return False

    desk.say("Water the beans.")
    desk.run(NIGHT + 40 * HOUR, stop=look)
    assert set(seen) == {"running"}


@pytest.mark.parametrize("break_it", ["table", "settings"])
def test_a_run_that_stopped_with_a_reason(desk: Desk, break_it: str) -> None:
    desk.run()
    if break_it == "table":
        desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN title TO name")
    else:
        desk.settings.write_text("time_zone = 5\n")
    with pytest.raises(HarnessError):
        desk.run(NIGHT + 24 * HOUR)
    found = history_night.health(NIGHT + 25 * HOUR)
    code = "t3_run_schema" if break_it == "table" else "history_config_invalid"
    assert found.state == "failed" and code in found.what
    # The next good run makes it good again.
    if break_it == "table":
        desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN name TO title")
        desk.run(NIGHT + 26 * HOUR)
        assert history_night.health(NIGHT + 27 * HOUR).state == "good"


def test_a_busy_source_is_no_failure_until_it_is_late(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service manager asks for a report after every try, also when another try follows."""
    desk.lead()
    desk.run()

    def busy(*_: object, **__: object) -> None:
        raise HarnessError("history_source_busy")

    with monkeypatch.context() as patch:
        patch.setattr(history_t3, "revisions", busy)
        for n in range(4):
            with pytest.raises(HarnessError):
                desk.run(NIGHT + (24 + n / 3) * HOUR)
            desk.report(NIGHT + (24.1 + n / 3) * HOUR)
    assert desk.sent() == []
    desk.report(NIGHT + 27 * HOUR)
    assert (
        "No run was whole since 11 Mar 00:30. T3 was busy at every try, last 12 Mar 01:30."
        in desk.sent()[0]
    )


def test_the_disk_is_asked_after_the_run(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run says it wrote everything. The proof is what the disk says, not its word."""
    desk.say("in January", at="2026-01-05T10:00:00.000Z")
    real = partial(files.atomic_write, durable=False)

    def loses_one(path: Path, data: bytes, **over: Any) -> bool:
        return path.name == "sources.json" or real(path, data, **over)

    with monkeypatch.context() as patch:
        patch.setattr(history_store, "atomic_write", loses_one)
        report = desk.run()
    assert report.behind == 1 and not report.whole and not report.ok
    found = history_night.health(NIGHT + HOUR)
    assert found.state == "partly" and "1 thread or session" in found.what
    assert desk.run(NIGHT + 2 * HOUR).whole


def test_a_stopped_run_is_shown_and_is_no_failure_until_it_is_late(desk: Desk) -> None:
    desk.lead()
    desk.run()
    desk.say("Water the beans.")
    report = desk.run(NIGHT + 5 * HOUR, stop=lambda: True)
    assert report.stopped and not report.ok and not report.odd
    found = history_night.health(NIGHT + 6 * HOUR)
    assert found.state == "stopped" and not found.bad and found.good == NIGHT
    assert (
        "was stopped with 1 threads or sessions left. The next one goes on."
        in found.what
    )
    desk.report(NIGHT + 6 * HOUR)
    assert desk.sent() == []
    found = history_night.health(NIGHT + 30 * HOUR)
    assert found.state == "late" and "was stopped with 1" in found.what


def test_findings_need_a_look_but_the_text_goes_on(desk: Desk) -> None:
    desk.say("Water the beans.")
    desk.run()
    path = min(desk.root.rglob("*-*.md"))
    path.write_text(path.read_text() + "beets")
    desk.say("Feed them.")
    desk.run(NIGHT + HOUR)
    found = history_night.health(NIGHT + 2 * HOUR)
    assert found.state == "look" and not found.bad and "1 file" in found.what
    assert "beans" not in found.what and path.name not in found.what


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


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("hours", [1, 27, 40])
def test_a_session_that_can_only_read_says_the_same(
    desk: Desk, hours: int, told: bool
) -> None:
    desk.lead()
    desk.run()
    now = NIGHT + hours * HOUR
    if told:
        desk.report(now)
    full = history_night.health(now), desk.line(now)
    state = desk.root.parent
    there = {p for p in state.rglob("*")}
    with _read_only(state):
        assert (history_night.health(now), desk.line(now)) == full
        assert {p for p in state.rglob("*")} == there
    assert full[0].state == ("good" if hours == 1 else "late")
    assert "record" not in full[1] and "cannot" not in full[1]


def test_a_run_at_work_is_seen_with_the_right_to_read_alone(desk: Desk) -> None:
    desk.run()
    lock = desk.root / ".lock"
    with files.exclusive_lock(lock), _read_only(desk.root):
        assert files.lock_is_held(lock)
        assert history_night.health(NIGHT + 40 * HOUR).state == "running"
    assert not files.lock_is_held(lock)
    assert not files.lock_is_held(desk.root / "no such file")


def test_a_reader_that_fails_never_speaks_of_the_night(desk: Desk) -> None:
    desk.lead()
    desk.run()
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    now = NIGHT + 27 * HOUR
    for path in (desk.root / "state.json", desk.root / ".lock", desk.settings):
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        found, line = history_night.health(now), desk.line(now)
        other = history_night.line(desk.tmp, "x", now=now)
        told = desk.report(now)
        path.chmod(mode)
        assert found.state == "unknown" and not found.bad, path
        assert "says nothing about the night" in found.what
        assert "says nothing about the night" in line and "lead" not in line
        # Without the settings it is not known which project it is about.
        assert (other == "") == (path != desk.settings)
        assert not told.sent and desk.sent() == []
    # A record that nobody can read is a failure of the night: the next run stops at it too.
    (desk.root / "state.json").write_text("{")
    found = history_night.health(now)
    assert found.state == "failed" and "state_file_invalid" in found.what


def test_where_it_is_not_set_up_nothing_is_said(desk: Desk) -> None:
    desk.settings.unlink()
    assert history_night.health(NIGHT).state == "off"
    assert desk.line(NIGHT) == "" and not desk.report(NIGHT).sent


# --- who hears it --------------------------------------------------------------------------------------------------


def _late(desk: Desk) -> datetime:
    desk.run()
    return NIGHT + 27 * HOUR


def test_the_lead_is_told_once_and_again_after_a_day(desk: Desk) -> None:
    desk.lead()
    now = _late(desk)
    assert desk.report(now).sent
    (only,) = desk.sent()
    (packet,) = desk.packets()
    assert packet["queue"] is True and packet["notices"][0]["threadId"] == LEAD
    for part in (
        "No run was started since 11 Mar 00:30",
        "27 hours",
        "delete old threads and sessions on their own",
        "What they delete before the next whole run is lost.",
        "harness history write",
    ):
        assert part in only
    # The lead still has it. Nothing is said twice in a day.
    assert desk.report(now + 6 * HOUR).sent and len(desk.sent()) == 1
    desk.report(now + 24 * HOUR)
    assert len(desk.sent()) == 2


def test_another_reason_is_said_at_once_and_the_end_is_said_once(desk: Desk) -> None:
    desk.lead()
    now = _late(desk)
    desk.report(now)
    desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN title TO name")
    with pytest.raises(HarnessError):
        desk.run(now + HOUR)
    desk.report(now + HOUR)
    desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN name TO title")
    desk.run(now + 2 * HOUR)
    desk.report(now + 3 * HOUR)
    desk.report(now + 4 * HOUR)
    first, second, third = desk.sent()
    assert "t3_run_schema" in second and "whole again" in third and first != second


def test_the_end_is_said_later_if_it_cannot_be_said_now(desk: Desk) -> None:
    desk.lead()
    now = _late(desk)
    desk.report(now)
    # Another failure that nobody could be told of does not make the lead forget the first.
    desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN title TO name")
    with pytest.raises(HarnessError):
        desk.run(now + HOUR)
    desk.bridge("")
    assert not desk.report(now + HOUR).sent
    desk.sql(f"ALTER TABLE {THREADS} RENAME COLUMN name TO title")
    desk.run(now + 2 * HOUR)
    assert not desk.report(now + 2 * HOUR).sent and len(desk.sent()) == 1
    desk.bridge()
    assert desk.report(now + 8 * HOUR).sent and "whole again" in desk.sent()[1]
    desk.report(now + 14 * HOUR)
    assert len(desk.sent()) == 2


def test_a_finding_is_said_once_and_its_end_is_not(desk: Desk) -> None:
    desk.lead()
    desk.say("Water the beans.")
    desk.run()
    path = min(desk.root.rglob("*-*.md"))
    before = path.read_text()
    path.write_text(before + "beets")
    desk.say("Feed them.")
    for n in range(1, 4):
        desk.run(NIGHT + n * 24 * HOUR)
        desk.report(NIGHT + n * 24 * HOUR + HOUR)
    assert len(desk.sent()) == 1 and "beets" not in desk.sent()[0]
    path.write_text(before)
    desk.run(NIGHT + 96 * HOUR)
    desk.report(NIGHT + 97 * HOUR)
    assert len(desk.sent()) == 1


def _away(desk: Desk, how: str) -> None:
    if how in ("settled", "archived"):
        desk.thread(**{f"{how}At": "2026-03-01T00:00:00.000Z"})
    elif how == "deleted":
        desk.sql(f"UPDATE {THREADS} SET deleted_at='x'")
    elif how == "gone":
        desk.sql(f"DELETE FROM {THREADS}")
    elif how == "refused":
        desk.bridge("")
    else:
        desk.db.unlink()


def _note_findings(desk: Desk, at: datetime, **found: Any) -> None:
    path = desk.root / "state.json"
    state = json.loads(path.read_text())
    stamp, number = at.isoformat(timespec="seconds"), state["run"] + 1
    good = {"run": number, "at": stamp}
    last = {**good, "whole": True, "stopped": False, **found}
    now = {"run": number, "started": stamp, "good": good, "last": last}
    path.write_text(json.dumps(state | now))


def test_a_finding_is_told_once_per_kind_and_not_per_number(desk: Desk) -> None:
    desk.lead()
    desk.run()
    nights: list[tuple[dict[str, Any], int]] = [
        ({"unknown": {"song": 12}}, 1),
        ({"unknown": {"song": 15}}, 1),
        ({}, 1),
        ({"unknown": {"song": 3}}, 1),
        ({"unknown": {"song": 3, "dance": 1}}, 2),
        ({"unknown": {"dance": 4}, "broken_rows": 2}, 3),
        ({"broken_rows": 9}, 3),
    ]
    for n, (found, messages) in enumerate(nights, 1):
        at = NIGHT + n * 24 * HOUR
        _note_findings(desk, at, **found)
        desk.report(at + HOUR)
        desk.report(at + 7 * HOUR)
        assert len(desk.sent()) == messages, (n, found)
    assert "12 pieces of an unknown kind" in desk.sent()[0]
    assert (
        "4 pieces" in desk.sent()[2]
        and "2 rows of T3 or of a session file" in desk.sent()[2]
    )
    # After a week without it, it is news again.
    at = NIGHT + 20 * 24 * HOUR
    _note_findings(desk, at, broken_rows=1)
    desk.report(at + HOUR)
    assert len(desk.sent()) == 4


def test_a_night_that_works_again_with_a_known_finding_is_said(desk: Desk) -> None:
    desk.lead()
    desk.run()
    _note_findings(desk, NIGHT, unreadable=1)
    desk.report(NIGHT + HOUR)
    desk.report(NIGHT + 27 * HOUR)
    _note_findings(desk, NIGHT + 28 * HOUR, unreadable=1)
    desk.report(NIGHT + 29 * HOUR)
    assert ["up to date, except" in m for m in desk.sent()] == [True, False, True]


@pytest.mark.parametrize(
    ("how", "why"),
    [
        ("settled", "is settled"),
        ("archived", "is archived"),
        ("deleted", "is deleted"),
        ("gone", "is not in T3"),
        ("refused", "did not take"),
        ("no file", "cannot be read"),
    ],
)
def test_a_lead_that_cannot_be_reached(desk: Desk, how: str, why: str) -> None:
    desk.lead()
    now = _late(desk)
    _away(desk, how)
    told = desk.report(now)
    assert not told.sent and why in told.why and desk.sent() == []
    line = desk.line(now)
    assert "Nobody could be told" in line and why in line and "Tell the owner" in line
    # As soon as somebody can be reached, the next check says it.
    desk.bridge()
    if not desk.db.exists():
        return
    desk.thread()
    assert desk.report(now + 6 * HOUR).sent


def test_a_question_that_waits_is_never_answered_by_a_report(desk: Desk) -> None:
    """T3 takes a message to a thread that waits on a question as the answer."""
    desk.lead()
    now = _late(desk)
    desk.sql(
        "INSERT INTO orchestration_v2_projection_runtime_requests VALUES('q','thread-lead','n','user_input','pending','2026-03-11',NULL,'{}')"
    )
    told = desk.report(now)
    assert not told.sent and "waits for an answer" in told.why and desk.sent() == []
    # A permission request is no question. T3 keeps the message for the next turn.
    desk.sql("UPDATE orchestration_v2_projection_runtime_requests SET kind='command'")
    assert desk.report(now + HOUR / 2).sent
    desk.outbox.unlink()
    (desk.root.parent / "history-report.json").unlink()
    desk.sql(
        "UPDATE orchestration_v2_projection_runtime_requests SET kind='user_input'"
    )
    assert not desk.report(now + HOUR / 2).sent
    desk.sql(
        "UPDATE orchestration_v2_projection_runtime_requests SET status='resolved'"
    )
    assert desk.report(now + HOUR).sent


def test_an_uncertain_message_is_sent_again_under_the_same_name(desk: Desk) -> None:
    """T3 takes a second message with the same name for the first one."""
    desk.lead()
    now = _late(desk)
    desk.bridge("uncertain")
    told = desk.report(now)
    assert not told.sent and "did not take" in told.why
    desk.bridge()
    assert desk.report(now + HOUR).sent
    desk.report(now + 26 * HOUR)
    names = [packet["notices"][0]["batch"] for packet in desk.packets()]
    assert names[0] == names[1] != names[2]


def test_a_message_that_waits_for_ever_has_told_nobody(desk: Desk) -> None:
    """T3 holds the queue of a thread whose last turn failed. It took the message, and nobody reads it."""
    desk.lead()
    now = _late(desk)
    desk.sql(f"CREATE TABLE {RUNS}(run_id TEXT PRIMARY KEY, status TEXT)")
    desk.sql(f"INSERT INTO {RUNS} VALUES(?,'queued')", TURN)
    assert desk.report(now).sent and "has a message about it" in desk.line(now)
    # A turn that goes on for a while is no reason to worry anybody.
    assert desk.report(now + HOUR).sent
    for hours in (6, 12, 30):
        told = desk.report(now + hours * HOUR)
        assert not told.sent and "still waits" in told.why
        assert "Tell the owner" in desk.line(now + hours * HOUR)
    # No second message was put behind the first.
    assert len(desk.sent()) == 1
    desk.sql(f"UPDATE {RUNS} SET status='completed'")
    assert desk.report(now + 31 * HOUR).sent and len(desk.sent()) == 2
    assert "has a message about it" in desk.line(now + 31 * HOUR)


def test_a_message_that_waited_and_was_read_is_told(desk: Desk) -> None:
    desk.lead()
    now = _late(desk)
    desk.sql(f"CREATE TABLE {RUNS}(run_id TEXT PRIMARY KEY, status TEXT)")
    desk.sql(f"INSERT INTO {RUNS} VALUES(?,'queued')", TURN)
    desk.report(now)
    assert not desk.report(now + 6 * HOUR).sent
    desk.sql(f"UPDATE {RUNS} SET status='running'")
    assert desk.report(now + 12 * HOUR).sent and len(desk.sent()) == 1
    assert "has a message about it" in desk.line(now + 12 * HOUR)


def test_without_a_bridge_nobody_is_told_and_that_is_said(desk: Desk) -> None:
    desk.lead()
    now = _late(desk)
    delivery.team_binding(Store(paths.resolve(), desk.work)).unlink()
    assert "bridge to T3 is not set up" in desk.report(now).why
    assert "Tell the owner" in desk.line(now)


def test_no_lead_on_record_or_no_record(desk: Desk) -> None:
    now = _late(desk)
    assert "no project record" in desk.report(now).why
    desk.lead(known=False)
    assert "no thread on record" in desk.report(now).why
    desk.configure()
    assert "report_to" in desk.report(now).why


# --- the line at session start -------------------------------------------------------------------------------------


def test_the_line_says_what_to_do(desk: Desk) -> None:
    desk.lead()
    desk.run()
    assert desk.line(NIGHT + HOUR) == ""
    now = NIGHT + 27 * HOUR
    waits = desk.line(now)
    assert "The lead is told at the next check. Nothing for you to do." in waits
    assert "You lead" in desk.line(now, LEAD) and "harness history write" in desk.line(
        now, LEAD
    )
    desk.report(now)
    knows = desk.line(now + HOUR)
    assert (
        knows.endswith("The lead has a message about it. Nothing for you to do.")
        and "\n" not in knows
    )
    assert "You lead" in desk.line(now + HOUR, LEAD)


def test_a_finding_nobody_was_told_of_is_in_the_line(desk: Desk) -> None:
    desk.lead()
    desk.run()
    _note_findings(desk, NIGHT, broken_rows=1)
    assert "The lead is told at the next check" in desk.line(NIGHT + HOUR)
    assert "the checks stopped too" in desk.line(NIGHT + 12 * HOUR)
    desk.report(NIGHT + 13 * HOUR)
    assert desk.line(NIGHT + 14 * HOUR) == ""


def test_checks_that_stopped_are_noticed_without_a_timer(desk: Desk) -> None:
    desk.lead()
    desk.run()
    late = desk.line(NIGHT + 26 * HOUR + 9 * HOUR)
    assert "Nobody was told" in late and "Tell the owner" in late


def test_the_line_is_only_for_the_named_project(desk: Desk, tmp_path: Path) -> None:
    now = _late(desk)
    (tmp_path / "other" / ".git").mkdir(parents=True)
    assert history_night.line(tmp_path / "other", "x", now=now) == ""
    desk.configure()
    # Without a named project there is no lead to tell, so whoever starts next hears it.
    line = history_night.line(tmp_path / "other", "x", now=now)
    assert "No run was started" in line and "harness history write" in line


def test_the_brief_carries_the_line(desk: Desk) -> None:
    config = paths.resolve()
    _late(desk)
    text, _ = radar.build_brief(config, desk.work, quiet_if_clean=True)
    assert "History: No run was started since 11 Mar" in text
    history.write()
    text, _ = radar.build_brief(config, desk.work, quiet_if_clean=True)
    assert "History" not in text


# --- the timers ----------------------------------------------------------------------------------------------------


def _yes(*_: object) -> bool:
    return True


def _no(*_: object) -> bool:
    return False


@pytest.fixture
def manager(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A made-up systemctl that remembers what it was asked, and an installed release."""
    log = desk.tmp / "systemctl.log"
    desk.program(
        "systemctl",
        f'echo "$@" >>"{log}"; case "$*" in *is-enabled*) cat "{desk.tmp}/enabled" 2>/dev/null;; *is-active*) cat "{desk.tmp}/active" 2>/dev/null;; esac',
    )
    monkeypatch.setattr(history_night, "runs_from_installed", _yes)
    (desk.tmp / "active").write_text("active\nactive\n")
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
    assert sorted(units) == [
        "harness-history-report.service",
        "harness-history-report.timer",
        "harness-history.service",
        "harness-history.timer",
    ]
    run = units["harness-history.service"]
    for part in (
        "OnFailure=harness-history-report.service",
        "OnSuccess=harness-history-report.service",
        "Nice=19",
        "IOSchedulingClass=idle",
        "TimeoutStartSec=2h",
        "RestartPreventExitStatus=1 2",
        "history write",
    ):
        assert part in run
    assert "Persistent=true" in units["harness-history.timer"]
    assert (
        "OnCalendar=*-*-* 03,09,15,21:00:00 Asia/Kolkata"
        in units["harness-history-report.timer"]
    )
    assert "history report --send" in units["harness-history-report.service"]
    asked = manager.read_text()
    assert "--user daemon-reload" in asked
    assert (
        "--user enable --now harness-history.timer harness-history-report.timer"
        in asked
    )
    before = _units(desk)
    assert harness_cli.main(["history", "nightly", "--apply"]) == 0
    assert _units(desk) == before
    assert harness_cli.main(["history", "nightly", "--remove"]) == 0
    assert not _units(desk)


def test_doctor_sees_a_timer_that_is_off_or_old(desk: Desk, manager: Path) -> None:
    assert history_night.timers() == "none"
    history_night.apply()
    (desk.tmp / "enabled").write_text("enabled\nenabled\n")
    assert history_night.timers() == "ok"
    (desk.tmp / "enabled").write_text("enabled\ndisabled\n")
    assert history_night.timers() == "off"
    (desk.tmp / "enabled").write_text("enabled\nenabled\n")
    (desk.tmp / "active").write_text("active\ninactive\n")
    assert history_night.timers() == "off"
    (desk.tmp / "active").write_text("active\nactive\n")
    assert history_night.timers() == "ok"
    path = desk.tmp / "config" / "systemd" / "user" / "harness-history.timer"
    path.write_text(path.read_text().replace("06:00", "07:00"))
    assert history_night.timers() == "old"


def test_another_terminal_finds_the_same_timers(
    desk: Desk, manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_night.apply()
    (desk.tmp / "enabled").write_text("enabled\nenabled\n")
    monkeypatch.setenv("PATH", f"{desk.bin}:/usr/bin:/bin:/elsewhere")
    assert history_night.timers() == "ok"
    with monkeypatch.context() as patch:
        # The timers would read another T3 than this session does.
        patch.setenv("T3CODE_HOME", str(desk.tmp / "another"))
        assert history_night.timers() == "elsewhere"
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


# --- the commands --------------------------------------------------------------------------------------------------


def test_what_the_commands_answer(
    desk: Desk, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.lead()
    desk.run(datetime.now(UTC) - 30 * HOUR)
    assert harness_cli.main(["history", "report"]) == 1
    assert "No run was started" in capsys.readouterr().out and not desk.sent()
    assert harness_cli.main(["history", "report", "--send"]) == 0
    assert len(desk.sent()) == 1 and "told" in capsys.readouterr().out
    assert harness_cli.main(["history", "write"]) == 0
    assert harness_cli.main(["history", "report"]) == 0
    capsys.readouterr()
    assert harness_cli.main(["history", "report", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "good"


def test_a_busy_source_is_tried_again_and_is_no_failure(desk: Desk) -> None:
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


def test_a_drill_reaches_the_lead_and_changes_nothing(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.lead()
    desk.run(datetime.now(UTC))
    assert harness_cli.main(["history", "report", "--drill"]) == 0
    assert "DRILL" in desk.sent()[0] and "Nothing is wrong" in desk.sent()[0]
    assert harness_cli.main(["history", "report", "--send"]) == 0
    assert len(desk.sent()) == 1


def test_the_record_of_reports_is_private(desk: Desk) -> None:
    now = _late(desk)
    desk.report(now)
    path = desk.tmp / "state" / "agent-harness" / "history-report.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert set(json.loads(path.read_text())) == {
        "key",
        "at",
        "sent",
        "why",
        "open",
        "looked",
        "run",
    }
