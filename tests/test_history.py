"""The daily text of what was said, from a made-up T3 file. Every name and message here is invented."""

import hashlib
import json
import re
import shutil
import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    files,
    history,
    history_rules,
    history_store,
    history_t3,
    t3_runs,
)
from harness_core.errors import HarnessError

NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
YESTERDAY = "2026-03-10"


class Host:
    """A T3 file that a test can change between two runs."""

    def __init__(self, path: Path, root: Path) -> None:
        self.path, self.root = path, root
        self.count = 0

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.path)) as db:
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

    def listed(self, tid: str, day: str = YESTERDAY) -> dict[str, Any]:
        for path in (self.root / "lists").rglob("*.json"):
            found = json.loads(path.read_text())
            if found["thread"] == tid:
                return found["days"][day]
        raise KeyError(tid)

    def run(self, now: datetime = NOW, **over: Any) -> history.Report:
        return history.write(now=now, **over)

    def files(self, day: str = YESTERDAY) -> dict[str, str]:
        folder = self.root.joinpath(*day.split("-"))
        if not folder.is_dir():
            return {}
        return {p.name: p.read_text() for p in sorted(folder.iterdir())}

    def only(self, day: str = YESTERDAY) -> str:
        found = [v for k, v in self.files(day).items() if k != history.OWNER_FILE]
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
    monkeypatch.setattr(history_store, "atomic_write", quick)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(t3_tables)
        db.execute("INSERT INTO projection_projects VALUES('p1','Allotment','/x')")
        db.execute("INSERT INTO projection_projects VALUES('p2','Boat shed','/y')")
        db.commit()
    return Host(path, tmp_path / "state" / "agent-harness" / "history")


# --- one file per thread and day -----------------------------------------------------------------------------------


def test_a_day_becomes_one_file_per_thread(host: Host) -> None:
    host.thread("t1", parent="t0")
    host.say("t1", "Where do the beans go?", at=f"{YESTERDAY}T09:05:01.000Z")
    host.say("t1", "By the fence.\nThey need sun.", role="assistant")
    host.thread("t2", "Mend the roof", project="p2")
    host.say("t2", "Start with the ridge.", role="assistant")
    report = host.run()
    names = [n for n in host.files() if n != history.OWNER_FILE]
    assert len(names) == 2 and report.pieces == 3 and report.written == 3
    assert names[0].startswith("0905-allotment-plan-the-garden-")
    text = host.files()[names[0]]
    assert text.startswith("# Plan the garden\nproject: Allotment\nthread: t1\n")
    assert "parent: t0\nagent: local/alpha-1\nday: 2026-03-10 UTC\n" in text
    assert "## 09:05:01 Owner (1 line, " in text
    assert "By the fence.\nThey need sun.\n" in text and " Agent (2 lines, " in text
    for path in host.root.rglob("*"):
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path


def _everything(root: Path) -> dict[Path, tuple[int, int]]:
    """Every file but the record of the runs, by what a replacement changes even if the bytes stay."""
    return {
        p: ((info := p.stat()).st_ino, info.st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file() and not p.name.startswith((".", "state.json"))
    }


def test_the_second_run_changes_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Water at dusk.")
    host.run()
    before = _everything(host.root)
    for since in (None, date(2026, 1, 1)):
        report = host.run(since=since)
        assert (report.written, report.gone, report.whole) == (0, 0, True)
        assert _everything(host.root) == before
    assert report.read == 1 and host.run().read == 0


def test_a_new_title_does_not_make_a_second_file(host: Host) -> None:
    host.thread("t1", "New thread")
    host.say("t1", "Order seeds.")
    host.run()
    names = list(host.files())
    host.sql("UPDATE orchestration_v2_projection_threads SET title='Seeds for spring'")
    host.run()
    # A project's new title is in no thread's log.
    host.sql("UPDATE projection_projects SET title='Kitchen garden'")
    host.run()
    assert list(host.files()) == names
    assert host.only().startswith("# Seeds for spring\nproject: Kitchen garden\n")
    assert "Kitchen garden / Seeds for spring" in host.files()[history.OWNER_FILE]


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
    first = host.run()
    before = host.files()
    assert first.pieces == 13_200 and len(before) == 121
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
    second = host.run()
    assert host.files() == before
    assert second.ok and (second.written, second.gone) == (0, 40 * 55)


def test_a_thread_that_t3_clears_keeps_its_text_and_is_no_work(host: Host) -> None:
    """One day this text is all that is left of a thread."""
    for tid in ("t1", "t2", "t3"):
        host.thread(tid, f"Bed {tid}")
        host.say(tid, f"Dig {tid}.", at="2026-02-01T10:00:00.000Z")
        host.item(tid, "file_change", fileName=f"{tid}.txt")
    host.run()
    before = host.files() | host.files("2026-02-01")
    # The thread stays without its words, is marked as deleted, or is taken out of the file.
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE thread_id IN ('t1','t2')"
    )
    host.sql(
        "UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='t2'"
    )
    for table in ("messages", "turn_items", "threads"):
        host.sql(
            f"DELETE FROM orchestration_v2_projection_{table} WHERE thread_id='t3'"
        )
    first = host.run()
    assert first.ok and first.written == 0 and first.gone == 1
    kept = _everything(host.root)
    for since in (None, date(2026, 1, 1), None):
        report = host.run(NOW + timedelta(days=1), since=since)
        assert report.ok and (report.written, report.gone) == (0, 0)
        assert _everything(host.root) == kept
    assert host.files() | host.files("2026-02-01") == before
    assert history.status()["behind"] == 0 and history.status()["gone"] == 2
    assert host.listed("t1", "2026-02-01")["entries"][0]["gone"] is True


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
    for name in host.files():
        text = host.files()[name]
        assert [
            text.index(w) for w in ("Buy twine.", "Buy canes.", "Buy netting.")
        ] == sorted(text.index(w) for w in ("Buy twine.", "Buy canes.", "Buy netting."))
    assert report.gone == 1
    assert host.run().written == 0


# --- whose words ---------------------------------------------------------------------------------------------------


def test_owner_file_holds_only_what_a_person_typed(host: Host) -> None:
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
    owner = host.files()[history.OWNER_FILE]
    assert owner.count("\n## ") == 3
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
    assert report.pieces == 1


def test_changed_files_are_named_once(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Change the plan.")
    host.item("t1", "file_change", fileName="beds/south.txt", diffStr="hidden")
    host.item(
        "t1",
        "file_change",
        fileName="2 files",
        changes=[{"path": "beds/north.txt"}, {"path": "beds/south.txt"}],
    )
    host.run()
    assert host.only().endswith(
        "## Files changed (2 lines)\n\nbeds/north.txt\nbeds/south.txt\n"
    )
    host.sql("DELETE FROM orchestration_v2_projection_turn_items")
    assert host.run().written == 0
    assert "hidden" not in host.only()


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
    text, owner = host.only(), host.files()[history.OWNER_FILE]
    assert "Question (3 lines, " in text
    assert "Fence: Which colour?\n- Blue: like the shed\n- Gold: new\n" in text
    for found in (text, owner):
        assert "Which colour?\nGold\n" in found
        assert "Which colour?\nBlue, Gold\n" in found
    assert owner.count("\n## ") == 2 and "- Blue" not in owner
    assert [e["kind"] for e in host.listed("t1")["entries"]] == [
        "question",
        "question",
        "answer",
        "answer",
    ]


def test_an_answer_that_is_also_a_message_is_written_once(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", "Which colour?\nGold", id="async-answer:q1")
    host.run()
    assert host.files()[history.OWNER_FILE].count("Gold") == 1
    assert host.listed("t1")["left_out"] == {"same as a message": 1}


@pytest.mark.parametrize("message", ["", "Which colour?\nBlue", "Which colour?"])
def test_a_message_without_the_answer_does_not_stand_for_it(
    host: Host, message: str
) -> None:
    host.thread("t1")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", message, id="async-answer:q1")
    host.run()
    assert "Which colour?\nGold" in host.files()[history.OWNER_FILE]


def test_an_answer_in_a_subagent_thread_says_what_is_not_known(host: Host) -> None:
    host.thread("t1", parent="t0")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", "Which colour?\nBlue", id="async-answer:q2")
    host.say("t1", "typed here by a person")
    host.run()
    owner = host.files()[history.OWNER_FILE]
    assert owner.count("note: answered in a subagent thread") == 2
    assert owner.count("\n## ") == 3


def test_approvals_keep_their_outcome(host: Host) -> None:
    host.thread("t1")
    host.ask("t1", "a1", "command", prompt="dig --deep", decision="accept")
    host.ask(
        "t1", "a2", "command", prompt="burn", decision="decline", feedback="Too dry."
    )
    host.ask("t1", "a3", "file-read", reason="look", status="cancelled")
    host.ask("t1", "a4", questions=[QUESTION], status="pending", answered=None)
    host.run()
    text, owner = host.only(), host.files()[history.OWNER_FILE]
    assert "Approved\ncommand\ndig --deep\n" in text.replace("\n\n", "\n")
    assert "Declined\nToo dry.\n" in owner
    assert "Not answered: cancelled\nfile-read\nlook\n" in text
    assert "Not answered" not in owner and text.count("Which colour?") == 1


def test_reports_plans_and_requests_without_a_message(host: Host) -> None:
    host.thread("t1")
    host.thread("t2", "Helper", parent="t1")
    host.say("t1", "Go.")
    host.say("t2", "The soil is fine.", role="assistant")
    for n, (title, result) in enumerate(
        {"Soil": "The soil is fine.", "Water": "Stopped early.", "Air": None}.items()
    ):
        host.sql(
            "INSERT INTO orchestration_v2_projection_subagents VALUES(?,'t1',?,?,'t2')",
            f"s{n}",
            f"{YESTERDAY}T13:00:00.000Z",
            json.dumps({"title": title, "result": result}),
        )
    host.item("t1", "proposed_plan", markdown="1. Dig\n2. Rest", streaming=False)
    host.item(
        "t1",
        "secret_request",
        label="Gate key",
        reason="to open",
        secretStatus="provided",
    )
    host.run()
    text = next(v for k, v in host.files().items() if "plan-the-garden" in k)
    assert "Report (2 lines, " in text and "Water\nStopped early.\n" in text
    assert "The soil is fine." not in text and "Plan (2 lines, " in text
    assert "secret request\nGate key\nto open\nprovided\n" in text
    assert host.listed("t1")["left_out"] == {"empty": 1, "same as a message": 1}


def test_a_changed_file_is_named_on_the_day_of_the_change(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Go.")
    host.item("t1", "file_change", fileName="old.txt", at="2026-01-05T10:00:00.000Z")
    host.item("t1", "file_change", fileName="new.txt")
    host.run()
    assert host.only().endswith("## Files changed (1 line)\n\nnew.txt\n")
    # On that day nothing was said, and the change still has a place.
    assert host.only("2026-01-05").endswith("## Files changed (1 line)\n\nold.txt\n")
    host.item("t1", "file_change", fileName="newer.txt")
    host.run()
    assert host.only().endswith("## Files changed (2 lines)\n\nnew.txt\nnewer.txt\n")


def test_a_thread_is_read_whole_whatever_its_days_hold(host: Host) -> None:
    """A thread with nothing but a hand-over, and one that goes on after a day without a message."""
    host.thread("t1")
    host.item("t1", "handoff_request", continuationPrompt="Water the beds first.")
    host.thread("t2", "Second")
    host.say("t2", "Dig.", at="2026-03-08T10:00:00.000Z")
    host.item("t2", "proposed_plan", markdown="1. Roses", at="2026-03-09T10:00:00.000Z")
    assert host.run().ok
    assert "Water the beds first." in host.only()
    assert "1. Roses" in host.only("2026-03-09")


def test_the_first_run_reads_its_older_days_whole(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Go.", at="2026-03-06T10:00:00.000Z")
    host.item("t1", "file_change", fileName="a.txt", at="2026-03-06T11:00:00.000Z")
    host.item("t1", "song", at="2026-03-06T11:00:00.000Z")
    for _ in range(2):
        # It is said until a version knows the kind.
        assert host.run().unknown == {"song": 1}
    assert host.only("2026-03-06").endswith("## Files changed (1 line)\n\na.txt\n")


def test_a_kind_nobody_knows_is_reported(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Go.")
    host.item("t1", "song", text="la la")
    host.item("t1", "command_execution", output="noise")
    report = host.run()
    assert report.unknown == {"song": 1} and not report.ok
    assert "Go." in host.only()


# --- the list ------------------------------------------------------------------------------------------------------


def _digests(text: str) -> list[str]:
    """Read the pieces back from the file alone, as an independent check would."""
    out: list[str] = []
    lines = text.split("\n")
    for n, line in enumerate(lines):
        if m := re.fullmatch(r"## \S+ \w+ \((\d+) lines?, [0-9a-f]{12}\)", line):
            start = lines.index("", n) + 1
            piece = "\n".join(lines[start : start + int(m[1])])
            out.append(hashlib.sha256(piece.encode()).hexdigest())
    return out


def test_the_list_names_every_piece_and_matches_the_text(host: Host) -> None:
    host.thread("t1")
    first = host.say("t1", "Blue", role="assistant", at=f"{YESTERDAY}T08:00:00.125Z")
    host.say("t1", f"the password is {_WORD}")
    host.say("t1", "aside", id="m%3Athinking%3A1", role="assistant")
    host.say("t1", " ")
    host.run()
    listed = host.listed("t1")
    (path,) = (host.root / "lists").rglob("*.json")
    assert json.loads(path.read_text())["rules"] == history_rules.VERSION
    assert listed["left_out"] == {"empty": 1, "reasoning": 1}
    assert listed["entries"][0] == {
        "key": hashlib.sha256(first.encode()).hexdigest()[:12],
        "id": first,
        "kind": "message",
        "who": "Agent",
        "at": f"{YESTERDAY}T08:00:00.125+00:00",
        "digest": hashlib.sha256(b"Blue").hexdigest(),
    }
    assert [e["digest"] for e in listed["entries"]] == _digests(host.only())


def test_an_edit_of_the_same_length_reaches_text_and_list(host: Host) -> None:
    """A final answer replaces a draft under the same id: same count, same number of bytes."""
    host.thread("t1")
    mid = host.say("t1", "blue", role="assistant")
    host.run()
    before = host.listed("t1")
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json=replace(payload_json,'blue','gold') WHERE message_id=?",
        mid,
    )
    host.run()
    assert "gold" in host.only() and "blue" not in host.only()
    after = host.listed("t1")
    assert len(after["entries"]) == len(before["entries"]) == 1
    assert after["entries"][0]["digest"] != before["entries"][0]["digest"]


def test_the_list_remembers_what_t3_no_longer_has(host: Host) -> None:
    host.thread("t1")
    lost = host.say("t1", "Buy twine.")
    host.say("t1", "Buy canes.")
    host.run()
    before = host.listed("t1")
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", lost
    )
    assert host.run().gone == 1
    after = host.listed("t1")
    first, second = before["entries"]
    assert after["entries"] == [{**first, "gone": True}, second]
    # Said once. The next nights stay quiet.
    assert host.run().gone == 0


def test_a_kept_piece_changed_by_hand_is_noticed(host: Host) -> None:
    host.thread("t1")
    lost = host.say("t1", "Buy twine.")
    host.say("t1", "Buy canes.")
    host.run()
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", lost
    )
    path = next(p for p in host.root.rglob("*plan-the-garden*.md"))
    path.write_text(path.read_text().replace("Buy twine.", "Buy silver"))
    report = host.run()
    assert report.unreadable == [path] and "Buy silver" in path.read_text()
    path.write_text(path.read_text().replace("Buy silver", "Buy twine."))
    assert host.run().ok


def test_a_text_removed_by_hand_is_written_again_or_missed_aloud(host: Host) -> None:
    host.thread("t1")
    lost = host.say("t1", "Buy twine.")
    host.say("t1", "Buy canes.")
    host.run()
    path = next(p for p in host.root.rglob("*plan-the-garden*.md"))
    before = path.read_bytes()
    path.unlink()
    assert host.run().ok and path.read_bytes() == before
    path.unlink()
    host.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", lost
    )
    listed = host.listed("t1")
    report = host.run()
    assert report.unreadable == [path] and not path.exists()
    assert host.listed("t1") == listed


def test_a_broken_list_is_reported_and_left_alone(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Buy twine.")
    host.run()
    path = next((host.root / "lists").rglob("*.json"))
    path.write_text("{")
    assert host.run(check=1).unreadable == [path]
    host.say("t1", "Buy canes.")
    for _ in range(2):
        report = host.run()
        assert report.unreadable == [path] and path.read_text() == "{"
        assert report.behind == 0 and not report.ok


# --- time ----------------------------------------------------------------------------------------------------------


def test_the_day_is_the_owners_day(host: Host, tmp_path: Path) -> None:
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text('time_zone = "Asia/Kolkata"\n')
    host.thread("t1")
    host.say("t1", "still the tenth", at="2026-03-10T18:29:59.999Z")
    host.say("t1", "already the eleventh", at="2026-03-10T18:30:00.000Z")
    host.run()
    assert "still the tenth" in host.only() and "23:59:59" in host.only()
    assert "already the eleventh" in host.only("2026-03-11")
    settings.write_text('time_zone = "UTC"\n')
    with pytest.raises(HarnessError, match="history_zone_changed"):
        host.run()


def test_a_message_at_work_is_written_as_it_is_and_replaced_when_done(
    host: Host,
) -> None:
    host.thread("t1", updated_at="2026-01-01T00:00:00.000Z")
    host.say("t1", "first")
    late = host.say("t1", "half a sent", streaming=1)
    report = host.run()
    assert report.unfinished == 1 and report.ok
    note = "note: still being written when this was read"
    assert note in host.only() and "half a sent" in host.only()
    # However long it takes, and even if the words stay the same.
    assert host.run(NOW + timedelta(days=40)).unfinished == 1
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET streaming=0 WHERE message_id=?",
        late,
    )
    assert host.run(NOW + timedelta(days=50)).unfinished == 0
    assert note not in host.only() and "half a sent" in host.only()
    assert note not in host.files()[history.OWNER_FILE]
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id=?",
        json.dumps({"text": "a whole sentence", "createdBy": "user"}),
        late,
    )
    host.run(NOW + timedelta(days=60))
    assert "a whole sentence" in host.only() and "half a sent" not in host.only()


def test_a_row_changed_days_later_is_taken_again(host: Host) -> None:
    host.thread("t1")
    mid = host.say("t1", "draft", role="assistant")
    host.ask("t1", "q1", questions=[QUESTION], status="pending", answered=None)
    host.run()
    assert "Gold: new" in host.only() and "answer" not in str(host.listed("t1"))
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id=?",
        json.dumps({"text": "final"}),
        mid,
    )
    host.sql(
        "UPDATE orchestration_v2_projection_runtime_requests SET status='resolved',resolved_at=?,payload_json=?",
        "2026-03-14T09:00:00.000Z",
        json.dumps({"answers": {"0": "Gold"}}),
    )
    report = host.run(NOW + timedelta(days=5))
    assert "final" in host.only() and "draft" not in host.only()
    assert "Which colour?\nGold" in host.files("2026-03-14")[history.OWNER_FILE]
    assert report.gone == 0


# --- everything T3 holds --------------------------------------------------------------------------------------------


def test_the_first_run_takes_everything_t3_holds(host: Host) -> None:
    host.thread("t1")
    for day in ("2025-11-02", "2026-02-01", YESTERDAY):
        host.say("t1", f"said on {day}", at=f"{day}T10:00:00.000Z")
    host.item("t1", "file_change", fileName="a.txt", at="2025-11-02T11:00:00.000Z")
    assert history.status()["behind"] == 1
    report = host.run()
    assert report.ok and (report.sources, report.read, report.pieces) == (1, 1, 3)
    assert "said on 2025-11-02" in host.only("2025-11-02")
    assert host.only("2025-11-02").endswith("## Files changed (1 line)\n\na.txt\n")
    assert history.status()["behind"] == 0 and history.status()["days"] == 3
    assert host.run().read == 0


def test_old_messages_that_arrive_late_are_found(host: Host) -> None:
    """T3 can take over an old session from another program. Its messages keep their old times."""
    host.thread("t1")
    host.say("t1", "known", at="2026-01-05T10:00:00.000Z")
    host.say("t1", "aside", id="m%3Athinking%3A1", at="2026-01-06T10:00:00.000Z")
    host.run()
    host.thread("t2", "Taken over")
    host.say("t2", "from last year", at="2025-12-30T10:00:00.000Z")
    host.say("t1", "one more", at="2026-01-05T11:00:00.000Z")
    host.ask(
        "t1",
        "q1",
        at="2026-01-07T09:00:00.000Z",
        answered="2026-01-08T09:00:00.000Z",
        questions=[QUESTION],
        answers={"0": "Gold"},
    )
    assert history.status()["behind"] == 2
    assert host.run().read == 2
    assert "from last year" in host.only("2025-12-30")
    assert "one more" in host.only("2026-01-05") and "known" in host.only("2026-01-05")
    assert "Gold" in host.only("2026-01-08")
    assert host.run().read == 0


def test_what_t3_deleted_or_the_owner_forgot_is_not_missing(host: Host) -> None:
    for tid in ("t1", "t2", "t3"):
        host.thread(tid)
        host.say(tid, "old", at="2026-01-05T10:00:00.000Z")
    host.sql(
        "UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='t1'"
    )
    host.run()
    history.forget("t2", apply=True)
    host.sql("DELETE FROM orchestration_v2_projection_messages WHERE thread_id='t3'")
    report = host.run()
    assert report.ok and report.gone == 1 and history.status()["behind"] == 0


def test_a_run_stops_between_two_steps_and_the_next_one_goes_on(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history_t3, "_THREADS_AT_ONCE", 2)
    for n in range(1, 6):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
    asked = iter([False, True])
    first = host.run(stop=lambda: next(asked))
    assert first.stopped and not first.whole and (first.read, first.left) == (2, 3)
    assert first.behind == history.status()["behind"] == 3
    second = host.run()
    assert second.whole and second.read == 3
    assert "".join(host.files().values()).count("\nnote ") == 10


def test_a_change_without_a_new_revision_is_found_by_the_counter_proof(
    host: Host,
) -> None:
    """If T3 ever changed a message without an entry in its log, all else here would rest on nothing."""
    for n in range(3):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"long ago {n}", at="2026-02-02T10:00:00.000Z")
    host.run()
    host.sql("DROP TRIGGER log_messages_UPDATE")
    change = "UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE thread_id=?"
    host.sql(change, json.dumps({"text": "corrected"}), "t1")
    assert host.run(check=10**9).ok and "corrected" not in str(host.files("2026-02-02"))
    report = host.run(check=1)
    assert report.wrong == ["t3:t1"] and report.checked == 3 and not report.ok
    assert "corrected" in str(host.files("2026-02-02"))
    assert host.run(check=1).ok
    # On request every source is read again whose text reaches a day.
    host.sql(change, json.dumps({"text": "once more"}), "t2")
    assert host.run(since=date(2026, 2, 3)).read == 0
    assert host.run(since=date(2026, 2, 1)).read == 3
    assert "once more" in str(host.files("2026-02-02"))
    with pytest.raises(HarnessError, match="history_since_invalid"):
        host.run(since=date(2026, 3, 12))


def test_each_source_has_its_turn_in_the_counter_proof(host: Host) -> None:
    for n in range(20):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
    host.run(check=4)
    checked = [host.run(check=4).checked for _ in range(4)]
    assert sum(checked) == 20 and max(checked) < 20


def test_the_counter_proof_sees_a_text_changed_or_an_owners_part_lost(
    host: Host,
) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.run()
    owner = next(host.root.rglob(history.OWNER_FILE))
    before = owner.read_bytes()
    owner.unlink()
    assert host.run(check=1).wrong == ["t3:t1"]
    owner.write_bytes(before)
    path = next(p for p in host.root.rglob("*plan-the-garden*.md"))
    path.write_text(path.read_text().replace("Dig here.", "Dig there"))
    assert host.run(check=1).wrong == ["t3:t1"]


def test_a_restored_store_is_another_revision(host: Host) -> None:
    """The log can go back, and it can come to the same number with something else."""
    host.thread("t1")
    host.say("t1", "Dig here.", id="m1")
    host.run()
    log = "orchestration_events"
    top = "(SELECT max(sequence) FROM orchestration_events)"
    host.sql(f"UPDATE {log} SET event_id='another' WHERE sequence={top}")
    host.sql("DROP TRIGGER log_messages_UPDATE")
    change = "UPDATE orchestration_v2_projection_messages SET payload_json=?"
    host.sql(change, json.dumps({"text": "Dig there.", "createdBy": "user"}))
    assert host.run().read == 1 and "Dig there." in host.only()
    host.sql(f"DELETE FROM {log} WHERE sequence={top}")
    host.sql(change, json.dumps({"text": "Dig nowhere.", "createdBy": "user"}))
    assert host.run().read == 1 and "Dig nowhere." in host.only()


def test_a_later_version_of_the_rules_is_work_by_itself(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.thread("t1")
    host.say("t1", "Go.")
    host.item("t1", "song", text="la la")
    host.run()
    monkeypatch.setattr(history_rules, "VERSION", "another")
    assert host.run().read == 1 and host.run().read == 0


# --- cost ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("threads", [1, 1000])
def test_statements_do_not_grow_with_threads(
    host: Host, threads: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(host.path)) as db:
        db.executemany(
            "INSERT INTO orchestration_v2_projection_threads VALUES(?,'p1','Bed',NULL,NULL,'{}')",
            ((f"t{n}",) for n in range(threads)),
        )
        db.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,'r','assistant',0,?,NULL,?)",
            (
                (
                    f"m{n}",
                    f"t{n}",
                    f"{YESTERDAY}T10:00:00.000Z",
                    json.dumps({"text": f"note {n}"}),
                )
                for n in range(threads)
            ),
        )
        db.commit()
    seen: list[str] = []
    real = t3_runs.table_reader

    def traced(*args: Any, **kwargs: Any) -> Any:
        from contextlib import contextmanager

        @contextmanager
        def wrapped() -> Any:
            with real(*args, **kwargs) as db:
                db.set_trace_callback(seen.append)
                yield db

        return wrapped()

    monkeypatch.setattr(t3_runs, "table_reader", traced)
    report = host.run(check=10**9)
    assert report.pieces == threads
    # Which threads there are, then per 500 their revisions and sizes, and seven statements for each group of a hundred.
    groups = 1 if threads == 1 else 10
    assert len(seen) == 1 + 2 * (1 if threads == 1 else 2) + 7 * groups
    seen.clear()
    assert host.run(check=10**9).read == 0
    assert len(seen) == 1 + (1 if threads == 1 else 2)
    # One changed thread among many costs what it costs alone.
    host.say("t0", "one more")
    seen.clear()
    assert host.run(check=10**9).read == 1
    assert len(seen) == 1 + (1 if threads == 1 else 2) + 1 + 7


def test_nothing_is_written_while_a_read_is_open(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3 cannot tidy its file while somebody reads it, so a read ends before lists or texts are looked at."""
    for n in range(3):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
        host.item(f"t{n}", "file_change", fileName="a.txt")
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
    for name in ("read_state", "atomic_write"):
        act = getattr(history_store, name)

        def watched(*args: Any, act: Any = act, **kwargs: Any) -> Any:
            touched.append(open_now)
            return act(*args, **kwargs)

        monkeypatch.setattr(history_store, name, watched)
    assert host.run(check=1).ok
    assert len(touched) > 10 and set(touched) == {0}


# --- secrets -------------------------------------------------------------------------------------------------------

_WORD = "K7tulip4Rq2x"


def test_a_secret_is_replaced_in_every_field(host: Host) -> None:
    named = f"api_key={_WORD}"
    host.sql("UPDATE projection_projects SET title=?", f"Shed {named}")
    host.thread("t1", f"Title {named}")
    host.say("t1", f"Owner {named}")
    host.say("t1", f"Agent {named}", role="assistant")
    host.item("t1", "file_change", fileName=f"beds/{named}/south.txt")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": named})
    host.ask("t1", "a1", "command", prompt=f"dig {named}", decision="accept")
    host.run()
    text = host.only()
    for part in ("Shed ", "Title ", "Owner ", "Agent ", "beds/", "dig ", "colour?\n"):
        assert part + "[" in text or part + "api_key=[" in text, part
    for path in host.root.rglob("*"):
        assert _WORD.lower() not in path.name.lower()
        assert path.is_dir() or _WORD not in path.read_text()


def test_a_secret_reaches_neither_file_nor_name(host: Host) -> None:
    host.thread("t1", f"password is {_WORD} please")
    host.say("t1", f"the password is {_WORD} for that login")
    report = host.run()
    assert report.secrets == {"password": 2}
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
    report = host.run()
    assert (report.written, report.gone) == (0, 1)
    assert tricky in host.only()


def test_a_file_changed_by_hand_is_left_alone_and_reported(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.thread("t2", "Second")
    host.say("t2", "Dig there.")
    host.run()
    path = next(p for p in host.root.rglob("*plan-the-garden*"))
    path.write_text(path.read_text().replace("Dig here.", "Dig\nhere."))
    changed = path.read_text()
    host.say("t1", "And here.")
    host.say("t2", "And there.")
    report = host.run()
    assert path.read_text() == changed
    assert report.unreadable == [path] and not report.ok
    assert "And there." in next(host.root.rglob("*second*")).read_text()


def test_a_changed_table_stops_the_run_and_writes_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.sql(
        "ALTER TABLE orchestration_v2_projection_messages RENAME COLUMN created_at TO made_at"
    )
    with pytest.raises(HarnessError, match="t3_run_schema"):
        host.run()
    assert not list(host.root.rglob("*.md"))


def test_one_broken_row_is_counted_and_stops_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "", raw="{not json")
    host.say("t1", "Dig here.")
    report = host.run()
    assert report.broken_rows == 1 and not report.ok
    assert "Dig here." in host.only()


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


def test_another_folder(host: Host, tmp_path: Path) -> None:
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text(f'time_zone = "UTC"\ndir = "{tmp_path}/kept"\n')
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.run()
    assert len(list((tmp_path / "kept").rglob("*.md"))) == 2
    assert not host.root.exists()


def test_a_folder_with_other_things_in_it_is_refused(
    host: Host, tmp_path: Path
) -> None:
    other = tmp_path / "documents"
    other.mkdir(mode=0o755)
    (other / "letter.txt").write_text("mine")
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text(f'time_zone = "UTC"\ndir = "{other}"\n')
    for act in (host.run, lambda: history.forget("t1", apply=True)):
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
        if "/10/" in str(path):
            raise HarnessError("file_no_space")
        return real(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(history_store, "atomic_write", fails)
        with pytest.raises(HarnessError, match="file_no_space"):
            host.run()
    assert "one" in host.only("2026-03-08") and not host.files()
    assert host.run().ok and "two" in host.only()


# --- forgetting ----------------------------------------------------------------------------------------------------


def test_forget_removes_a_thread_for_good(host: Host) -> None:
    host.thread("t1", "Surprise party")
    host.thread("t2", "Second")
    for day in ("2026-03-09", YESTERDAY):
        host.say("t1", "Do not tell her.", at=f"{day}T10:00:00.000Z")
        host.say("t2", "Tell everyone.", at=f"{day}T10:00:00.000Z")
    host.run()
    assert len(history.forget("t1", apply=False)) == 3
    assert len(list(host.root.rglob("*surprise-party*"))) == 2
    link = "t3-thread" + "://v2/0000-1111/t1"
    assert len(history.forget(link, apply=True)) == 3
    host.run()
    everything = "".join(p.read_text() for p in host.root.rglob("*.md"))
    assert "Do not tell her." not in everything
    assert everything.count("Tell everyone.") == 4
    assert len(list((host.root / "lists").rglob("*.json"))) == 1
    assert history.forget("t1", apply=True) == []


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
    return [hit.text for hit in history.find(words, **over).hits]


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
    page = history.find(("beans",), limit=2)
    assert len(page.hits) == 2 and page.more
    hit = page.hits[0]
    line = hit.path.read_text().splitlines()[hit.line - 1]
    assert line == "No beans on the roof." and hit.thread == "t2"
    with pytest.raises(HarnessError, match="history_words_missing"):
        _found(" ")


_LETTERS = [
    # What was said, how somebody looks for it, and what is another word.
    ("Über die Straße.", ["Straße", "STRAßE", "strasse", "STRASSE", "ÜBER"], "Strase"),
    ("Water İstanbul now.", ["İstanbul", "i̇stanbul"], "Istambul"),
    ("Meet at the Cafe\u0301.", ["Café", "CAFÉ", "cafe\u0301"], "Cafè"),
    ("Meet at the Café.", ["Cafe\u0301", "at the café"], "Cafés"),
    ("The oﬃce in the ﬁrst bed.", ["office", "FIRST BED", "oﬃce"], "offices"),
    ("फूलों को पानी दो।", ["पानी", "को पानी"], "पानीं"),
    ("Сад у ДОМА.", ["дома", "Сад у"], "домам"),
    ("Kelvin \u212a7 and a long ſ.", ["k7", "long s"], "k8"),
]


@pytest.mark.parametrize(("said", "asked", "other"), _LETTERS)
def test_both_ways_of_searching_agree_on_every_letter(
    searchable: Host, said: str, asked: list[str], other: str
) -> None:
    searchable.say("t2", said, role="assistant")
    searchable.run()
    assert [_found(word) for word in asked] == [[said]] * len(asked)
    assert _found(other) == []


def test_only_the_named_signs_become_plain_letters() -> None:
    """ripgrep looks for plain letters and for these signs. One more in Unicode, and it could miss a file."""
    fold = getattr(history, "_fold")
    signs = (chr(n) for n in range(128, 0x110000) if not 0xD800 <= n < 0xE000)
    plain = {c for c in signs if any(x.isascii() for x in fold(c))}
    assert plain == set(getattr(history, "_BECOME_PLAIN"))


def test_an_hour_that_comes_twice_keeps_its_order(host: Host, tmp_path: Path) -> None:
    """Clocks in Berlin went from 03:00 back to 02:00 on this night."""
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text('time_zone = "Europe/Berlin"\n')
    host.thread("t1")
    for at, text in (("00:55", "beans one"), ("01:05", "beans two")):
        host.say("t1", text, at=f"2025-10-26T{at}:00.000Z")
    host.say("t1", "beans three", at="2025-10-26T02:05:00.000Z")
    host.run()
    assert _found("beans") == ["beans three", "beans two", "beans one"]
    assert [hit.text for hit in history.find(("beans",), limit=1).hits] == [
        "beans three"
    ]
    text = host.only("2025-10-26")
    assert "## 02:55:00+02:00 Owner" in text and "## 02:05:00+01:00 Owner" in text
    assert "## 03:05:00 Owner" in text
    assert host.run(check=1).ok and host.only("2025-10-26") == text


def test_the_command(searchable: Host, capsys: pytest.CaptureFixture[str]) -> None:
    assert harness_cli.main(["history", "find", "beans", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == history.CONTENT_NOTE
    assert "No beans on the roof." in out and "There are more." in out
    assert harness_cli.main(["history", "find", "beans", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["note"] == history.CONTENT_NOTE and len(shown["hits"]) == 3
    assert harness_cli.main(["history", "find", "zebra"]) == 0
    assert "t3_thread_search" in capsys.readouterr().out
    assert harness_cli.main(["history", "status"]) == 0
    assert "2 days" in capsys.readouterr().out
    assert harness_cli.main(["history", "find", "beans", "--since", "soon"]) == 2
