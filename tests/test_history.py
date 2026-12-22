"""The daily text of what was said, from a made-up T3 file. Every name and message here is invented."""

import hashlib
import json
import re
import shutil
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import files, history, history_rules, t3_runs
from harness_core.errors import HarnessError

DDL = """
CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, updated_at TEXT, deleted_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_messages(
 message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, role TEXT, streaming INTEGER,
 created_at TEXT, updated_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_messages_thread_created_idx
 ON orchestration_v2_projection_messages(thread_id, created_at, message_id);
CREATE TABLE orchestration_v2_projection_turn_items(
 turn_item_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, ordinal INTEGER, type TEXT, status TEXT,
 updated_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_node_ordinal_idx
 ON orchestration_v2_projection_turn_items(node_id, ordinal);
CREATE TABLE orchestration_v2_projection_subagents(
 subagent_id TEXT PRIMARY KEY, thread_id TEXT, completed_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_runtime_requests(
 runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, kind TEXT, status TEXT,
 created_at TEXT, resolved_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_thread_type_idx
 ON orchestration_v2_projection_turn_items(thread_id, type, status);
CREATE TABLE orchestration_v2_projection_provider_threads(
 provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT);
"""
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
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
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
    monkeypatch.setattr(history, "atomic_write", quick)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(DDL)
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


def test_the_second_run_changes_nothing(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Water at dusk.")
    host.run()
    before = {p: p.stat().st_mtime_ns for p in host.root.rglob("*.md")}
    report = host.run()
    assert report.written == 0 and report.unchanged == 2 and not report.kept
    assert {p: p.stat().st_mtime_ns for p in host.root.rglob("*.md")} == before


def test_a_new_title_does_not_make_a_second_file(host: Host) -> None:
    host.thread("t1", "New thread")
    host.say("t1", "Order seeds.")
    host.run()
    names = list(host.files())
    host.sql("UPDATE orchestration_v2_projection_threads SET title='Seeds for spring'")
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
    assert second.written == 0 and len(second.kept) == 80
    gone = [k for k in second.kept if k.t3 == 0]
    half = [k for k in second.kept if k.t3]
    assert len(gone) == 40 and all(k.text == 110 for k in gone)
    assert len(half) == 40 and all((k.text, k.t3) == (110, 55) for k in half)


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
    assert [(k.text, k.t3) for k in report.kept] == [(3, 2)]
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
        history.ATTACHMENT_ONLY,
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
            "INSERT INTO orchestration_v2_projection_subagents VALUES(?,'t1',?,?)",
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


def test_a_day_is_found_among_older_and_changed_rows(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Go.")
    for n in range(120):
        # Every fifth old row was changed today, which hides where the day begins.
        at = (
            f"2026-01-0{n % 9 + 1}T00:30:00.000Z"
            if n % 5
            else "2026-03-11T00:30:00.000Z"
        )
        host.item("t1", "file_change", fileName=f"old/{n}.txt", at=at)
    host.item("t1", "file_change", fileName="new/a.txt")
    host.item("t1", "file_change", fileName="new/b.txt")
    host.run()
    assert host.only().endswith("## Files changed (2 lines)\n\nnew/a.txt\nnew/b.txt\n")


def test_the_first_run_reads_its_older_days_whole(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Go.", at="2026-03-06T10:00:00.000Z")
    host.item("t1", "file_change", fileName="a.txt", at="2026-03-06T11:00:00.000Z")
    host.item("t1", "song", at="2026-03-06T11:00:00.000Z")
    assert host.run().unknown == {"song": 1}
    assert host.only("2026-03-06").endswith("## Files changed (1 line)\n\na.txt\n")
    assert host.run().unknown == {}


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
    assert listed["rules"] == history_rules.VERSION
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
    assert len(host.run().kept) == 1
    after = host.listed("t1")
    assert after["entries"] == before["entries"] and after["gone"] == 1
    # Said once. The next nights cover the same day and stay quiet.
    assert host.run().kept == []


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
    report = host.run()
    assert report.unreadable == [path] and path.read_text() == "{"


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


def test_missed_nights_and_late_messages_are_caught_up(host: Host) -> None:
    host.thread("t1", updated_at="2026-01-01T00:00:00.000Z")
    host.say("t1", "first", at="2026-03-10T10:00:00.000Z")
    late = host.say("t1", "half a sent", at="2026-03-10T23:59:00.000Z", streaming=1)
    assert host.run().unfinished == 1
    assert "half a sent" not in host.only()
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET streaming=0,payload_json=? WHERE message_id=?",
        json.dumps({"text": "a whole sentence", "createdBy": "user"}),
        late,
    )
    host.say("t1", "while the machine was off", at="2026-03-12T10:00:00.000Z")
    host.run(NOW + timedelta(days=15))
    assert "a whole sentence" in host.only()
    assert "while the machine was off" in host.only("2026-03-12")
    # A message that never finishes must not hold every later run to its day.
    host.say("t1", "stuck", at="2026-03-26T10:00:00.000Z", streaming=1)
    assert host.run(NOW + timedelta(days=16)).unfinished == 1
    assert host.run(NOW + timedelta(days=30)).unfinished == 0
    assert "stuck" in host.only("2026-03-26")
    assert host.run(NOW + timedelta(days=31)).days == 8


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
    assert not report.kept


# --- everything T3 holds --------------------------------------------------------------------------------------------


def test_the_first_run_takes_everything_t3_holds(host: Host) -> None:
    host.thread("t1")
    for day in ("2025-11-02", "2026-02-01", YESTERDAY):
        host.say("t1", f"said on {day}", at=f"{day}T10:00:00.000Z")
    host.item("t1", "file_change", fileName="a.txt", at="2025-11-02T11:00:00.000Z")
    assert history.status()["missing_days"] == 3
    report = host.run()
    # The last seven days and today, and only those older days on which something was said.
    assert report.days == 8 + 2 and report.pieces == 3
    assert "said on 2025-11-02" in host.only("2025-11-02")
    assert host.only("2025-11-02").endswith("## Files changed (1 line)\n\na.txt\n")
    assert history.status()["missing_days"] == 0
    assert host.run().days == 8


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
    assert history.status()["missing_days"] == 4
    assert host.run().days == 8 + 4
    assert "from last year" in host.only("2025-12-30")
    assert "one more" in host.only("2026-01-05") and "known" in host.only("2026-01-05")
    assert "Gold" in host.only("2026-01-08")
    assert host.run().days == 8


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
    assert host.run().days == 8 and history.status()["missing_days"] == 0


def test_a_run_stops_between_two_days_and_the_next_one_goes_on(host: Host) -> None:
    host.thread("t1")
    for n in range(1, 6):
        host.say("t1", f"note {n}", at=f"2026-01-0{n}T10:00:00.000Z")
    host.say("t1", "yesterday")
    asked = iter([False] * 10 + [True] * 9)
    first = host.run(stop=lambda: next(asked))
    # The recent days come first, then the older ones from the newest back.
    assert first.stopped and first.days == 10 and first.days_left == 3
    assert "yesterday" in host.only() and "note 4" in host.only("2026-01-04")
    assert not host.files("2026-01-03")
    second = host.run()
    assert not second.stopped and second.days == 8 + 3 and second.days_left == 0
    assert "note 1" in host.only("2026-01-01")


def test_a_run_stopped_in_the_last_days_starts_there_again(host: Host) -> None:
    host.thread("t1")
    host.run()
    host.say("t1", "late in the week", at="2026-03-20T10:00:00.000Z")
    asked = iter([False, True])
    later = NOW + timedelta(days=30)
    assert host.run(later, stop=lambda: next(asked)).stopped
    assert history.status()["next"] == "2026-03-12"
    host.run(later)
    assert "late in the week" in host.only("2026-03-20")
    assert history.status()["next"] == "2026-04-10"


def test_older_days_are_read_again_on_request(host: Host) -> None:
    host.thread("t1")
    mid = host.say("t1", "long ago", role="assistant", at="2026-02-02T10:00:00.000Z")
    host.run()
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id=?",
        json.dumps({"text": "corrected"}),
        mid,
    )
    host.run()
    assert "long ago" in host.only("2026-02-02")
    host.run(since=date(2026, 2, 1))
    assert "corrected" in host.only("2026-02-02")
    with pytest.raises(HarnessError, match="history_since_invalid"):
        host.run(since=date(2026, 3, 12))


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
    report = host.run()
    assert report.pieces == threads
    # One to count what T3 holds, four for each day, and three more for yesterday and today.
    assert len(seen) == 1 + 8 * 4 + 2 * 3
    with closing(sqlite3.connect(host.path)) as db:
        db.execute(
            "UPDATE orchestration_v2_projection_messages SET created_at='2026-01-05T10:00:00.000Z', message_id='x'||message_id"
        )
        db.commit()
    seen.clear()
    report = host.run()
    # One more to find the days where T3 has more, and seven for the one it finds.
    assert report.pieces == threads
    assert len(seen) == 2 + 8 * 4 + 2 * 3 + 7


# --- secrets -------------------------------------------------------------------------------------------------------

_WORD = "K7tulip4Rq2x"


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
    assert report.written == 0 and [(k.text, k.t3) for k in report.kept] == [(3, 2)]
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
    with history.source() as db:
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
        patch.setattr(history, "atomic_write", fails)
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


@pytest.mark.parametrize("word", ["Straße", "STRAßE", "straße", "strasse", "ÜBER"])
def test_both_ways_of_searching_agree_on_every_letter(
    searchable: Host, word: str
) -> None:
    searchable.say("t2", "Über die Straße.", role="assistant")
    searchable.run()
    expected = [] if word == "strasse" else ["Über die Straße."]
    assert _found(word) == expected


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
