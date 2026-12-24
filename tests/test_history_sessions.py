"""Sessions that T3 did not run, from made-up files. Every name here is invented."""

import json
import os
import shutil
import sqlite3
from collections.abc import Generator, Iterator
from compression import zstd
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import harness_cli
from harness_core import (
    credential_text,
    files,
    history,
    history_days,
    history_find,
    history_known,
    history_sessions,
    history_state,
    history_t3,
    history_text,
    t3_runs,
)
from harness_core.history_sessions import Homes

NOW = datetime(2026, 3, 11, 1, 0, tzinfo=UTC)
DAY = "2026-03-10"
DDL = """
CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
CREATE TABLE orchestration_v2_projection_threads(
 thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, deleted_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_messages(
 message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_messages_thread_created_idx
 ON orchestration_v2_projection_messages(thread_id, created_at, message_id);
CREATE TABLE orchestration_v2_projection_turn_items(
 turn_item_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, ordinal INTEGER, type TEXT, status TEXT,
 updated_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_node_ordinal_idx
 ON orchestration_v2_projection_turn_items(node_id, ordinal);
CREATE INDEX orchestration_v2_projection_turn_items_thread_type_idx
 ON orchestration_v2_projection_turn_items(thread_id, type, status);
CREATE TABLE orchestration_v2_projection_subagents(
 subagent_id TEXT PRIMARY KEY, thread_id TEXT, completed_at TEXT, payload_json TEXT, child_thread_id TEXT);
CREATE TABLE orchestration_v2_projection_runtime_requests(
 runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, kind TEXT, status TEXT,
 created_at TEXT, resolved_at TEXT, payload_json TEXT);
CREATE TABLE orchestration_v2_projection_provider_threads(
 provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT);
"""
QUESTION = {
    "id": "colour",
    "header": "Paint",
    "question": "Which colour?",
    "options": [{"label": "Gold", "description": "new"}, {"label": "Blue"}],
}


def _sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


class Desk:
    """The two programs' folders, a T3 file and the text."""

    def __init__(self, tmp: Path) -> None:
        self.homes = Homes(tmp / "codex", tmp / "claude")
        self.db = tmp / "t3" / "userdata" / "statev2.sqlite"
        self.root = tmp / "state" / "agent-harness" / "history-text"
        self.clock = 0

    def at(self, day: str = DAY) -> str:
        self.clock += 1
        return f"{day}T10:{self.clock // 60:02d}:{self.clock % 60:02d}.000Z"

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA synchronous=OFF")
            db.execute(statement, args)
            db.commit()

    def t3(
        self,
        tid: str,
        native: str,
        *texts: str,
        deleted: bool = False,
        role: str = "assistant",
    ) -> None:
        self.sql(
            "INSERT INTO orchestration_v2_projection_threads VALUES(?,'p1','In T3',?,'{}')",
            tid,
            "x" if deleted else None,
        )
        self.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES(?,?,?)",
            f"p-{tid}",
            tid,
            json.dumps({"nativeThreadRef": {"nativeId": native}}),
        )
        for n, text in enumerate(texts):
            self.sql(
                "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,0,?,?)",
                f"{tid}-{n}",
                tid,
                role,
                self.at(),
                json.dumps({"text": text}),
            )

    def codex(
        self, n: int, *lines: dict[str, Any], packed: bool = False, **meta: Any
    ) -> Path:
        """Each line is a payload. ``ordinal`` and ``day`` belong to the line around it."""
        head = {
            "type": "session_meta",
            "id": _sid(n),
            "cwd": "/srv/kim/seed-box",
            "originator": "codex-tui",
            "source": "cli",
            **meta,
        }
        rows = [{"timestamp": self.at(), "type": "session_meta", "payload": head}]
        for number, line in enumerate(lines, 1):
            kind = line.pop("line", "event_msg")
            row = {
                "timestamp": self.at(line.pop("day", DAY)),
                "ordinal": line.pop("ordinal", number),
                "type": kind,
                "payload": line,
            }
            rows.append(row)
        folder = self.homes.codex / "sessions" / "2026" / "03" / "10"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"rollout-2026-03-10T10-00-{n:02d}-{_sid(n)}.jsonl"
        data = b"".join(_row(row) for row in rows)
        path = folder / (name + ".zst" if packed else name)
        path.write_bytes(zstd.compress(data) if packed else data)
        return path

    def claude(self, n: int, *lines: dict[str, Any], agent: str = "") -> Path:
        folder = self.homes.claude / "projects" / "-srv-kim-seed-box"
        path = folder / f"{_sid(n)}.jsonl"
        if agent:
            path = folder / _sid(n) / "subagents" / f"agent-{agent}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as out:
            for line in lines:
                self.clock += 1
                base = {
                    "uuid": f"u-{n}-{agent}-{self.clock}",
                    "timestamp": self.at(),
                    "cwd": "/srv/kim/seed-box",
                    "entrypoint": "cli",
                    "isSidechain": bool(agent),
                }
                out.write(_row(base | line if "message" in line else line))
        return path

    def run(self, *, now: datetime = NOW, **over: Any) -> history.Report:
        return history.write(self.homes, now=now, **over)

    def file(self, name: str, day: str = DAY) -> Path:
        folder = self.root.joinpath(*day.split("-"))
        return folder / f"{day}-{history_text.key_of(name)}.txt"

    def text(self, name: str, day: str = DAY) -> str:
        """The day's file of one source."""
        path = self.file(name, day)
        return path.read_text() if path.exists() else ""

    def owner(self, day: str = DAY) -> str:
        """What the owner typed on a day."""
        zone, said = ZoneInfo("UTC"), list[str]()
        for path in self.root.joinpath(*day.split("-")).glob(f"{day}-*.txt"):
            doc = history_text.parse(path.read_bytes(), date.fromisoformat(day), zone)
            said += [e.text for e in doc.entries if e.who == "Owner"]
        return "\n".join(said)

    def read_nothing(self) -> None:
        """As if every source had changed."""
        state = history_state.look(history_state.settings())
        assert state
        state.read = {}
        state.save()


def _row(row: dict[str, Any]) -> bytes:
    return json.dumps(row, separators=(",", ":")).encode() + b"\n"


def _item(kind: str, text: str = "", **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"type": kind, "id": over.pop("id", f"item-{text[:20]}")}
    if kind in ("UserMessage", "AgentMessage"):
        body["content"] = [{"type": "text", "text": text}, *over.pop("parts", [])]
    elif text:
        body["text"] = text
    outer = {k: over.pop(k) for k in ("day", "ordinal") if k in over}
    return {"type": "item_completed", "item": body | over, **outer}


def _user(text: str | list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}, **over}


def _agent(*parts: str | dict[str, Any], **over: Any) -> dict[str, Any]:
    content = [{"type": "text", "text": p} if isinstance(p, str) else p for p in parts]
    message = {"role": "assistant", "model": "claude-x", "content": content}
    return {"type": "assistant", "message": message, **over}


@pytest.fixture
def desk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, t3_log: str
) -> Iterator[Desk]:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    settings = tmp_path / "config" / "agent-harness" / "history.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text('time_zone = "UTC"\n')
    found = Desk(tmp_path)
    found.db.parent.mkdir(parents=True)
    quick = partial(files.atomic_write, durable=False)
    for module in (history_days, history_state, history_known):
        monkeypatch.setattr(module, "atomic_write", quick)
    with closing(sqlite3.connect(found.db)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(DDL + t3_log)
        db.execute("INSERT INTO projection_projects VALUES('p1','Allotment')")
        db.commit()
    yield found


# --- Codex ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("packed", [False, True])
def test_a_codex_session_becomes_a_file_per_day(desk: Desk, packed: bool) -> None:
    desk.codex(
        1,
        {"line": "turn_context", "model": "gpt-x"},
        _item(
            "UserMessage",
            "Sort the seeds.",
            parts=[{"type": "local_image", "path": "/tmp/a/tray.png"}],
        ),
        _item("Reasoning", raw_content=["Hm."]),
        _item("CommandExecution", aggregated_output="noise"),
        _item("AgentMessage", "Sorted by month."),
        _item("Plan", "1. Label"),
        _item("FileChange", changes={"/srv/kim/list.txt": {"add": {}}}),
        _item("AgentMessage", "Done the day after.", day="2026-03-09"),
        packed=packed,
    )
    report = desk.run()
    sid = f"codex:{_sid(1)}"
    text = desk.text(sid)
    assert text.startswith("# a session without a name\nnote: ")
    assert f"\nproject: seed-box\nthread: {sid}\n" in text
    assert "\nsource: Codex, " in text and f"-{_sid(1)}.jsonl" in text
    # It is called by its first words where it is shown, and nowhere else.
    assert [hit.where for hit in history_find.find(["by month"]).hits] == [
        'seed-box / "Sort the seeds. [attached: tray.png]"'
    ]
    assert "Sort the seeds." in desk.owner()
    assert "agent: codex/gpt-x\n" in text
    assert " Owner (2 lines, " in text and "[attached: tray.png]" in text
    assert "Sorted by month." in text and " Plan (1 line, " in text
    for word in ("noise", "Hm.", "list.txt"):
        assert word not in text
    assert "Done the day after." in desk.text(sid, "2026-03-09")
    assert "Sort the seeds." in desk.owner() and "Sorted" not in desk.owner()
    assert (report.sources, report.read, report.written) == (1, 1, 2)
    again = desk.run()
    assert (again.sources, again.read, again.written) == (1, 0, 0)


@pytest.mark.parametrize(
    ("meta", "who"),
    [
        ({}, "Owner"),
        ({"originator": "Codex Desktop", "source": "vscode"}, "Owner"),
        ({"originator": "codex_exec", "source": "exec"}, "Brief"),
        ({"originator": "some-tool", "source": "vscode"}, "Brief"),
        (
            {"source": {"subagent": {"thread_spawn": {}}}, "parent_thread_id": _sid(9)},
            "Brief",
        ),
    ],
)
def test_whose_words_a_codex_prompt_is(
    desk: Desk, meta: dict[str, Any], who: str
) -> None:
    desk.codex(1, _item("UserMessage", "Go."), **meta)
    desk.run()
    text = desk.text(f"codex:{_sid(1)}")
    assert f" {who} (1 line, " in text and ("Go." in desk.owner()) == (who == "Owner")
    assert (f"parent: codex:{_sid(9)}\n" in text) == ("parent_thread_id" in meta)


def test_questions_to_a_person_and_their_answers(desk: Desk) -> None:
    ask = {
        "line": "response_item",
        "type": "function_call",
        "name": "request_user_input",
    }
    out = {"line": "response_item", "type": "function_call_output"}
    desk.codex(
        1,
        ask | {"call_id": "c1", "arguments": json.dumps({"questions": [QUESTION]})},
        out
        | {
            "call_id": "c1",
            "output": json.dumps(
                {"answers": {"colour": {"answers": ["Gold", "matt"]}}}
            ),
        },
        ask | {"call_id": "c2", "arguments": json.dumps({"questions": [QUESTION]})},
        out | {"call_id": "c2", "output": "aborted by user"},
        out | {"call_id": "c3", "output": "output of a command"},
    )
    desk.run()
    text = desk.text(f"codex:{_sid(1)}")
    assert text.count("Paint: Which colour?\n- Gold: new\n- Blue") == 3
    assert "Which colour?\nGold, matt" in desk.owner()
    assert "Not answered" in text and "Not answered" not in desk.owner()
    assert "output of a command" not in text


def test_words_that_only_an_older_or_the_model_side_form_has(desk: Desk) -> None:
    said = {"line": "response_item", "type": "message"}
    desk.codex(
        1,
        {"type": "user_message", "message": "ok"},
        {"type": "agent_message", "message": "Fine."},
        said
        | {"role": "assistant", "content": [{"type": "output_text", "text": "Fine."}]},
        said
        | {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Only here."}],
        },
        said
        | {
            "role": "user",
            "content": [{"type": "input_text", "text": "<environment_context>"}],
        },
        said | {"role": "user", "content": [{"type": "input_text", "text": "ok"}]},
        {
            "line": "response_item",
            "type": "agent_message",
            "id": "a1",
            "author": "/root",
            "recipient": "/root/b",
            "content": [{"type": "text", "text": "Take the left bed."}],
        },
        _item("UserMessage", "ok"),
    )
    desk.run()
    text = desk.text(f"codex:{_sid(1)}")
    assert text.count("\nFine.\n") == 1 and text.count("\nOnly here.\n") == 1
    # Typed once before the change of form and once after it.
    assert text.count(" Owner (1 line, ") == 1
    assert "Take the left bed." in text and " Brief (1 line, " in text
    assert "<environment_context>" not in text


def test_what_a_fork_or_a_subagent_copied_is_written_once(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "First."), _item("AgentMessage", "One."))
    desk.codex(
        2,
        _item("UserMessage", "First."),
        _item("AgentMessage", "One."),
        _item("UserMessage", "First.", id="item-later"),
        forked_from_id=_sid(1),
    )
    desk.codex(
        3,
        _item("UserMessage", "First.", ordinal=1),
        _item("UserMessage", "Your part.", ordinal=8),
        subagent_history_start_ordinal=8,
        source={"subagent": "other"},
    )
    desk.run()
    fork = desk.text(f"codex:{_sid(2)}")
    assert fork.count("\nFirst.\n") == 1 and "\nOne.\n" not in fork
    sub = desk.text(f"codex:{_sid(3)}")
    assert "Your part." in sub and "First." not in sub


def test_codex_has_names_for_its_sessions(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "Go."))
    names = desk.homes.codex / "session_index.jsonl"
    rows = [{"id": _sid(1), "thread_name": n} for n in ("Seeds", "Seeds for May")]
    names.write_bytes(b"".join(map(_row, rows)) + b"half a li")
    desk.run()
    assert desk.text(f"codex:{_sid(1)}").startswith("# Seeds for May\n")


def test_a_kind_nobody_knows_is_reported(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "Go."), _item("Song", "la"))
    assert desk.run().unread == {f"codex:{_sid(1)}": 1}
    assert "Go." in desk.text(f"codex:{_sid(1)}")


def test_what_codex_repeats_elsewhere_is_left_out(desk: Desk) -> None:
    review: dict[str, Any] = {"overall_explanation": "Sound.", "findings": []}
    desk.codex(
        1,
        _item("UserMessage", "Review it."),
        _item("EnteredReviewMode", user_facing_hint="current changes"),
        _item("CollabAgentToolCall", tool="wait"),
        _item("ExitedReviewMode", review_output=review),
        _item("AgentMessage", "Sound."),
    )
    assert not desk.run().unread
    assert desk.text(f"codex:{_sid(1)}").count("Sound.") == 1


# --- Claude --------------------------------------------------------------------------------------------------------


def test_a_claude_session_and_its_subagent(desk: Desk) -> None:
    shown = {
        "type": "tool_use",
        "id": "x",
        "name": "Edit",
        "input": {"file_path": "/srv/kim/bed.txt"},
    }
    desk.claude(
        1,
        _user("Dig the bed.", promptSource="typed", turnOrigin="human"),
        _agent({"type": "thinking", "thinking": "Hm."}),
        _agent("Dug.", shown),
        _user([{"type": "tool_result", "content": "noise"}]),
        _user("<command-name>/clear</command-name>"),
        _user("Caveat: made by the program", isMeta=True),
        _user("Everything so far", isCompactSummary=True),
        _user("ready when you are", isMeta=True, turnOrigin="peer"),
        _user(
            "<task-notification>x</task-notification>", turnOrigin="task_notification"
        ),
        _user([{"type": "text", "text": "Look."}, {"type": "image", "source": {}}]),
        _agent("API Error: 529", isApiErrorMessage=True),
        {"type": "ai-title", "aiTitle": "Digging"},
        {"type": "custom-title", "customTitle": "Bed one"},
        {"type": "ai-title", "aiTitle": "Digging again"},
    )
    desk.claude(1, _user("Find worms."), _agent("Seven."), agent="a1")
    report = desk.run()
    sid = f"claude:{_sid(1)}"
    text = desk.text(sid)
    assert text.startswith("# Bed one\n")
    assert f"\nproject: seed-box\nthread: {sid}\nagent: claudeAgent/claude-x\n" in text
    assert "Dig the bed." in desk.owner() and "Look.\n[attached: image]" in desk.owner()
    assert text.count(" Owner (") == 2
    assert " Brief (1 line, " in text and "ready when you are" in text
    for word in (
        "noise",
        "Hm.",
        "/clear",
        "Caveat",
        "Everything so far",
        "API Error",
        "task-",
    ):
        assert word not in text
    assert "bed.txt" not in text
    sub = desk.text(f"{sid}/agent-a1")
    assert f"parent: {sid}\n" in sub and "Seven." in sub and " Brief (1 line, " in sub
    assert report.written == 2 and not report.unread


def test_claudes_questions_and_plans(desk: Desk) -> None:
    asked = {k: v for k, v in QUESTION.items() if k != "id"}
    desk.claude(
        1,
        _agent(
            {
                "type": "tool_use",
                "id": "q",
                "name": "AskUserQuestion",
                "input": {"questions": [asked]},
            }
        ),
        _user(
            [{"type": "tool_result", "content": "answered"}],
            toolUseResult={"questions": [asked], "answers": {"Which colour?": "Blue"}},
        ),
        _agent(
            {
                "type": "tool_use",
                "id": "p",
                "name": "ExitPlanMode",
                "input": {"plan": "1. Paint"},
            }
        ),
    )
    desk.run()
    text = desk.text(f"claude:{_sid(1)}")
    assert "Paint: Which colour?\n- Gold: new\n- Blue" in text and "1. Paint" in text
    assert "Which colour?\nBlue" in desk.owner()


def test_only_the_part_that_t3_did_not_run_is_taken(desk: Desk) -> None:
    mine = {"entrypoint": "t3-code"}
    desk.t3("t1", _sid(1), "answer in T3")
    desk.t3("t2", _sid(2))
    path = desk.claude(1, _user("in T3", **mine), _agent("answer in T3", **mine))
    assert desk.run().written == 1 and not desk.text(f"claude:{_sid(1)}")
    # The same session goes on in a terminal, and then in T3 again.
    desk.claude(1, _user("in a terminal"), _agent("and more", **mine))
    desk.run()
    text = desk.text(f"claude:{_sid(1)}")
    assert "in a terminal" in text and "in T3" not in text and "and more" not in text
    assert "t3 thread: t1\n" in text
    # A text that names the mark is not the mark.
    desk.claude(2, _agent('"entrypoint":"cli"', **mine))
    path.unlink()
    desk.run()
    assert not desk.text(f"claude:{_sid(2)}")
    assert "in a terminal" in desk.text(f"claude:{_sid(1)}")


def test_a_session_t3_ran_without_a_thread_is_left_out_and_counted(desk: Desk) -> None:
    desk.codex(1, _item("AgentMessage", "Named it."), originator="T3 Code")
    desk.claude(2, _agent("Summed up.", entrypoint="t3-code"))
    for _ in range(2):
        report = desk.run()
        assert (report.alone, report.written, report.sources) == (2, 0, 2)
    desk.t3("t1", _sid(1), "Named it.")
    assert desk.run().alone == 1 and _count(desk, "Named it.") == 1


# --- what T3 already has -------------------------------------------------------------------------------------------


def test_only_the_same_id_is_the_same_message(desk: Desk) -> None:
    """What T3 took over with its id is not told twice. Anything else stands in both, and nothing is lost by a guess."""
    desk.t3("t1", _sid(1), "Go on.")
    _native(desk, "t1", "msg%5F2", "Yes")
    desk.codex(
        1,
        _item("AgentMessage", "Yes", id="msg_1"),
        _item("AgentMessage", "Yes", id="msg_2"),
        _item("AgentMessage", "Go on."),
    )
    for _ in range(2):
        desk.run()
        assert _count(desk, "Yes") == _count(desk, "Go on.") == 2
        desk.read_nothing()
    text = desk.text(f"codex:{_sid(1)}")
    assert "t3 thread: t1\n" in text and history_text.key_of("msg_2") not in text
    # It has no name, and nobody finds it by the words that say so.
    assert history_find.find(["without a name"]).hits == []


def test_two_accounts_of_one_message_both_stand(desk: Desk) -> None:
    """The same id is no proof of the same words, and either can be the one that counts."""
    desk.t3("t1", _sid(1))
    _native(desk, "t1", "msg_1", "approved")
    _native(desk, "t1", "msg_2", "Two  blanks\nare no other words.")
    desk.codex(
        1,
        _item("AgentMessage", "withdrawn", id="msg_1"),
        _item("AgentMessage", "Two blanks are no other words.", id="msg_2"),
    )
    desk.run()
    assert _count(desk, "approved") == _count(desk, "withdrawn") == 1
    assert "blanks" not in desk.text(f"codex:{_sid(1)}")


def _everything(desk: Desk) -> str:
    return "".join(p.read_text() for p in desk.root.rglob("*.*") if p.is_file())


def test_what_was_deleted_or_forgotten_does_not_come_back(desk: Desk) -> None:
    desk.t3("t1", _sid(1), deleted=True)
    desk.codex(1, _item("AgentMessage", "Deleted in T3."))
    desk.t3("t2", _sid(2), "In T3.")
    desk.codex(2, _item("AgentMessage", "Extra."))
    desk.codex(3, _item("UserMessage", "Only here."))
    desk.claude(3, _user("In the other program."))
    # This one adds nothing to T3's text yet.
    desk.t3("t4", _sid(4), "All of it.")
    desk.run()
    # A thread's session goes with it, and the thread with its session.
    for name in ("t2", f"codex:{_sid(2)}"):
        assert len(history.forget([name], apply=False).files) == 2
    assert len(history.forget(["t2"], apply=True).files) == 2
    assert len(history.forget([f"codex:{_sid(3)}", "t4"], apply=True).files) == 2
    for n in (1, 2, 3, 4):
        desk.codex(n, _item("AgentMessage", f"Grown {n}."))
    desk.read_nothing()
    desk.run()
    for word in (
        "Deleted in T3.",
        "In T3.",
        "Extra.",
        "Only here.",
        "All of it.",
        "Grown",
    ):
        assert word not in _everything(desk), word
    assert _count(desk, "In the other program.") == 1


def test_what_t3_links_later_goes_with_what_was_forgotten(desk: Desk) -> None:
    """A session of its own that T3 took over: whoever forgets the thread means the same conversation. And one that T3
    takes over after that."""
    desk.claude(1, _user("Do not tell her."))
    desk.claude(1, _agent("I will not tell her."), agent="a1")
    desk.claude(2, _user("Tell nobody."))
    desk.run()
    desk.t3("t1", _sid(1), "Do not tell her.")
    desk.run()
    assert len(history.forget(["t1"], apply=False).files) == 3
    assert len(history.forget(["t1"], apply=True).files) == 3
    assert "tell her" not in _everything(desk)
    # No run was between the link and the one who forgets.
    desk.claude(3, _user("Nor him."))
    desk.run()
    desk.t3("t3", _sid(3))
    assert len(history.forget(["t3"], apply=True).files) == 1
    desk.t3("t2", _sid(9))
    history.forget(["t2"], apply=True)
    desk.sql(
        "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE thread_id='t2'",
        json.dumps({"nativeThreadRef": {"nativeId": _sid(2)}}),
    )
    assert _count(desk, "Tell nobody.") == 1
    desk.run()
    assert "Tell nobody." not in _everything(desk)


@pytest.mark.parametrize(
    "since", ["at once", "after a run", "after all was read again"]
)
def test_a_link_that_t3_has_lost_still_counts(desk: Desk, since: str) -> None:
    desk.t3("t1", _sid(1), "In T3.")
    desk.claude(1, _user("In a terminal."))
    desk.claude(1, _agent("Helped."), agent="a1")
    desk.run()
    desk.sql("DELETE FROM orchestration_v2_projection_provider_threads")
    if since != "at once":
        desk.claude(1, _user("Later."))
        desk.run()
    if since == "after all was read again":
        desk.read_nothing()
        desk.run()
    assert len(history.forget(["t1"], apply=True).files) == 3
    desk.run()
    assert _texts(desk) == []


def _texts(desk: Desk) -> list[str]:
    return [p.name for p in desk.root.rglob("*.txt")]


def test_helpers_go_with_the_one_they_worked_for(desk: Desk) -> None:
    """In each program, at any depth. What was only forked off in T3 has no words of the other: it is named and stays."""
    desk.t3("top", _sid(1), "Go.")
    for tid, parent, how in (
        ("helper", "top", "subagent"),
        ("deep", "helper", "subagent"),
        ("fork", "top", "fork"),
        ("other", "", ""),
    ):
        desk.t3(tid, f"n-{tid}", f"By {tid}.")
        body = {"lineage": {"parentThreadId": parent, "relationshipToParent": how}}
        desk.sql(
            "UPDATE orchestration_v2_projection_threads SET title=?, payload_json=? WHERE thread_id=?",
            f"Bed {tid}",
            json.dumps(body),
            tid,
        )
    desk.codex(1, _item("AgentMessage", "In a terminal."))
    desk.codex(2, _item("AgentMessage", "Codex helped."), parent_thread_id=_sid(1))
    desk.codex(3, _item("AgentMessage", "Copied."), forked_from_id=_sid(1))
    desk.codex(4, _item("AgentMessage", "Alone."))
    desk.run()
    going = history.forget(["top"], apply=False)
    assert len(going.files) == len(going.names) == 6
    assert "Allotment / Bed deep" in going.names
    assert going.beside == ["Allotment / Bed fork"]
    # A helper whose thread T3 deleted, and one that was read before it had said anything.
    desk.sql(
        "UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='helper'"
    )
    history.forget(["top"], apply=True)
    desk.codex(5, _item("AgentMessage", "Late help."), parent_thread_id=_sid(1))
    desk.t3("late", "n-late", "Late too.")
    desk.sql(
        "UPDATE orchestration_v2_projection_threads SET payload_json=? WHERE thread_id='late'",
        json.dumps(
            {"lineage": {"parentThreadId": "deep", "relationshipToParent": "subagent"}}
        ),
    )
    desk.run()
    left = [w for w in ("By fork.", "By other.", "Alone.") if _count(desk, w) == 1]
    assert len(left) == 3 and len(_texts(desk)) == 3


def test_the_command_says_what_would_go_before_it_goes(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.t3("t1", _sid(1), "Do not tell her.")
    desk.claude(1, _user("In a terminal.", timestamp="2026-01-05T10:00:00.000Z"))
    desk.run()
    assert harness_cli.main(["history", "forget", "t1"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("2 conversations with 2 files on 2 days would go")
    assert lines[1:] == ["  Allotment / In T3", '  seed-box / "In a terminal."']
    assert harness_cli.main(["history", "forget", "t1", "--apply"]) == 0
    assert "Removed 2 files on 2 days." in capsys.readouterr().out
    assert _texts(desk) == []


def test_a_helper_is_forgotten_alone(desk: Desk) -> None:
    desk.claude(1, _user("Dig."))
    for name in ("a1", "a2"):
        desk.claude(1, _agent(f"Dug by {name}."), agent=name)
    desk.run()
    assert len(history.forget([f"claude:{_sid(1)}/agent-a1"], apply=True).files) == 1
    desk.run()
    assert _count(desk, "Dig.") == _count(desk, "Dug by a2.") == 1
    assert "Dug by a1." not in _everything(desk)
    assert len(history.forget([f"claude:{_sid(1)}"], apply=True).files) == 2


def _count(desk: Desk, words: str) -> int:
    """How often a piece stands in the threads' files."""
    return sum(
        path.read_text().count(f"\n{words}\n") for path in desk.root.rglob("*.txt")
    )


def _native(desk: Desk, tid: str, native: str, text: str, at: str = "") -> None:
    """A message that T3 took from a session, with the id the session gave it."""
    desk.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES(?,?,'assistant',0,?,?)",
        f"message:provider:codex:native-item:{native}",
        tid,
        at or desk.at(),
        json.dumps({"text": text}),
    )


def test_two_files_of_one_session_are_one_text(desk: Desk) -> None:
    first = desk.codex(1, _item("AgentMessage", "One."), _item("AgentMessage", "Two."))
    old = desk.homes.codex / "archived_sessions"
    old.mkdir()
    data = first.read_bytes()
    first.rename(old / first.name)
    more = desk.codex(1, _item("AgentMessage", "Three.")).read_bytes().splitlines(True)
    first.write_bytes(data + more[-1])
    for _ in range(2):
        assert desk.run().sources == 1
        assert [_count(desk, w) for w in ("One.", "Two.", "Three.")] == [1, 1, 1]


# --- the account ---------------------------------------------------------------------------------------------------


def test_what_cannot_be_read_is_counted_and_the_rest_is_taken(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "Go."))
    desk.codex(3)
    bad = desk.codex(4, _item("UserMessage", "Lost."), packed=True)
    bad.write_bytes(bad.read_bytes()[:-9])
    torn = desk.codex(5, _item("UserMessage", "Kept."))
    line = {
        "timestamp": desk.at(),
        "type": "event_msg",
        "payload": _item("AgentMessage", "Still read."),
    }
    with torn.open("ab") as out:
        out.write(b'{"broken":\n' + _row(line))
        out.write(b'{"half a line that is being wri')
    # A session that has just begun has not even its first line.
    desk.codex(6).write_bytes(b'{"timest')
    names = {n: f"codex:{_sid(n)}" for n in (4, 5, 6)}
    for _ in range(2):
        assert desk.run().unread == {names[4]: 1, names[5]: 2, names[6]: 1}
    assert "Still read." in desk.text(names[5])
    # The last line without its end is no half line if it can be read.
    torn.write_bytes(_row(line).join([desk.codex(7).read_bytes(), b""]).rstrip())
    assert desk.run().unread == {names[4]: 1, names[6]: 1}


def test_a_helper_and_the_one_above_can_say_the_same(desk: Desk) -> None:
    """T3 took over the session, and its helpers' files belong to the same id."""
    desk.t3("t1", _sid(1), "Done.")
    at = f"{DAY}T10:00:01.000Z"
    desk.claude(1, _agent("Done.", timestamp=at))
    for name in ("a1", "a2"):
        desk.claude(1, _agent("Done.", timestamp=at), agent=name)
    desk.run()
    assert _count(desk, "Done.") == 4


def test_a_fork_of_a_session_that_t3_has(desk: Desk) -> None:
    desk.t3("t1", _sid(1))
    _native(desk, "t1", "i1", "One.")
    desk.codex(1, _item("AgentMessage", "One.", id="i1"), originator="T3 Code")
    said = [_item("AgentMessage", "One.", id="i1"), _item("AgentMessage", "Two.")]
    desk.codex(2, *said, forked_from_id=_sid(1))
    desk.run()
    assert _count(desk, "One.") == _count(desk, "Two.") == 1


def test_a_file_that_vanishes_or_has_a_wrong_time_stops_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = desk.codex(1, _item("UserMessage", "Cleaned up."))
    desk.claude(2, _user("Still here."), _user("no time", timestamp="yesterday"))
    desk.claude(2, _user([{"type": "text", "text": "Also here."}], timestamp=None))
    odd = {"type": "item_completed", "item": "no item"}
    desk.codex(3, odd, _item("UserMessage", "Beside it."))
    with monkeypatch.context() as patch:
        real = history_t3.known_sessions

        def then_one_goes() -> Any:
            gone.unlink()
            return real()

        patch.setattr(history_t3, "known_sessions", then_one_goes)
        report = desk.run()
    assert "Still here." in desk.text(f"claude:{_sid(2)}")
    assert "Beside it." in desk.text(f"codex:{_sid(3)}")
    assert report.unread == {f"claude:{_sid(2)}": 2, f"codex:{_sid(3)}": 1}


@pytest.mark.parametrize("what", ["goes", "grows"])
def test_a_file_that_goes_or_grows_just_before_it_is_read(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Claude deletes when it likes, and a session goes on while it is read. What it says only then counts too, and what
    nobody could read is named."""
    desk.claude(1, _user("First."), {"type": "ai-title", "aiTitle": "Seeds"})
    desk.codex(2, _item("UserMessage", f"{VALUE} opens it"))
    desk.run()
    path, sid = desk.claude(1, _user("Second.")), f"claude:{_sid(1)}"
    real = history_sessions.read

    def then(*args: Any) -> Any:
        if what == "goes":
            path.unlink()
        else:
            desk.claude(1, _user(f"the password is {VALUE} ok"))
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(history_sessions, "read", then)
        report = desk.run()
    text = desk.text(sid)
    assert text.startswith("# Seeds\n") and "First." in text
    assert ("Second." in text) is (what == "grows")
    assert report.unread == ({sid: 1} if what == "goes" else {})
    assert bool(_in_the_clear(desk)) is (what == "goes")
    # A hit says so too. The file itself was written before and knows nothing of it.
    assert [hit.unread for hit in history_find.find(["first"]).hits] == [what == "goes"]
    again = desk.run()
    assert (again.gone, again.unread) == (what == "goes", report.unread)


def test_a_file_that_was_read_may_go_or_be_packed(desk: Desk) -> None:
    desk.codex(1, _item("AgentMessage", "One."))
    path = desk.codex(2, _item("AgentMessage", "Two."))
    desk.run()
    path.unlink()
    desk.codex(1, _item("AgentMessage", "One."), packed=True)
    (desk.homes.codex / "sessions/2026/03/10").joinpath(
        f"rollout-2026-03-10T10-00-01-{_sid(1)}.jsonl"
    ).unlink()
    desk.run()
    assert _count(desk, "One.") == _count(desk, "Two.") == 1


@pytest.mark.parametrize("how", ["shorter", "longer", "same size and time", "in place"])
def test_a_replaced_file_is_read_again(desk: Desk, how: str) -> None:
    path = desk.claude(1, _user("By T3. " * 90, entrypoint="t3-code"))
    desk.t3("t1", _sid(1))
    desk.run()
    before = path.stat()
    if how == "in place":
        path.write_bytes(b"")
    else:
        path.rename(path.with_suffix(".old"))
    desk.claude(1, _user("By hand. " * (200 if how == "longer" else 1)))
    if how in ("same size and time", "in place"):
        with path.open("ab") as out:
            out.write(b" " * (before.st_size - path.stat().st_size - 1) + b"\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        now = path.stat()
        assert (now.st_size, now.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    desk.run()
    assert "By hand." in desk.text(f"claude:{_sid(1)}")


def test_unchanged_files_are_not_opened_again(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 4):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    desk.run()
    opened: list[str] = []
    real = history_sessions.read

    def traced(*args: Any, **how: Any) -> Any:
        opened.append(args[0].id)
        return real(*args, **how)

    monkeypatch.setattr(history_sessions, "read", traced)
    desk.run()
    assert opened == []
    desk.codex(2, _item("UserMessage", "Task 2."), _item("AgentMessage", "Done."))
    desk.run()
    assert opened == [f"codex:{_sid(2)}"]
    assert "Done." in desk.text(f"codex:{_sid(2)}")


@pytest.mark.parametrize("sessions", [1, 300])
def test_statements_do_not_grow_with_sessions(
    desk: Desk, sessions: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(sessions):
        desk.codex(n, _item("UserMessage", f"Task {n}."), source="exec")
    asked: list[str] = []
    real = t3_runs.table_reader

    @contextmanager
    def traced(*args: Any, **kwargs: Any) -> Generator[sqlite3.Connection]:
        with real(*args, **kwargs) as db:
            db.set_trace_callback(asked.append)
            yield db

    monkeypatch.setattr(t3_runs, "table_reader", traced)
    assert desk.run().written == sessions
    # T3's threads, what belongs together, and all sessions T3 knows.
    assert len(asked) == 3


def test_a_stop_between_two_files_loses_nothing(desk: Desk) -> None:
    for n in range(1, 5):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    asked = iter([False] * 2)
    first = desk.run(stop=lambda: next(asked, True))
    assert first.stopped and first.written == 2
    assert _count(desk, "Task 2.") == 1 and len(_texts(desk)) == 2
    second = desk.run()
    assert not second.stopped and (second.read, second.written) == (2, 2)
    assert "Task 1." in desk.owner() and "Task 4." in desk.owner()


def test_a_text_changed_by_hand_is_left_alone_and_said_until_it_is_back(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.codex(1, _item("UserMessage", "approved"), originator="x")
    desk.codex(2, _item("UserMessage", "Count the pots."))
    desk.run()
    path = desk.file(f"codex:{_sid(1)}")
    before = path.read_bytes()
    path.write_bytes(before.replace(b"approved", b"approved\n\n"))
    desk.codex(1, _item("UserMessage", "approved"), originator="x")
    desk.codex(1, _item("UserMessage", "withdrawn"), originator="x")
    name = str(path.relative_to(desk.root))
    # The night is no good one, for as long as it takes.
    for _ in range(2):
        report = desk.run(now=NOW + timedelta(days=1))
        assert report.damaged == [name] and "withdrawn" not in path.read_text()
        state = history_find.status()
        assert state["damaged"] == [name] and state["run"]["good"][:10] == "2026-03-11"
        assert "changed 1 file of the text" in state["health"]
    assert harness_cli.main(["history", "find", "approved"]) == 0
    assert name in capsys.readouterr().out
    path.write_bytes(before)
    assert desk.run(now=NOW + timedelta(days=1)).damaged == []
    assert "withdrawn" in path.read_text()
    assert history_find.status()["run"]["good"][:10] == "2026-03-12"


def test_a_file_that_a_new_secret_finds_damaged_is_not_forgotten(desk: Desk) -> None:
    """Nothing of its source had changed. It counts as unread from then on, and the file is named until it is back. Whoever
    brings back an old copy gets what was said since."""
    _spread(desk)
    desk.run()
    path = desk.file(f"codex:{_sid(1)}", "2026-02-01")
    old = path.read_bytes()
    said = _item("UserMessage", f"{VALUE} again", id="i1", day="2026-02-01")
    desk.codex(1, said, _item("UserMessage", "And later.", day="2026-02-01"))
    desk.run()
    path.write_bytes(path.read_bytes().replace(b"again", b"again\n"))
    desk.claude(3, _user(f"the password is {VALUE} ok"))
    name = str(path.relative_to(desk.root))
    for _ in range(2):
        assert desk.run().damaged == [name] and _in_the_clear(desk) == []
    path.write_bytes(old)
    assert desk.run().damaged == [] and _in_the_clear(desk) == []
    assert "And later." in path.read_text()


def test_secrets_are_replaced_here_too(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "the password is K7tulip4Rq2x ok"))
    desk.claude(2, _user("the password is K7tulip4Rq2x too"))
    desk.run()
    for path in desk.root.rglob("*"):
        assert "K7tulip" not in path.name
        assert path.is_dir() or b"K7tulip" not in path.read_bytes()


VALUE = "K7tulip@Rq2x"


def _spread(desk: Desk) -> None:
    """One value, alone and without a hint: in T3 and in two sessions of other days."""
    desk.t3("t3-a", _sid(8), f"Use {VALUE} for the box.")
    desk.codex(1, _item("UserMessage", f"{VALUE} again", id="i1", day="2026-02-01"))
    at = "2026-01-05T10:00:00.000Z"
    desk.claude(2, _user(f"kim:{VALUE}@seed", timestamp=at))
    desk.claude(2, _user("Water the beds.", timestamp=at))


def _in_the_clear(desk: Desk) -> list[str]:
    parts = (VALUE.lower(), "k7tulip")
    return [
        str(path.relative_to(desk.root))
        for path in desk.root.rglob("*")
        if any(p in path.name.lower() for p in parts)
        or path.is_file()
        and any(p.encode() in path.read_bytes().lower() for p in parts)
    ]


def test_a_secret_named_once_is_replaced_in_all_that_was_written_before(
    desk: Desk,
) -> None:
    _spread(desk)
    desk.run()
    assert len(_in_the_clear(desk)) == 3
    desk.claude(3, _user(f"the password is {VALUE} ok"))
    report = desk.run()
    assert (report.learned, report.cleaned) == (1, 3)
    assert _in_the_clear(desk) == []
    note = "[password removed]"
    assert f"Use {note} for the box." in desk.text("t3-a")
    (hit,) = history_find.find(["again"]).hits
    assert hit.where == f'seed-box / "{note} again"'
    assert f"kim:{note}@seed" in desk.owner("2026-01-05")
    assert "Water the beds." in desk.owner("2026-01-05")
    assert (
        history_find.find([VALUE]).hits == []
        and len(history_find.find(["box"]).hits) == 1
    )
    assert history_find.status()["remembered_secrets"] == 1
    # What comes later, or is read from its source once more, stays clean and changes nothing.
    desk.claude(4, _user(f"{VALUE} it is"))
    assert desk.run().learned == 0 and _in_the_clear(desk) == []
    desk.read_nothing()
    again = desk.run()
    assert (again.written, again.cleaned, again.learned) == (0, 0, 0)
    assert _in_the_clear(desk) == []


def test_a_run_that_learns_nothing_reads_no_old_text(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spread(desk)
    desk.claude(3, _user(f"the password is {VALUE} ok"))
    desk.run()
    monkeypatch.setattr(history_known, "holds", None)
    monkeypatch.setattr(history_days.Days, "change", None)
    desk.claude(3, _user("Water the beds."))
    assert desk.run().read == 1


def test_a_stop_at_any_step_is_made_good(desk: Desk, tmp_path: Path) -> None:
    """Whatever a run was doing: once a value is on the list no answer has it, and the next run takes it out of the files."""
    _spread(desk)
    desk.run()
    desk.claude(3, _user(f"the password is {VALUE} ok"))
    state = tmp_path / "state"
    shutil.copytree(state, tmp_path / "before")
    end, half, listed = 0, 0, 0
    while True:
        asked = iter(range(1000))
        if not desk.run(stop=lambda: next(asked) >= end).stopped:
            break
        bare = _in_the_clear(desk)
        if history_find.status()["remembered_secrets"]:
            hits = [
                hit
                for word in ("box", "again")
                for hit in history_find.find([word]).hits
            ]
            assert len(hits) == 2 and VALUE not in str(hits)
            listed += 1
            half += 0 < len(bare) < 3
        else:
            assert not desk.text(f"claude:{_sid(3)}") and len(bare) == 3
        report = desk.run()
        assert _in_the_clear(desk) == [] and not report.stopped
        shutil.rmtree(state)
        shutil.copytree(tmp_path / "before", state)
        end += 1
    # Some of these stops came while the files were being cleaned.
    assert half >= 1 and listed > half and end >= 4


def test_a_better_rule_reaches_text_whose_source_is_gone(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.t3("t1", "n1", "The word is sunflower.")
    desk.t3("t2", "n2", "Say sunflower.", "Then wait.")
    desk.codex(1, _item("UserMessage", "sunflower opens it", id="i1"))
    desk.run()
    desk.sql(
        "UPDATE orchestration_v2_projection_threads SET deleted_at='x' WHERE thread_id='t1'"
    )
    desk.sql(
        "DELETE FROM orchestration_v2_projection_messages WHERE payload_json LIKE '%Say%'"
    )
    shutil.rmtree(desk.homes.codex / "sessions")
    desk.run()
    find = credential_text.find

    def better(text: str) -> list[credential_text.Found]:
        at = text.find("sunflower")
        more = [credential_text.Found(at, at + 9, "password", True)] if at >= 0 else []
        return find(text) + more

    monkeypatch.setattr(credential_text, "find", better)
    monkeypatch.setattr(history_known, "VERSION", "0123456789abcdef")
    report = desk.run()
    assert report.read == 0 and report.cleaned == 3
    for path in desk.root.rglob("*"):
        assert "sunflower" not in path.name
        assert path.is_dir() or b"sunflower" not in path.read_bytes()
    assert _count(desk, "The word is [password removed].") == 1
    assert desk.run().written == 0


def test_without_the_two_programs_nothing_is_missed(desk: Desk) -> None:
    assert desk.run().sources == 0


def test_the_command_reads_both_programs(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.codex(1, _item("UserMessage", "Water the seedlings."))
    desk.claude(2, _user("Close the gate"))
    assert harness_cli.main(["history", "write"]) == 0
    out = capsys.readouterr().out
    assert (
        "2 threads and sessions. 2 had changed and were read, 2 files written." in out
    )
    assert harness_cli.main(["history", "write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["read"] == 0
    assert harness_cli.main(["history", "find", "seedlings", "--owner"]) == 0
    assert f"thread codex:{_sid(1)}" in capsys.readouterr().out


def test_a_signal_stops_the_run_between_two_steps(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import signal

    for n in range(1, 4):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    real = history_sessions.read

    def signalled(*args: Any, **how: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        return real(*args, **how)

    before = signal.getsignal(signal.SIGTERM)
    with monkeypatch.context() as patch:
        patch.setattr(history_sessions, "read", signalled)
        assert harness_cli.main(["history", "write"]) == 0
    assert "Stopped as asked" in capsys.readouterr().out
    assert signal.getsignal(signal.SIGTERM) is before
    assert harness_cli.main(["history", "write"]) == 0
    # What the stopped one had written is not read again.
    assert "3 threads and sessions. 2 had changed" in capsys.readouterr().out


def test_folders_become_project_names() -> None:
    name = history_text.project_of
    assert name("/srv/kim/seed-box") == "seed-box"
    assert name("/srv/kim/.t3/worktrees/seed-box/t3-1a2b/pkg") == "seed-box"
    assert name("") == "no project"


def test_both_sides_can_say_the_same(desk: Desk) -> None:
    """Older versions told each message in up to three forms. A form of one side never stands for the other side."""
    desk.codex(
        1,
        _item("UserMessage", "echo"),
        {"type": "user_message", "message": "echo"},
        {"type": "agent_message", "message": "echo"},
    )
    desk.run()
    text = desk.text(f"codex:{_sid(1)}")
    assert text.count("\necho\n") == 2
    assert text.count(" Owner (") == text.count(" Agent (") == 1


def test_no_more_than_one_source_is_held_at_a_time(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gc

    for n in range(20):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    held: list[int] = []
    real = history_days.Days.add

    def counted(*args: Any) -> Any:
        held.append(sum(isinstance(x, history_text.Said) for x in gc.get_objects()))
        return real(*args)

    monkeypatch.setattr(history_days.Days, "add", counted)
    desk.run()
    # As it was read and without its secrets, and the one before until its name is given away.
    assert len(held) == 20 and max(held) <= 4
