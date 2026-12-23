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

VIEW = history_days.VIEW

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
            for name, text in self.files(day).items()
            if name != VIEW
        ]
        said = [e for doc in docs for e in doc.entries if e.who == "Owner"]
        return "".join(f"## {e.about}\n{e.text}\n" for e in said)

    def read_nothing(self) -> None:
        """As if every source had changed."""
        path = self.root / "state.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"read": {}}))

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
    assert host.files().keys() == {VIEW, *names}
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
    view = host.files()[VIEW]
    assert view.startswith("# Tuesday 10 March 2026\n")
    first, second = view.splitlines()[3:]
    assert (
        first
        == f"- 09:05:01 Plan the garden (Allotment, 2 pieces): {host.file('t1').name}"
    )
    assert second.endswith(
        f"Mend the roof (Boat shed, 1 piece): {host.file('t2').name}"
    )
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
    assert len(before) == 2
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
        assert "Seeds for spring (Kitchen garden" in host.files(day)[VIEW]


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
    assert len(before) == 121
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


def test_an_answer_in_a_subagent_thread_says_what_is_not_known(host: Host) -> None:
    host.thread("t1", parent="t0")
    host.ask("t1", "q1", questions=[QUESTION], answers={"0": "Gold"})
    host.say("t1", "Which colour?\nBlue", id="async-answer:q2")
    host.say("t1", "typed here by a person")
    host.run()
    owner = host.owner()
    assert owner.count("answered in a subagent thread") == 2
    assert owner.count("## ") == 3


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
    text = host.file("t1").read_text()
    assert "Report (2 lines, " in text and "Water\nStopped early.\n" in text
    assert "The soil is fine." not in text and "Plan (2 lines, " in text
    assert "secret request\nGate key\nto open\nprovided\n" in text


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


def test_a_draft_gives_way_only_to_its_own_finished_form(host: Host) -> None:
    """Two turns can give out the same id. One is still being written, and the other one is not its end."""
    host.thread("t1")
    ids = [f"message:{n}:native-item:item_1" for n in range(3)]
    host.say("t1", "half a sent", id=ids[0], role="assistant", streaming=1)
    host.say("t1", "another", id=ids[1], role="assistant")
    host.run()
    host.say("t1", "a third", id=ids[2], role="assistant")
    host.run()
    assert all(w in host.only() for w in ("half a sent", "another", "a third"))
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET streaming=0,payload_json=? WHERE message_id=?",
        json.dumps({"text": "half a sentence"}),
        ids[0],
    )
    host.run()
    text = host.only()
    assert "\nhalf a sent\n" not in text and "still writing" not in text
    assert text.count("\n## ") == 3 and "half a sentence" in text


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


def test_an_id_that_is_given_out_again_loses_nothing(host: Host) -> None:
    """The key of a message that T3 took over comes from the id of its program, and that can be the same in two turns."""
    host.thread("t1")
    for n, text in enumerate(("one", "two", "two")):
        host.say("t1", text, id=f"message:{n}:native-item:item_1")
    host.run()
    assert host.only().count("\n## ") == 3 and host.only().count("\ntwo\n") == 2
    before = host.only()
    host.read_nothing()
    host.run()
    assert host.only() == before
    # The same words once more are another message, and the other two are not told again.
    host.say("t1", "two", id="message:3:native-item:item_1")
    host.run()
    assert host.only().count("\ntwo\n") == 3 and host.only().count("\n## ") == 4


def test_a_file_that_is_gone_is_written_again_with_the_next_change(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Buy twine.")
    host.run()
    host.file("t1").unlink()
    assert host.run().written == 0
    host.say("t1", "Buy canes.")
    host.run()
    assert "Buy twine." in host.only() and "Buy canes." in host.only()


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


def test_a_message_at_work_is_taken_as_it_stands(host: Host) -> None:
    host.thread("t1")
    late = host.say("t1", "half a sent", role="assistant", streaming=1)
    host.item("t1", "proposed_plan", markdown="1. Di", streaming=True)
    host.run()
    assert host.only().count("note: T3 was still writing this") == 2
    assert "half a sent" in host.only() and "1. Di" in host.only()
    host.sql(
        "UPDATE orchestration_v2_projection_messages SET streaming=0,payload_json=? WHERE message_id=?",
        json.dumps({"text": "a whole sentence"}),
        late,
    )
    host.run()
    assert "a whole sentence" in host.only() and "half a sent" not in host.only()
    assert host.only().count("note: T3 was still writing this") == 1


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
    assert host.run().read == 2
    assert "from last year" in host.only("2025-12-30")
    assert "one more" in host.only("2026-01-05") and "known" in host.only("2026-01-05")
    assert "Gold" in host.only("2026-01-08")
    assert host.run().read == 0


def test_a_thread_that_goes_away_during_the_run_stops_nothing(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.thread("t2")
    host.say("t2", "Dig there.")
    real = history_t3.batches

    def then_one_goes(tids: Any) -> Any:
        host.sql(
            "UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='t1'"
        )
        return real(tids)

    monkeypatch.setattr(history_t3, "batches", then_one_goes)
    assert host.run().read == 1 and "Dig there." in host.only()


def test_a_run_stops_between_two_steps_and_the_next_one_goes_on(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history_t3, "_THREADS_AT_ONCE", 2)
    for n in range(1, 6):
        host.thread(f"t{n}", f"Bed {n}")
        host.say(f"t{n}", f"note {n}")
    asked = iter([False])
    first = host.run(stop=lambda: next(asked, True))
    # It had not learned from all of them yet, so nothing is written.
    assert first.stopped and (first.read, first.written) == (0, 0)
    asked = iter([False] * 4)
    second = host.run(stop=lambda: next(asked, True))
    assert second.stopped and second.read == 2
    assert "good" not in history_find.status()["run"]
    third = host.run()
    assert not third.stopped and third.read == 3
    assert history_find.status()["run"]["good"] == "2026-03-11T01:00:00+00:00"
    assert "".join(host.files().values()).count("\nnote ") == 5


def test_a_view_that_is_gone_is_made_again(host: Host) -> None:
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.run()
    path = host.file("t1").with_name(VIEW)
    before = path.read_bytes()
    path.unlink()
    host.run()
    assert path.read_bytes() == before


def test_views_are_right_wherever_a_run_ends(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They go before a file of their day changes, so one that is there never tells of another text."""
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.run()
    host.say("t1", "And here.")

    def dies(*_: Any) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(history_days.Days, "view", dies)
        with pytest.raises(SystemExit):
            host.run()
    assert "And here." in host.only() and VIEW not in host.files()
    # The run died before it noted anything, so it is read again and found complete.
    assert (host.run().read, "2 pieces" in host.files()[VIEW]) == (1, True)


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
    report = host.run()
    assert report.read == threads
    # The sessions of all, what belongs together, the threads there are, and per 500 their revisions. Then twice, to learn
    # and to write: their sizes, and six statements for each group of a hundred.
    groups = 1 if threads == 1 else 10
    lists = 3 + (1 if threads == 1 else 2)
    assert len(seen) == lists + 2 * ((1 if threads == 1 else 2) + 6 * groups)
    seen.clear()
    assert host.run().read == 0
    assert len(seen) == lists
    # One changed thread among many costs what it costs alone.
    host.say("t0", "one more")
    seen.clear()
    assert host.run().read == 1
    assert len(seen) == lists + 2 * (1 + 6)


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
    assert len(touched) > 5 and set(touched) == {0}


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


def test_another_folder(host: Host, tmp_path: Path) -> None:
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.write_text(f'time_zone = "UTC"\ndir = "{tmp_path}/kept"\n')
    host.thread("t1")
    host.say("t1", "Dig here.")
    host.run()
    assert len(list((tmp_path / "kept").rglob("*.txt"))) == 2
    assert not host.root.exists()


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
        if "/10/" in str(path):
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


def test_ripgrep_passes_on_only_what_can_hold_the_words(searchable: Host) -> None:
    """With "ignore case" for the signs that become plain letters, every file with an "s" or a "k" once came through."""
    days = [date(2026, 3, 9), date(2026, 3, 10)]
    found = [*history_find.candidates(searchable.root, days, "roof")]
    assert found == [searchable.file("t2")]


def test_only_the_named_signs_become_plain_letters() -> None:
    """ripgrep looks for plain letters and for these signs. One more in Unicode, and it could miss a file."""
    fold = getattr(history_find, "_fold")
    signs = (chr(n) for n in range(128, 0x110000) if not 0xD800 <= n < 0xE000)
    plain = {c for c in signs if any(x.isascii() for x in fold(c))}
    assert plain == set(getattr(history_find, "_BECOME_PLAIN"))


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
    assert [hit.text for hit in history_find.find(("beans",), limit=1).hits] == [
        "beans three"
    ]
    text = host.only("2025-10-26")
    assert "## 02:55:00+02:00 Owner" in text and "## 02:05:00+01:00 Owner" in text
    assert "## 03:05:00 Owner" in text
    host.read_nothing()
    assert host.run().written == 0 and host.only("2025-10-26") == text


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
