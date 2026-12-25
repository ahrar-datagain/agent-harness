"""The daily text of what was said, from a made-up T3 file. Every name and message here is invented."""

import json
import shutil
import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import harness_cli
from harness_core import (
    files,
    history,
    history_days,
    history_find,
    history_known,
    history_rules,
    history_state,
    history_t3,
    t3_runs,
)
from harness_core.errors import HarnessError
from harness_core.history_sessions import Homes
from harness_core.history_text import key_of, parse

UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
YESTERDAY = "2026-03-10"


class Host:
    """A T3 file that a test can change between two runs."""

    def __init__(self, path: Path, root: Path) -> None:
        self.path, self.root = path, root
        self.count = 0

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA synchronous=OFF")
            db.execute(statement, args)
            db.commit()

    def thread(self, tid: str, title: str = "Plan the garden", **over: Any) -> None:
        payload = {
            "lineage": {
                "parentThreadId": over.get("parent"),
                "relationshipToParent": "subagent" if over.get("parent") else None,
            },
            "modelSelection": {"instanceId": "local", "model": "alpha-1"},
        }
        self.sql(
            "INSERT INTO orchestration_v2_projection_threads VALUES(?,?,?,?,NULL,?)",
            tid,
            over.get("project", "p1"),
            title,
            over.get("updated_at", "2026-03-10T12:00:00.000Z"),
            json.dumps(payload),
        )

    def say(self, tid: str, text: str, **over: Any) -> str:
        self.count += 1
        mid = over.get("id", f"message:{tid}:{self.count:06d}")
        role = over.get("role", "user")
        payload: dict[str, Any] = {
            "text": text,
            "createdBy": over.get("by", "user" if role == "user" else "agent"),
            "attachments": over.get("attachments", []),
        }
        if over.get("by") == "":
            del payload["createdBy"]
        if "schedule" in over:
            payload["scheduledTaskId"] = over["schedule"]
        self.sql(
            "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?,?,?,?)",
            mid,
            tid,
            "r",
            role,
            over.get("streaming", 0),
            over.get("at", f"{YESTERDAY}T10:00:{self.count % 60:02d}.000Z"),
            None,
            over.get("raw", json.dumps(payload)),
        )
        return mid

    def item(self, tid: str, kind: str, **body: Any) -> str:
        self.count += 1
        iid = f"item:{self.count}"
        self.sql(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,1,?,'completed',?,?)",
            iid,
            tid,
            body.pop("node", None),
            kind,
            body.pop("at", f"{YESTERDAY}T11:00:00.000Z"),
            json.dumps(body),
        )
        return iid

    def ask(self, tid: str, rid: str, kind: str = "user_input", **over: Any) -> None:
        reply = {k: over[k] for k in ("answers", "decision", "feedback") if k in over}
        item = {k: over[k] for k in ("questions", "prompt", "reason") if k in over}
        form = "user_input_request" if kind == "user_input" else "approval_request"
        self.item(tid, form, node=f"n-{rid}", requestId=rid, **item)
        self.sql(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES(?,?,?,?,?,?,?,?)",
            rid,
            tid,
            f"n-{rid}",
            kind,
            over.get("status", "resolved"),
            over.get("at", f"{YESTERDAY}T12:00:00.000Z"),
            over.get("answered", f"{YESTERDAY}T12:30:00.000Z"),
            json.dumps(reply),
        )

    def run(self, now: datetime = NOW, **over: Any) -> history.Report:
        homes = Homes(self.root / "no", self.root / "none")
        return history.write(homes, now=now, **over)

    def file(self, tid: str, day: str = YESTERDAY) -> Path:
        return self.root.joinpath(*day.split("-")) / f"{day}-{key_of(tid)}.txt"

    def files(self, day: str = YESTERDAY) -> dict[str, str]:
        folder = self.root.joinpath(*day.split("-"))
        if not folder.is_dir():
            return {}
        return {p.name: p.read_text() for p in sorted(folder.iterdir())}

    def owner(self, day: str = YESTERDAY) -> str:
        """What the owner typed on a day, with what is noted of each piece."""
        docs = [
            parse(text.encode(), date.fromisoformat(day), UTC_ZONE)
            for text in self.files(day).values()
        ]
        said = [e for doc in docs for e in doc.entries if e.who == "Owner"]
        return "".join(f"## {e.about}\n{e.text}\n" for e in said)

    def read_nothing(self) -> None:
        """As if every source had changed."""
        state = history_state.look(history_state.settings())
        assert state
        state.read = {}
        state.save()

    def only(self, day: str = YESTERDAY) -> str:
        found = [v for k, v in self.files(day).items() if k[0] != "_"]
        assert len(found) == 1
        return found[0]


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, t3_tables: str) -> Host:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text('time_zone = "UTC"\n')
    path = tmp_path / "t3" / "userdata" / "statev2.sqlite"
    path.parent.mkdir(parents=True)
    # Waiting for the disk thousands of times would prove nothing here.
    quick = partial(files.atomic_write, durable=False)
    for module in (history_days, history_state, history_known):
        monkeypatch.setattr(module, "atomic_write", quick)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(t3_tables)
        db.execute("INSERT INTO projection_projects VALUES('p1','Allotment','/x')")
        db.execute("INSERT INTO projection_projects VALUES('p2','Boat shed','/y')")
        db.commit()
    return Host(path, tmp_path / "state" / "agent-harness" / "history-text")


# --- one file per thread and day -----------------------------------------------------------------------------------


def test_a_day_becomes_one_file_per_thread(host: Host) -> None:
    host.thread("t1", parent="t0")
    host.say("t1", "Where do the beans go?", at=f"{YESTERDAY}T09:05:01.000Z")
    host.say("t1", "By the fence.\nThey need sun.", role="assistant")
    host.thread("t2", "Mend the roof", project="p2")
    host.say("t2", "Start with the ridge.", role="assistant")
    report = host.run()
    assert (report.sources, report.read, report.written) == (2, 2, 2)
    names = {host.file(tid).name for tid in ("t1", "t2")}
    assert host.files().keys() == names
    text = host.file("t1").read_text()
    head, _, _ = text.partition("\n\n")
    assert head.splitlines() == [
        "# Plan the garden",
        "note: for reading and searching. Something can be missing here. The source has the last word.",
        "project: Allotment",
        "thread: t1",
        "parent: t0",
        "agent: local/alpha-1",
        "source: T3",
        "day: 2026-03-10 UTC",
        "read: 2026-03-11 01:00",
    ]
    assert "## 09:05:01 Owner (1 line, " in text
    assert "By the fence.\nThey need sun.\n" in text and " Agent (2 lines, " in text
    for path in host.root.parent.rglob("*"):
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path


def _everything(root: Path) -> dict[Path, tuple[int, int]]:
    """Every text and view, by what a replacement changes even if the bytes stay."""
    return {
        p: ((info := p.stat()).st_ino, info.st_mtime_ns)
        for p in root.rglob("*")
        if p.suffix == ".txt"
    }


def test_the_second_run_changes_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Water at dusk.")
    host.run()
    before = _everything(host.root)
    assert len(before) == 1
    report = host.run(NOW + timedelta(days=1))
    assert (report.written, report.read) == (0, 0) and _everything(host.root) == before
    # What was read is a note that only saves work.
    host.read_nothing()
    report = host.run(NOW + timedelta(days=1))
    assert (report.written, report.read) == (0, 1) and _everything(host.root) == before


def test_a_new_title_reaches_every_day(host: Host) -> None:
    host.thread("t1", "New thread")
    host.say("t1", "Order seeds.", at="2026-03-09T10:00:00.000Z")
    host.say("t1", "Sow them.")
    host.run()
    names = list(host.files())
    host.sql("UPDATE orchestration_v2_projection_threads SET title='Seeds for spring'")
    # A project's new title is in no thread's log.
    host.sql("UPDATE projection_projects SET title='Kitchen garden'")
    assert host.run().written == 2 and list(host.files()) == names
    for day in ("2026-03-09", YESTERDAY):
        assert host.only(day).startswith("# Seeds for spring\n")


# --- a later run never makes a day shorter -------------------------------------------------------------------------


def test_a_whole_day_survives_deleted_threads(host: Host) -> None:
    """13,200 messages in 120 threads. Then 40 threads are gone, 40 lost half, and 40 are as before."""
    stamp = datetime(2026, 3, 10, tzinfo=UTC)
    with closing(sqlite3.connect(host.path)) as db:
        for t in range(120):
            db.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES(?,'p1',?,NULL,NULL,'{}')",
                (f"t{t}", f"Bed {t}"),
            )
            db.executemany(
                "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,'r',?,0,?,NULL,?)",
                (
                    (
                        f"m{t}-{m}",
                        f"t{t}",
                        "user" if m % 10 == 0 else "assistant",
                        (stamp + timedelta(seconds=m * 7 + t)).isoformat(
                            timespec="milliseconds"
                        )[:-6]
                        + "Z",
                        json.dumps(
                            {"text": f"word{t}x{m}\nsecond line", "createdBy": "user"}
                        ),
                    )
                    for m in range(110)
                ),
            )
        db.commit()
    host.run()
    before = host.files()
    assert len(before) == 120
    assert "".join(before.values()).count("\nsecond line\n") == 13_200
    with closing(sqlite3.connect(host.path)) as db:
        db.execute(
            "DELETE FROM orchestration_v2_projection_messages WHERE CAST(substr(thread_id,2) AS INT)<40"
        )
        db.execute(
            "UPDATE orchestration_v2_projection_threads SET deleted_at='x',title='Deleted thread' WHERE CAST(substr(thread_id,2) AS INT)<20"
        )
        db.execute(
            "DELETE FROM orchestration_v2_projection_threads WHERE CAST(substr(thread_id,2) AS INT) BETWEEN 20 AND 39"
        )
        db.execute(
            "DELETE FROM orchestration_v2_projection_messages WHERE CAST(substr(thread_id,2) AS INT) BETWEEN 40 AND 79 AND rowid%2=0"
        )
        db.commit()
    report = host.run()
    # The 40 that are gone say so, and nothing else is another.
    assert (report.written, report.gone) == (40, 40)
    since = "source: T3; gone since 2026-03-11"
    after = {
        name: text.replace(since, "source: T3") for name, text in host.files().items()
    }
    assert after == before and str(host.files()).count(since) == 40
    assert host.run().written == 0


def test_a_source_that_is_gone_keeps_its_text_and_says_so(host: Host) -> None:
    """One day this text is all that is left of a thread."""
    host.thread("t1")
    host.say("t1", "Dig here.", at="2026-02-01T10:00:00.000Z")
    host.run()
    host.sql("UPDATE orchestration_v2_projection_threads SET deleted_at='x'")
    for _ in range(2):
        assert host.run(NOW + timedelta(days=1)).gone == 1
    text = host.only("2026-02-01")
    assert "source: T3; gone since 2026-03-12\n" in text and "Dig here." in text
    # Somebody brought it back.
    host.sql("UPDATE orchestration_v2_projection_threads SET deleted_at=NULL")
    assert host.run(NOW + timedelta(days=2)).gone == 0
    assert "source: T3\n" in host.only("2026-02-01")


def test_what_is_gone_stays_and_what_is_new_is_added(host: Host) -> None:
    host.thread("t1")
    lost = host.say("t1", "Buy twine.")
    host.say("t1", "Buy canes.")
    host.run()
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", lost
    )
    host.say("t1", "Buy netting.")
    report = host.run()
    for text in (host.only(), host.owner()):
        assert [
            text.index(w) for w in ("Buy twine.", "Buy canes.", "Buy netting.")
        ] == sorted(text.index(w) for w in ("Buy twine.", "Buy canes.", "Buy netting."))
    assert report.written == 1 and host.run().written == 0


# --- whose words ---------------------------------------------------------------------------------------------------


def test_only_what_a_person_typed_is_the_owners(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "typed by hand")
    host.say("t1", "typed before T3 noted who", by="")
    host.say("t1", "Which bed?\nThe south one", id="async-answer:q1")
    host.say("t1", "brief from another agent", by="agent")
    host.say("t1", "notice from the server", by="system")
    host.say("t1", "repeated by a schedule", schedule="s1")
    host.say("t1", "an answer", role="assistant")
    host.say("t1", "an answer marked as the user's", role="assistant", by="user")
    host.run()
    owner = host.owner()
    assert owner.count("## ") == 3
    for word in ("typed by hand", "typed before", "The south one"):
        assert word in owner
    for word in ("brief from", "notice from", "repeated by", "an answer"):
        assert word not in owner
    text = host.only()
    for label in ("Owner", "Brief", "System", "Schedule", "Agent"):
        assert f" {label} (" in text


def test_reasoning_is_left_out_and_attachments_are_named(host: Host) -> None:
    host.thread("t1")
    host.say(
        "t1",
        "let me think",
        role="assistant",
        id="message:provider:x:msg_1%3Athinking%3A1",
    )
    host.say(
        "t1",
        history_t3.ATTACHMENT_ONLY,
        attachments=[{"name": "bed.png"}, {"name": "roof\n.jpg"}],
    )
    host.say("t1", "")
    report = host.run()
    text = host.only()
    assert "let me think" not in text and "User attached" not in text
    assert "[attached: bed.png]\n[attached: roof .jpg]\n" in text
    assert text.count("\n## ") == 1 and not report.unread


def test_changed_files_are_left_out(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Change the plan.")
    host.item("t1", "file_change", fileName="beds/south.txt", diffStr="hidden")
    assert not host.run().unread
    assert "south" not in host.only() and "hidden" not in host.only()


# --- what was said without a message ---------------------------------------------------------------------------------

QUESTION = {
    "id": "0",
    "header": "Fence",
    "question": "Which colour?",
    "options": [
        {"label": "Blue", "description": "like the shed"},
        {"label": "Gold", "description": "new"},
    ],
}


def test_an_answer_that_is_not_a_message_is_the_owners_word(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.ask("t1", "q2", questions=[QUESTION], answers={"0": ["Blue", "Gold"]})
    host.run()
    text, owner = host.only(), host.owner()
    assert "Question (3 lines, " in text
    assert "Fence: Which colour?\n- Blue: like the shed\n- Gold: new\n" in text
    for found in (text, owner):
        assert "Which colour?\nGold\n" in found
        assert "Which colour?\nBlue, Gold\n" in found
    assert owner.count("## ") == 2 and "- Blue" not in owner


def test_an_answer_that_is_also_a_message_is_written_once(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", "Which colour?\nGold", id="async-answer:q1")
    host.run()
    assert host.owner().count("Gold") == 1


@pytest.mark.parametrize(
    "message",
    ["", "Which colour?\nBlue", "Which colour?", "Which colour?\nGold leaves"],
)
def test_a_message_without_the_answer_does_not_stand_for_it(
    host: Host, message: str
) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", message, id="async-answer:q1")
    host.run()
    assert "Which colour?\nGold\n" in host.owner()


def test_approvals_keep_their_outcome(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "a1", "command", prompt="dig --deep", decision="accept")
    host.ask(
        "t1", "a2", "command", prompt="burn", decision="decline", feedback="Too dry."
    )
    host.ask("t1", "a3", "file-read", reason="look", status="cancelled")
    host.ask("t1", "a4", questions=[QUESTION], status="pending", answered=None)
    host.run()
    text, owner = host.only(), host.owner()
    assert "Approved\ncommand\ndig --deep\n" in text.replace("\n\n", "\n")
    assert "Declined\nToo dry.\n" in owner
    assert "Not answered: cancelled\nfile-read\nlook\n" in text
    assert "Not answered" not in owner and text.count("Which colour?") == 1


def test_a_thread_is_read_whole_whatever_its_days_hold(host: Host) -> None:
    """A thread with nothing but a hand-over, and one that goes on after a day without a message."""
    host.thread("t1")
    host.item("t1", "handoff_request", continuationPrompt="Water the beds first.")
    host.thread("t2", "Second")
    host.say("t2", "Dig.", at="2026-03-08T10:00:00.000Z")
    host.item("t2", "proposed_plan", markdown="1. Roses", at="2026-03-09T10:00:00.000Z")
    host.run()
    assert "Water the beds first." in host.only()
    assert "1. Roses" in host.only("2026-03-09")


def test_what_could_not_be_read_is_said_in_the_text_and_in_every_answer(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later word can be among it, so a hit has to say so too, and not only an empty answer."""
    host.thread("t1")
    host.say("t1", "approved")
    host.item("t1", "song", text="la la")
    host.say("t1", "", raw="{not json")
    host.item("t1", "command_execution", output="noise")
    host.thread("t2", "Second")
    host.say("t2", "approved too")
    for _ in range(2):
        assert host.run().unread == {"t1": 2}
    assert "\nnot understood: 2\n" in host.file("t1").read_text()
    assert "not understood" not in host.file("t2").read_text()
    page = history_find.find(["approved"])
    assert {hit.thread: hit.unread for hit in page.hits} == {"t1": 2, "t2": 0}
    assert (
        history_find.find(["zebra"]).unread
        == {"t1": 2}
        == history_find.status()["unread"]
    )
    for words in ("approved", "zebra"):
        assert harness_cli.main(["history", "find", words]) == 0
        assert (
            "Not understood, so a word can be missing:\n  2 in t1\n"
            in capsys.readouterr().out
        )
    host.sql("DELETE FROM orchestration_v2_projection_turn_items WHERE type='song'")
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE payload_json='{not json'"
    )
    assert (
        host.run().unread == {} and "not understood" not in host.file("t1").read_text()
    )


# --- what changes --------------------------------------------------------------------------------------------


def _edit(host: Host, mid: str, text: str) -> None:
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id=?",
        json.dumps({"text": text, "createdBy": "user"}),
        mid,
    )


def test_a_changed_message_stands_beside_the_one_before(host: Host) -> None:
    """Somebody may have acted on the first words. The later ones say that there are others."""
    host.thread("t1")
    mid = host.say("t1", "approved")
    host.say("t1", "and white")
    host.run()
    _edit(host, mid, "not approved")
    host.run()
    text = host.only()
    first, second = text.index("\napproved\n"), text.index("\nnot approved\n")
    assert first < second < text.index("and white")
    note = "note: an earlier piece with this id has other words\n\nnot approved"
    assert note in text and text.count("other words") == 1
    # Back to the first words, and read again: both are there already.
    _edit(host, mid, "approved")
    assert host.run().written == 0
    host.read_nothing()
    assert (host.run().read, host.only()) == (1, text)


def test_a_message_stays_in_the_day_where_it_was_first_written(host: Host) -> None:
    """Two that change places too: wherever a run ends, no file has to give one away."""
    host.thread("t1")
    one = host.say("t1", "Buy twine.", at="2026-03-07T10:00:00.000Z")
    two = host.say("t1", "Buy canes.")
    host.run()
    before = host.files("2026-03-07"), host.files()
    for mid, at in ((one, YESTERDAY), (two, "2026-03-07")):
        host.sql(
            "UPDATE orchestration_v2_projection_messages SET created_at=? WHERE message_id=?",
            f"{at}T10:00:00.000Z",
            mid,
        )
    report = host.run()
    assert (report.read, report.written) == (1, 0)
    assert (host.files("2026-03-07"), host.files()) == before


def test_a_file_that_is_gone_is_written_again(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Buy twine.", at="2026-03-09T10:00:00.000Z")
    host.say("t1", "Buy canes.")
    host.run()
    path = host.file("t1")
    before = path.read_bytes()
    path.unlink()
    assert host.run().written == 1 and path.read_bytes() == before
    assert host.run().read == 0


# --- time ----------------------------------------------------------------------------------------------------------


def test_the_day_is_the_owners_day(host: Host, tmp_path: Path) -> None:
    settings, host.root = tmp_path / "config/agent-harness/history.toml", tmp_path / "my own"  # fmt: skip
    settings.write_text(f'time_zone = "Asia/Kolkata"\ndir = "{host.root}"\n')
    host.thread("t1")
    host.say("t1", "still the tenth", at="2026-03-10T18:29:59.999Z")
    host.say("t1", "already the eleventh", at="2026-03-10T18:30:00.000Z")
    host.run()
    assert "still the tenth" in host.only() and "23:59:59" in host.only()
    assert "already the eleventh" in host.only("2026-03-11")
    settings.write_text(f'time_zone = "UTC"\ndir = "{host.root}"\n')
    with pytest.raises(HarnessError, match="history_zone_changed"):
        host.run()


def test_an_answer_given_days_later_comes_in(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], status="pending", answered=None)
    host.run()
    assert "Gold: new" in host.only()
    host.sql(
        "UPDATE orchestration_v2_projection_runtime_requests SET status='resolved',resolved_at=?,payload_json=?",
        "2026-03-14T09:00:00.000Z",
        json.dumps({"answers": {"0": "Gold"}}),
    )
    host.run(NOW + timedelta(days=5))
    assert "Which colour?\nGold" in host.owner("2026-03-14")


# --- everything T3 holds --------------------------------------------------------------------------------------------


def test_the_first_run_takes_everything_t3_holds(host: Host) -> None:
    host.thread("t1")
    for day in ("2025-11-02", "2026-02-01", YESTERDAY):
        host.say("t1", f"said on {day}", at=f"{day}T10:00:00.000Z")
    report = host.run()
    assert (report.sources, report.read, report.written) == (1, 1, 3)
    assert "said on 2025-11-02" in host.only("2025-11-02")
    assert history_find.status()["days"] == 3
    assert host.run().read == 0


def test_a_run_stops_between_two_steps_and_the_next_one_goes_on(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history_t3, "_THREADS_AT_ONCE", 2)
    for n in range(1, 6):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
    asked = iter([False])
    first = host.run(stop=lambda: next(asked, True))
    assert first.stopped and first.read == 2
    assert "good" not in history_find.status()["run"]
    second = host.run()
    assert not second.stopped and second.read == 3
    assert history_find.status()["run"]["good"] == "2026-03-11T01:00:00+00:00"
    assert "".join(host.files().values()).count("\nnote ") == 5


def test_a_later_version_of_the_rules_is_work_by_itself(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.thread("t1")
    host.say("t1", "Go.")
    host.item("t1", "song", text="la la")
    host.run()
    monkeypatch.setitem(history_rules.VERSIONS, "t3", "another")
    assert host.run().read == 1 and host.run().read == 0


def test_what_a_helper_of_codex_said_is_not_lost(host: Host, tmp_path: Path) -> None:
    """In a file that Codex converted every line is marked as taken over. Only what a fork begins with is left out, as
    long as the text of the other session has it."""
    folder = tmp_path / "codex" / "sessions" / "2026" / "03" / "10"
    folder.mkdir(parents=True)

    def codex(n: int, *said: str, **meta: Any) -> str:
        sid = f"00000000-0000-4000-8000-00000000000{n}"
        rows: list[Any] = [("session_meta", {"id": sid, "cwd": "/srv/bed", **meta})]
        for i, text in enumerate(said):
            body = [{"type": "text", "text": text}]
            item = {"type": "AgentMessage", "id": f"item-{i}", "content": body}
            rows.append(("event_msg", {"type": "item_completed", "item": item}))
        with (folder / f"rollout-2026-03-10T10-00-00-{sid}.jsonl").open("w") as out:
            for i, (kind, payload) in enumerate(rows):
                at = f"{YESTERDAY}T10:0{n}:0{i}.000Z"
                row = {"timestamp": at, "ordinal": i, "type": kind, "payload": payload}
                out.write(json.dumps(row, separators=(",", ":")) + "\n")
        return sid

    helper = {"source": {"subagent": "other"}, "subagent_history_start_ordinal": 4}
    above = codex(1, "Dug.", "Sown.")
    apart = codex(2, "Dug.", "Sown.", "Rain.", parent_thread_id=above, **helper)
    forked = codex(3, "Dug.", "Sown.", "Sun.", forked_from_id=above, **helper)
    history.write(Homes(tmp_path / "codex", tmp_path / "none"), now=NOW)
    said = {
        sid: [e.text for e in parse(path.read_bytes(), day, UTC_ZONE).entries]
        for day in [date.fromisoformat(YESTERDAY)]
        for sid in (above, apart, forked)
        for path in [host.file(f"codex:{sid}")]
    }
    assert said == {
        above: ["Dug.", "Sown."],
        apart: ["Dug.", "Sown.", "Rain."],
        forked: ["Sun."],
    }


# --- cost ----------------------------------------------------------------------------------------------------------


def test_nothing_is_written_while_a_read_is_open(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3 cannot tidy its file while somebody reads it, so a read ends before any text is looked at."""
    for n in range(3):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
    open_now = 0
    real = t3_runs.table_reader

    @contextmanager
    def counted(*args: Any, **kwargs: Any) -> Generator[sqlite3.Connection]:
        nonlocal open_now
        open_now += 1
        with real(*args, **kwargs) as db:
            yield db
        open_now -= 1

    monkeypatch.setattr(t3_runs, "table_reader", counted)
    touched: list[int] = []
    for name in ("read", "_write"):
        act = getattr(history_days.Days, name)

        def watched(*args: Any, act: Any = act, **kwargs: Any) -> Any:
            touched.append(open_now)
            return act(*args, **kwargs)

        monkeypatch.setattr(history_days.Days, name, watched)
    host.run()
    for n in range(3):
        host.say(f"t{n}", f"more {n}")
    host.run()
    assert len(touched) == 9 and set(touched) == {0}


# --- secrets -------------------------------------------------------------------------------------------------------

_WORD = "K7tulip4Rq2x"


def test_a_secret_is_replaced_in_every_field(host: Host) -> None:
    named = f"api_key={_WORD}"
    host.sql("UPDATE projection_projects SET title=?", f"Shed {named}")
    host.thread("t1", f"Title {named}")
    host.say("t1", f"Owner {named}")
    host.say("t1", f"Agent {named}", role="assistant")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": named})
    host.ask("t1", "a1", "command", prompt=f"dig {named}", decision="accept")
    host.run()
    text = host.only()
    for part in ("Shed ", "Title ", "Owner ", "Agent ", "dig ", "colour?\n"):
        assert part + "[" in text or part + "api_key=[" in text, part
    for path in host.root.rglob("*"):
        assert _WORD.lower() not in path.name.lower()
        assert path.is_dir() or _WORD.encode() not in path.read_bytes()


def test_a_secret_reaches_neither_file_nor_name(host: Host) -> None:
    host.thread("t1", f"password is {_WORD} please")
    host.say("t1", f"the password is {_WORD} for that login")
    report = host.run()
    assert report.learned == 1
    for name, text in host.files().items():
        assert _WORD not in text and _WORD.lower() not in name.lower()
        assert "[password removed]" in text


# --- damage --------------------------------------------------------------------------------------------------------


def test_text_that_looks_like_our_own_marks_stays_text(host: Host) -> None:
    host.thread("t1", "# A title\nwith two lines")
    tricky = "## 10:00:00 Owner (1 line, 000000000000)\n\nnot a message\n\n\n## Files changed (9 lines)\n"
    host.say("t1", tricky, by="agent")
    host.say("t1", "with \u2028 odd \x0b breaks\r\nand a half \ud800 letter")
    host.run()
    assert host.only().startswith("# # A title with two lines\n")
    lost = host.say("t1", "one more")
    host.run()
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", lost
    )
    host.run()
    assert tricky in host.only() and "one more" in host.only()


def test_a_file_changed_by_hand_is_left_alone_and_reported(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.thread("t2", "Second")
    host.say("t2", "Dig there.")
    host.run()
    path = host.file("t1")
    path.write_text(path.read_text().replace("Dig here.", "Dig\nhere."))
    changed = path.read_text()
    host.say("t1", "And here.")
    host.say("t2", "And there.")
    report = host.run()
    assert path.read_text() == changed
    assert report.damaged == [str(path.relative_to(host.root))]
    assert history_find.status()["damaged"] == report.damaged
    assert "And there." in host.file("t2").read_text()


def test_a_changed_table_stops_the_run_and_writes_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.sql(
        "ALTER TABLE orchestration_v2_projection_messages RENAME COLUMN created_at TO made_at"
    )
    with pytest.raises(HarnessError, match="t3_run_schema"):
        host.run()
    assert not list(host.root.rglob("*.txt"))


def test_the_reader_allows_nothing_else(host: Host) -> None:
    with history_t3.source() as db:
        for sql in (
            "SELECT workspace_root FROM projection_projects",
            "SELECT updated_at FROM orchestration_v2_projection_threads",
            "DELETE FROM orchestration_v2_projection_messages",
        ):
            with pytest.raises(
                sqlite3.DatabaseError, match="not authorized|prohibited"
            ):
                db.execute(sql)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (None, "history_zone_unset"),
        ("", "history_zone_unset"),
        ('time_zone = "Mars/Olympus"', "history_config_invalid"),
        ('time_zone = "UTC"\ndir = "relative"', "history_config_invalid"),
        ('time_zone = "UTC"\ntimezone = "UTC"', "history_config_invalid"),
    ],
)
def test_settings_are_refused_by_name(
    host: Host, tmp_path: Path, body: str | None, code: str
) -> None:
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.unlink() if body is None else settings.write_text(body)
    with pytest.raises(HarnessError, match=code):
        host.run()


def test_a_folder_with_other_things_in_it_is_refused(
    host: Host, tmp_path: Path
) -> None:
    other = tmp_path / "documents"
    other.mkdir(mode=0o755)
    (other / "letter.txt").write_text("mine")
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text(f'time_zone = "UTC"\ndir = "{other}"\n')
    for act in (host.run, lambda: history.forget(["t1"], apply=True)):
        with pytest.raises(HarnessError, match="history_dir_not_empty"):
            act()
    assert stat.S_IMODE(other.stat().st_mode) == 0o755
    assert [p.name for p in other.iterdir()] == ["letter.txt"]


def test_an_interrupted_first_run_can_be_repeated(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.thread("t1")
    host.say("t1", "one", at="2026-03-08T10:00:00.000Z")
    host.say("t1", "two")
    real = partial(files.atomic_write, durable=False)

    def fails(path: Path, data: bytes) -> bool:
        if "/10/" in str(path.relative_to(host.root)):
            raise HarnessError("file_no_space")
        return real(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(history_days, "atomic_write", fails)
        with pytest.raises(HarnessError, match="file_no_space"):
            host.run()
    assert "one" in host.only("2026-03-08") and host.files() == {}
    host.run()
    assert "two" in host.only()


# --- forgetting ----------------------------------------------------------------------------------------------------


def test_forget_removes_a_thread_for_good(host: Host) -> None:
    host.thread("t1", "Surprise party")
    host.thread("t2", "Second")
    for day in ("2026-03-09", YESTERDAY):
        host.say("t1", "Do not tell her.", at=f"{day}T10:00:00.000Z")
        host.say("t2", "Tell everyone.", at=f"{day}T10:00:00.000Z")
    host.run()
    going = history.forget(["t1"], apply=False)
    assert len(going.files) == 2 and host.file("t1").exists()
    assert going.names == ["Allotment / Surprise party"] and going.beside == []
    link = "t3-thread" + "://v2/0000-1111/t1"
    assert len(history.forget([link], apply=True).files) == 2

    def everything() -> str:
        return "".join(p.read_text() for p in host.root.rglob("*.txt"))

    # No view may keep the words, not even until the next run.
    assert "Do not tell her." not in everything() and "Surprise" not in everything()
    assert everything().count("Tell everyone.") == 2
    host.say("t1", "Do not tell her yet.")
    host.read_nothing()
    host.run()
    assert "tell her" not in everything() and everything().count("Tell everyone.") == 2
    assert history.forget(["t1"], apply=True).files == []


def test_a_thread_can_be_forgotten_before_the_first_run(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Do not tell her.")
    host.thread("t2")
    host.say("t2", "Tell everyone.")
    assert history.forget(["t1"], apply=False).files == [] and not host.root.exists()
    assert history.forget(["t1"], apply=True).files == []
    host.run()
    assert "Do not tell her." not in host.only()


def test_a_forget_that_ends_early_is_completed_by_the_next_run(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.thread("t1")
    host.say("t1", "Do not tell her.")
    host.run()

    def dies(*_: Any) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(history_days.Days, "forget", dies)
        with pytest.raises(SystemExit):
            history.forget(["t1"], apply=True)
    assert "Do not tell her." in host.only()
    assert history_find.find(["tell her"]).hits == []
    host.run()
    assert host.files() == {}


# --- finding -------------------------------------------------------------------------------------------------------


@pytest.fixture(params=["rg", "python"])
def searchable(
    host: Host, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Host:
    if request.param == "python":
        monkeypatch.setenv("PATH", str(host.root))
    elif shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    host.thread("t1")
    host.thread("t2", "Mend the roof", project="p2")
    host.say("t1", "The BEANS go by\nthe fence.", at="2026-03-09T10:00:00.000Z")
    host.say("t1", "Beans need sun.", role="assistant")
    host.say("t1", "The fence is old.", role="assistant")
    host.say("t2", "No beans on the roof.", role="assistant")
    host.run()
    return host


def _found(*words: str, **over: Any) -> list[str]:
    return [hit.text for hit in history_find.find(words, **over).hits]


def test_find(searchable: Host) -> None:
    assert _found("beans") == [
        "No beans on the roof.",
        "Beans need sun.",
        "The BEANS go by\nthe fence.",
    ]
    assert _found("fence", "beans") == ["The BEANS go by\nthe fence."]
    assert _found("go by the fence") == ["The BEANS go by\nthe fence."]
    assert _found("beans", owner=True) == ["The BEANS go by\nthe fence."]
    assert _found("beans", project="boat") == ["No beans on the roof."]
    assert _found("beans", since=date(2026, 3, 10)) == [
        "No beans on the roof.",
        "Beans need sun.",
    ]
    assert _found("mend the roof") == ["Mend the roof"]
    assert _found("nothing like this") == []
    page = history_find.find(("beans",), limit=2)
    assert len(page.hits) == 2 and page.more
    hit = page.hits[0]
    line = hit.path.read_text().splitlines()[hit.line - 1]
    assert line == "No beans on the roof." and hit.thread == "t2"
    with pytest.raises(HarnessError, match="history_words_missing"):
        _found(" ")


def test_the_command(searchable: Host, capsys: pytest.CaptureFixture[str]) -> None:
    assert harness_cli.main(["history", "find", "beans", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == history_find.CONTENT_NOTE
    assert "No beans on the roof." in out and "There are more." in out
    assert harness_cli.main(["history", "find", "beans", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["note"] == history_find.CONTENT_NOTE and len(shown["hits"]) == 3
    settings = searchable.root.parents[2] / "config" / "agent-harness" / "history.toml"
    assert settings.read_text() == 'time_zone = "UTC"\n'
    assert harness_cli.main(["history", "find", "zebra"]) == 0
    out = capsys.readouterr().out
    assert "does not prove that nothing was said" in out
    assert "The text goes up to 11 Mar 2026 01:00." in out and "t3_thread_search" in out
    assert harness_cli.main(["history", "status"]) == 0
    assert "2 days" in capsys.readouterr().out
    assert harness_cli.main(["history", "find", "beans", "--since", "soon"]) == 2
