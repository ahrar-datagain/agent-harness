"""Sessions that T3 did not run, and prompts typed in a terminal, from made-up files. Every name here is invented."""

import json
import os
import shutil
import sqlite3
from collections.abc import Generator, Iterator
from compression import zstd
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    credential_text,
    files,
    history,
    history_rules,
    history_sessions,
    history_store,
    history_text,
    t3_runs,
)
from harness_core.history_known import Known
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
        self.root = tmp / "state" / "agent-harness" / "history"
        self.clock = 0

    def at(self, day: str = DAY) -> str:
        self.clock += 1
        return f"{day}T10:{self.clock // 60:02d}:{self.clock % 60:02d}.000Z"

    def sql(self, statement: str, *args: Any) -> None:
        with closing(sqlite3.connect(self.db)) as db:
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

    def typed(self, n: int, text: str, day: str = DAY, **over: Any) -> None:
        path = self.homes.claude / "history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromisoformat(over.pop("at", None) or self.at(day))
        row = {
            "display": text,
            "pastedContents": over.pop("pasted", {}),
            "timestamp": int(stamp.timestamp() * 1000),
            "project": "/srv/kim/seed-box",
            "sessionId": _sid(n),
        }
        with path.open("ab") as out:
            out.write(_row(row))

    def run(self, *, check: int = 10**9, **over: Any) -> history.Report:
        """Without the counter-proof, unless a test asks for it. A digest of the path decides whose turn it is, and the
        path of a test's folder is another one on every machine."""
        return history.write(now=NOW, homes=self.homes, check=check, **over)

    def text(self, name: str, day: str = DAY) -> str:
        """The day's file of one session, by the id in its head."""
        for path in self.root.joinpath(*day.split("-")).glob("*.md"):
            text = path.read_text()
            if f"\nthread: {name}\n" in text and path.name != history.OWNER_FILE:
                return text
        return ""

    def owner(self, day: str = DAY) -> str:
        path = self.root.joinpath(*day.split("-"), history.OWNER_FILE)
        return path.read_text() if path.exists() else ""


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
    monkeypatch.setattr(history_store, "atomic_write", quick)
    with closing(sqlite3.connect(found.db)) as db:
        db.execute("PRAGMA journal_mode=WAL")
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
        _item("Reasoning", raw_content=["hm"]),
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
    assert text.startswith(f"# Sort the seeds.\nproject: seed-box\nthread: {sid}\n")
    assert "agent: codex/gpt-x\n" in text
    assert " Owner (2 lines, " in text and "[attached: tray.png]" in text
    assert "Sorted by month." in text and " Plan (1 line, " in text
    assert text.endswith("## Files changed (1 line)\n\n/srv/kim/list.txt\n")
    assert "noise" not in text and "hm" not in text
    assert "Done the day after." in desk.text(sid, "2026-03-09")
    assert "Sort the seeds." in desk.owner() and "Sorted" not in desk.owner()
    assert report.sessions == {"written": 1} and report.ok
    again = desk.run()
    assert again.written == 0 and again.sessions == {"written": 1} and again.read == 0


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
    assert f" {who} (1 line, " in text and bool(desk.owner()) == (who == "Owner")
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
    report = desk.run()
    assert report.unknown == {"Song": 1} and not report.ok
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
    report = desk.run()
    assert report.ok and desk.text(f"codex:{_sid(1)}").count("Sound.") == 1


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
        _agent({"type": "thinking", "thinking": "hm"}),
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
    assert text.startswith(
        f"# Bed one\nproject: seed-box\nthread: {sid}\nagent: claudeAgent/claude-x\n"
    )
    assert "Dig the bed." in desk.owner() and "Look.\n[attached: image]" in desk.owner()
    assert desk.owner().count("\n## ") == 2
    assert " Brief (1 line, " in text and "ready when you are" in text
    for word in (
        "noise",
        "hm",
        "/clear",
        "Caveat",
        "Everything so far",
        "API Error",
        "task-",
    ):
        assert word not in text
    assert text.endswith("## Files changed (1 line)\n\n/srv/kim/bed.txt\n")
    sub = desk.text(f"{sid}/agent-a1")
    assert f"parent: {sid}\n" in sub and "Seven." in sub and " Brief (1 line, " in sub
    assert report.sessions == {"written": 2}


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
    path = desk.claude(1, _user("in T3", **mine), _agent("answer in T3", **mine))
    assert desk.run().sessions == {"run by T3": 1}
    # The same session goes on in a terminal, and then in T3 again.
    desk.claude(1, _user("in a terminal"), _agent("and more", **mine))
    assert desk.run().sessions == {"written": 1}
    text = desk.text(f"claude:{_sid(1)}")
    assert "in a terminal" in text and "in T3" not in text and "and more" not in text
    # A text that names the mark is not the mark.
    desk.claude(2, _agent('"entrypoint":"cli"', **mine))
    path.unlink()
    assert desk.run().sessions == {"run by T3": 1}
    assert "in a terminal" in desk.text(f"claude:{_sid(1)}")


# --- what T3 already has -------------------------------------------------------------------------------------------


def test_a_session_t3_took_over_adds_only_what_t3_lacks(desk: Desk) -> None:
    desk.t3("t1", _sid(1), "One.", "ok")
    desk.codex(
        1,
        _item("AgentMessage", "One."),
        _item("AgentMessage", "ok", id="i1"),
        _item("AgentMessage", "ok", id="i2"),
        _item("AgentMessage", "Two."),
    )
    # T3 cuts blank lines and spaces around an answer.
    desk.t3("t2", _sid(2), "  Same.")
    desk.codex(2, _item("AgentMessage", "\n  Same. \n\n"))
    report = desk.run()
    text = desk.text(f"codex:{_sid(1)}")
    # T3 has one "ok" and the file has two.
    assert text.count("\nok\n") == 1 and "Two." in text and "One." not in text
    assert "t3 thread: t1\n" in text
    assert report.sessions == {"in T3 word for word": 1, "written": 1}
    assert not desk.text(f"codex:{_sid(2)}")
    assert desk.run().written == 0


def test_what_was_deleted_or_forgotten_does_not_come_back(desk: Desk) -> None:
    desk.t3("t1", _sid(1), deleted=True)
    desk.codex(1, _item("AgentMessage", "Deleted in T3."))
    desk.t3("t2", _sid(2), "In both.")
    desk.codex(2, _item("AgentMessage", "In both."), _item("AgentMessage", "Extra."))
    desk.codex(3, _item("UserMessage", "Only here."))
    desk.typed(3, "typed there")
    # This one adds nothing to T3's text yet.
    desk.t3("t4", _sid(4), "All of it.")
    desk.codex(4, _item("AgentMessage", "All of it."))
    desk.run()
    # A thread's session goes with it: here two texts and two lists.
    assert len(history.forget("t2", apply=False)) == 4
    assert len(history.forget("t2", apply=True)) == 4
    assert len(history.forget(f"codex:{_sid(3)}", apply=True)) == 2
    assert len(history.forget("t4", apply=True)) == 2
    for n in (1, 2, 3, 4):
        desk.codex(n, _item("AgentMessage", f"Grown {n}."))
    report = desk.run()
    assert report.sessions == {"deleted in T3": 1, "forgotten": 3}
    everything = "".join(p.read_text() for p in desk.root.rglob("*.md"))
    for word in ("Deleted in T3.", "Extra.", "Only here.", "Grown"):
        assert word not in everything


def _count(desk: Desk, words: str) -> int:
    """How often a piece stands in the threads' files."""
    return sum(
        path.read_text().count(f"\n{words}\n")
        for path in desk.root.glob("[0-9]*/*/*/*.md")
        if path.name != history.OWNER_FILE
    )


def test_only_the_same_side_of_a_conversation_is_the_same_message(desk: Desk) -> None:
    desk.t3("t1", _sid(1), "Water it.")
    desk.claude(1, _user("Water it."))
    # T3 knows that the owner typed what a script's session calls a brief.
    desk.t3("t2", _sid(2), "Sort them.", role="user")
    desk.codex(2, _item("UserMessage", "Sort them."), source="exec")
    # The same words an hour later are another message.
    desk.t3("t3", _sid(3), "Go on.", role="user")
    desk.claude(3, _user("Go on.", timestamp=f"{DAY}T12:00:00.000Z"))
    desk.run()
    assert desk.owner().count("\nWater it.\n") == 1 == _count(desk, "Water it.") - 1
    assert _count(desk, "Sort them.") == 1 and _count(desk, "Go on.") == 2


def test_the_same_id_is_the_same_message_whatever_its_words(desk: Desk) -> None:
    desk.t3("t1", _sid(1))
    desk.sql(
        "INSERT INTO orchestration_v2_projection_messages VALUES(?,'t1','assistant',0,?,?)",
        "message:provider:codex:native-item:msg%5F1",
        desk.at(),
        json.dumps({"text": "Cut and"}),
    )
    desk.codex(1, _item("AgentMessage", "Cut and dried.", id="msg_1"))
    assert desk.run().sessions == {"in T3 word for word": 1}
    assert _count(desk, "Cut and dried.") == 0 and _count(desk, "Cut and") == 1


def test_copies_leave_when_another_text_is_proved_to_have_them(desk: Desk) -> None:
    desk.claude(1, _user("Dig."), _agent("Dug."), _agent("Only here."))
    desk.typed(2, "Where is the hose?")
    desk.run()
    assert _count(desk, "Dug.") == 1 and "Where is the hose?" in desk.owner()
    # T3 takes one session over later. Of the other, the session's file comes later than the prompt.
    times = [piece["at"] for piece in _listed(desk, f"claude:{_sid(1)}")]
    desk.t3("t1", _sid(1))
    for n, (role, text) in enumerate((("user", "Dig."), ("assistant", "Dug."))):
        desk.sql(
            "INSERT INTO orchestration_v2_projection_messages VALUES(?,'t1',?,0,?,?)",
            f"m{n}",
            role,
            times[n].replace("+00:00", "Z"),
            json.dumps({"text": text}),
        )
    desk.claude(2, _user("Where is the hose?"))
    for _ in range(2):
        assert desk.run().ok
        for words in ("Dig.", "Dug.", "Only here.", "Where is the hose?"):
            assert _count(desk, words) == 1, words
        assert desk.owner().count("\nDig.\n") == 1
        assert desk.owner().count("\nWhere is the hose?\n") == 1
    assert "Only here." in desk.text(f"claude:{_sid(1)}")
    assert "\nDug.\n" in desk.text("t1")


def _listed(desk: Desk, name: str) -> list[dict[str, Any]]:
    path = history_store.list_path(desk.root, history_text.key_of(name))
    days = json.loads(path.read_text())["days"]
    return [row for day in days.values() for row in day["entries"]]


# --- prompts typed in a terminal -----------------------------------------------------------------------------------


def test_typed_prompts_are_kept_when_nothing_else_has_them(desk: Desk) -> None:
    desk.typed(1, "Order the seeds", day="2026-01-15")
    desk.typed(1, "/clear", day="2026-01-15")
    desk.typed(1, "/plan the north bed", day="2026-01-16")
    pasted = {
        "1": {"id": 1, "type": "text", "content": "a\nb"},
        "2": {"id": 2, "type": "text", "contentHash": "x"},
    }
    desk.typed(
        1,
        "See [Pasted text #1 +2 lines] and [Pasted text #2 +9 lines]",
        day="2026-01-16",
        pasted=pasted,
    )
    codex = desk.homes.codex / "history.jsonl"
    codex.parent.mkdir()
    codex.write_bytes(
        _row({"session_id": _sid(7), "ts": 1768500000, "text": "count pots"})
    )
    report = desk.run()
    sid = f"claude:{_sid(1)}"
    assert desk.text(sid, "2026-01-15").startswith(
        "# Order the seeds\nproject: seed-box\n"
    )
    assert "/clear" not in desk.text(sid, "2026-01-15")
    second = desk.owner("2026-01-16")
    assert "/plan the north bed" in second
    assert "See a\nb and [Pasted text #2 +9 lines]" in second
    assert "count pots" in desk.owner("2026-01-15")
    assert report.prompts == {"written": 4, "command": 1}
    before = {p: p.stat().st_mtime_ns for p in desk.root.rglob("*.md")}
    desk.typed(1, "one more", day="2026-01-17")
    # Only the session with something new is looked at again.
    assert desk.run().prompts == {"written": 4, "command": 1}
    after = {p: p.stat().st_mtime_ns for p in desk.root.rglob("*.md")}
    assert before.items() <= after.items() and len(after) == len(before) + 2


def test_a_prompt_that_a_session_file_has_is_written_once(desk: Desk) -> None:
    desk.claude(1, _user("Dig  the bed.\n"), _agent("Dug."), _user("again"))
    for text in ("Dig the bed.", "again", "again", "typed while it worked"):
        desk.typed(1, text)
    desk.t3("t1", _sid(2), "said in T3", role="user")
    for text in ("said in T3", "typed before T3"):
        desk.typed(2, text)
    report = desk.run()
    text = desk.text(f"claude:{_sid(1)}")
    assert text.count("bed.") == 2  # the title and the prompt
    assert text.count("\nagain\n") == 2 and "typed while it worked" in text
    other = desk.text(f"claude:{_sid(2)}")
    assert "\ntyped before T3\n" in other and other.count(" Owner (") == 1
    assert report.prompts == {"same as a message": 3, "written": 3}
    assert desk.run().written == 0


def test_prompts_stay_with_a_session_whose_file_is_gone(desk: Desk) -> None:
    path = desk.claude(1, _user("Dig."), _agent("Dug."))
    desk.typed(1, "Dig.")
    desk.run()
    before = desk.text(f"claude:{_sid(1)}")
    path.unlink()
    for since in (None, date(2026, 1, 1)):
        report = desk.run(since=since)
        assert report.ok and report.written == 0
    # What is typed there now still comes in. The same words on another day were said once more.
    desk.typed(1, "Dig.", day="2026-03-09")
    desk.typed(1, "And the south bed.")
    assert desk.run().ok
    after = desk.text(f"claude:{_sid(1)}")
    assert before.count("\nDig.\n") == after.count("\nDig.\n") == 1
    assert "\nDig.\n" in desk.text(f"claude:{_sid(1)}", "2026-03-09")
    assert "\nDug.\n" in after and "\nAnd the south bed.\n" in after
    assert after.splitlines()[:5] == before.splitlines()[:5]


def test_a_prompt_that_could_not_be_written_is_tried_again(desk: Desk) -> None:
    desk.typed(1, "Order the seeds")
    desk.run()
    path = next(p for p in desk.root.rglob("*.md") if p.name != "_owner.md")
    good = path.read_bytes()
    path.write_bytes(b"damaged")
    desk.typed(1, "Order the pots")
    report = desk.run()
    assert report.unreadable == [path] and not report.ok
    path.write_bytes(good)
    # Nothing new was typed since.
    assert desk.run().ok
    assert "Order the pots" in path.read_text() and "Order the pots" in desk.owner()


# --- the account ---------------------------------------------------------------------------------------------------


def test_every_file_is_accounted_for(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "Go."))
    desk.codex(2, originator="T3 Code")
    desk.codex(3)
    bad = desk.codex(4, _item("UserMessage", "Lost."), packed=True)
    bad.write_bytes(bad.read_bytes()[:-9])
    torn = desk.codex(5, _item("UserMessage", "Kept."))
    with torn.open("ab") as out:
        out.write(
            b'{"broken":\n'
            + _row(
                {
                    "timestamp": desk.at(),
                    "type": "event_msg",
                    "payload": _item("AgentMessage", "Still read."),
                }
            )
        )
        out.write(b'{"half a line that is being wri')
    report = desk.run()
    assert report.sessions == {
        "written": 2,
        "run by T3": 1,
        "nothing said": 1,
        "unreadable": 1,
    }
    assert report.unreadable == [bad] and report.broken_rows == 1 and not report.ok
    assert "Still read." in desk.text(f"codex:{_sid(5)}")
    # What could not be read is tried again. What was read is not.
    again = desk.run()
    assert again.unreadable == [bad] and again.broken_rows == 1 and again.behind == 0
    assert sum(again.sessions.values()) == 5


def test_a_file_that_vanishes_or_has_a_wrong_time_stops_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = desk.codex(1, _item("UserMessage", "Cleaned up."))
    desk.claude(2, _user("Still here."), _user("no time", timestamp="yesterday"))
    desk.claude(2, _user([{"type": "text", "text": "Also here."}], timestamp=None))
    odd = {"type": "item_completed", "item": "no item"}
    desk.codex(3, odd, _item("UserMessage", "Beside it."))
    real = history_sessions.files

    def then_one_goes(homes: Homes) -> Iterator[history_sessions.File]:
        found = list(real(homes))
        gone.unlink()
        return iter(found)

    monkeypatch.setattr(history_sessions, "files", then_one_goes)
    report = desk.run()
    assert "Still here." in desk.text(f"claude:{_sid(2)}")
    assert "Beside it." in desk.text(f"codex:{_sid(3)}")
    assert report.sessions == {"written": 2} and report.broken_rows == 3


@pytest.mark.parametrize("name", ["t3-code", "cli"])
def test_a_name_cut_by_the_end_of_a_chunk(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    path = desk.claude(1, *[_agent(f"n{n}", entrypoint="t3-code") for n in range(3)])
    # The last name of the file is its very end.
    with path.open("ab") as out:
        out.write(_row({"type": "system", "entrypoint": name}))
    file = history_sessions.File("claude:x", "x", path)
    mark = history_sessions.mark(file)
    assert mark
    for size in range(64, 300, 7):
        monkeypatch.setattr(history_sessions, "_CHUNK", size)
        found = history_sessions.by_t3(file, mark, {})
        assert (found is not None) == (name == "t3-code"), size


def test_a_file_that_only_t3_wrote_is_read_on_only_if_it_is_the_same_file(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = {"entrypoint": "t3-code"}
    path = desk.claude(1, _user("By T3. " * 90, **mine))
    desk.run()
    seen: list[int] = []
    only = getattr(history_sessions, "_only_t3")

    def traced(path: Path, start: int) -> Any:
        seen.append(start)
        return only(path, start)

    monkeypatch.setattr(history_sessions, "_only_t3", traced)
    end = path.stat().st_size
    desk.claude(1, _agent("More by T3.", **mine))
    assert desk.run().sessions == {"run by T3": 1} and seen == [end]
    # A line is still being written: the place where it begins is remembered, not the end of the file.
    whole = path.read_bytes()
    desk.claude(1, _user("Torn by hand."))
    line = path.read_bytes()[len(whole) :]
    path.write_bytes(whole + line[: line.index(b"entrypoint") + 6])
    assert desk.run().sessions == {"run by T3": 1}
    path.write_bytes(whole + line)
    assert desk.run().sessions == {"written": 1} and seen[-1] == len(whole)
    assert "Torn by hand." in desk.text(f"claude:{_sid(1)}")


@pytest.mark.parametrize("how", ["shorter", "longer", "same size and time"])
def test_a_replaced_file_is_read_from_its_beginning(desk: Desk, how: str) -> None:
    mine = {"entrypoint": "t3-code"}
    path = desk.claude(1, _user("By T3. " * 90, **mine))
    desk.run()
    before = path.stat()
    path.rename(path.with_suffix(".old"))
    desk.claude(1, _user("By hand. " * (200 if how == "longer" else 1)))
    if how == "same size and time":
        with path.open("ab") as out:
            out.write(b" " * (before.st_size - path.stat().st_size - 1) + b"\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        now = path.stat()
        assert (now.st_size, now.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert desk.run().sessions == {"written": 1}
    assert "By hand." in desk.text(f"claude:{_sid(1)}")


def test_unchanged_files_are_not_opened_again(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 4):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    desk.run()
    opened: list[str] = []
    real = history_sessions.read

    def traced(*args: Any) -> Any:
        opened.append(args[0].id)
        return real(*args)

    monkeypatch.setattr(history_sessions, "read", traced)
    desk.run()
    assert opened == []
    desk.codex(2, _item("UserMessage", "Task 2."), _item("AgentMessage", "Done."))
    desk.run()
    assert opened == [f"codex:{_sid(2)}"]
    assert "Done." in desk.text(f"codex:{_sid(2)}")


def test_the_counter_proof_reads_sessions_whose_revision_is_in_the_text(
    desk: Desk,
) -> None:
    path = desk.codex(1, _item("UserMessage", "Task 1."))
    desk.claude(2, _user("By T3.", entrypoint="t3-code"))
    desk.typed(3, "Water the beds.")
    desk.run()
    report = desk.run(check=1)
    assert (report.checked, report.wrong, report.read, report.written) == (3, [], 0, 0)
    # A change that the revision does not tell of. Only the counter-proof can see it.
    path.write_bytes(path.read_bytes().replace(b"Task 1.", b"Task 9."))
    inventory = desk.root / "sources.json"
    entries = json.loads(inventory.read_text())
    file = next(f for f in history_sessions.files(desk.homes) if f.path == path)
    entries[str(path)] |= history_sessions.mark(file) or {}
    inventory.write_text(json.dumps(entries))
    assert desk.run().read == 0 and "Task 1." in desk.text(f"codex:{_sid(1)}")
    report = desk.run(check=1)
    assert (report.wrong, report.read, report.ok) == ([str(path)], 0, False)
    assert "Task 9." in desk.text(f"codex:{_sid(1)}") and desk.run(check=1).ok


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
    assert desk.run().sessions == {"written": sessions}
    # One for T3's threads and one for all sessions T3 knows.
    assert len(asked) == 2


def test_a_stop_between_two_files_loses_nothing(desk: Desk) -> None:
    for n in range(1, 5):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    desk.typed(9, "typed alone")
    asked = iter([False, False, True])
    first = desk.run(stop=lambda: next(asked))
    assert first.stopped and first.sessions == {"written": 2} and first.left == 2
    assert "typed alone" not in desk.owner()
    second = desk.run()
    assert second.sessions == {"written": 4} and second.left == 0 and second.whole
    assert "Task 4." in desk.owner() and "typed alone" in desk.owner()


def test_a_text_changed_by_hand_is_left_alone_and_said(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "Count the pots."), originator="x")
    desk.run()
    path = min(desk.root.rglob("*.md"))
    path.write_text(path.read_text().replace("pots", "pans"))
    desk.codex(1, _item("AgentMessage", "Nine."), originator="x")
    report = desk.run()
    assert path in report.unreadable and not report.ok
    assert "pans" in path.read_text() and "Nine." not in path.read_text()


def _agree(desk: Desk) -> int:
    """Lists, texts and the owner's files say the same. Returns how many pieces were compared."""
    texts: dict[str, str] = {}
    said: set[str] = set()
    owner: set[str] = set()
    for path in desk.root.glob("[0-9]*/*/*/*.md"):
        day = date(*map(int, path.parts[-4:-1]))
        doc = history_text.parse(path.read_bytes(), day, history.settings().zone)
        if path.name == history.OWNER_FILE:
            owner |= {f"{day} {e.key} {e.digest()}" for e in doc.entries}
        else:
            texts |= {f"{path.name} {e.key}": e.digest() for e in doc.entries}
            said |= {
                f"{day} {e.key} {e.digest()}" for e in doc.entries if e.who == "Owner"
            }
    lists = [json.loads(p.read_text()) for p in (desk.root / "lists").rglob("*.json")]
    days = [day for found in lists for day in found["days"].values()]
    assert not any("was" in day for day in days)
    rows = {
        f"{day['file']} {e['key']}": e["digest"] for day in days for e in day["entries"]
    }
    assert rows == texts and owner == said
    return len(texts)


@pytest.mark.parametrize("gone", [False, True])
def test_a_run_that_dies_at_any_write_is_made_good(
    desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """Every write in turn is the last one. Then the source is there as before, or T3 no longer has it."""
    message = "UPDATE orchestration_v2_projection_messages SET payload_json=?"
    words = {"text": "Dig here.", "createdBy": "user"}
    desk.t3("t1", "n1", "Dig here.", role="user")
    desk.codex(1, _item("UserMessage", "Sort them."))
    desk.run()
    words["text"] = "Dig there."
    desk.sql(message, json.dumps(words))
    desk.t3("t2", "n2", "A new thread.", role="user")
    more = [_item("UserMessage", text) for text in ("Sort them.", "Sort them well.")]
    desk.codex(1, *more)
    shutil.copytree(desk.root, tmp_path / "before")
    write = partial(files.atomic_write, durable=False)
    last = 0
    while True:
        done = 0

        def dies(path: Path, data: bytes) -> bool:
            nonlocal done
            if done == last:
                raise OSError("no space")
            done += 1
            return write(path, data)

        monkeypatch.setattr(history_store, "atomic_write", dies)
        try:
            desk.run()
            break
        except OSError:
            pass
        monkeypatch.setattr(history_store, "atomic_write", write)
        if gone:
            desk.sql("UPDATE orchestration_v2_projection_threads SET deleted_at='x'")
        report = desk.run()
        assert report.ok, (last, report)
        kept = _agree(desk)
        assert desk.run().written == 0
        if gone:
            # Each text is the old or the new one, whole.
            assert _count(desk, "Dig here.") + _count(desk, "Dig there.") == 1
            desk.sql("UPDATE orchestration_v2_projection_threads SET deleted_at=NULL")
        else:
            assert kept == 4 and _count(desk, "Dig there.") == 1
            assert _count(desk, "A new thread.") == _count(desk, "Sort them well.") == 1
        shutil.rmtree(desk.root)
        shutil.copytree(tmp_path / "before", desk.root)
        last += 1
    assert last >= 10


def test_secrets_are_replaced_here_too(desk: Desk) -> None:
    desk.codex(1, _item("UserMessage", "the password is K7tulip4Rq2x ok"))
    desk.typed(2, "the password is K7tulip4Rq2x too")
    desk.run()
    for path in desk.root.rglob("*"):
        assert "K7tulip" not in path.name
        assert path.is_dir() or "K7tulip" not in path.read_text()


VALUE = "K7tulip@Rq2x"
PRINTS = "fingerprints.json"


def _spread(desk: Desk) -> None:
    """One value: named once, and four times alone, in T3, a session, a title and a typed prompt of other days."""
    desk.t3("t3-a", _sid(8), f"Use {VALUE} for the box.")
    desk.codex(1, _item("UserMessage", f"{VALUE} again", id="i1", day="2026-02-01"))
    desk.typed(2, f"kim:{VALUE}@seed", day="2026-01-05")
    desk.typed(2, "Water the beds.", day="2026-01-05")


def _in_the_clear(desk: Desk) -> list[str]:
    parts = (VALUE.lower(), "k7tulip")
    return [
        str(path.relative_to(desk.root))
        for path in desk.root.rglob("*")
        if any(p in path.name.lower() for p in parts)
        or path.is_file()
        and any(p in path.read_text().lower() for p in parts)
    ]


def test_a_secret_named_once_is_replaced_in_all_that_was_written_before(
    desk: Desk,
) -> None:
    _spread(desk)
    desk.run()
    # Named after its first prompt, the session's file even has the value in its name.
    assert len(_in_the_clear(desk)) == 7
    desk.typed(3, f"the password is {VALUE} ok")
    report = desk.run()
    assert (report.learned, report.cleaned, report.cleaned_days) == (1, 3, 3)
    assert report.ok and _in_the_clear(desk) == []
    assert _agree(desk) == 5
    note = "[password removed]"
    assert f"Use {note} for the box." in desk.text("t3-a")
    assert desk.text(f"codex:{_sid(1)}", "2026-02-01").startswith(f"# {note} again\n")
    assert f"kim:{note}@seed" in desk.owner("2026-01-05")
    assert "Water the beds." in desk.owner("2026-01-05")
    assert history.find([VALUE]).hits == [] and len(history.find(["box"]).hits) == 1
    assert history.status()["remembered_secrets"] == 1
    # What comes later, or is read from its source once more, stays clean and changes nothing.
    desk.typed(4, f"{VALUE} it is", day="2026-03-09")
    assert desk.run().learned == 0 and _in_the_clear(desk) == []
    again = desk.run(since=date(2026, 1, 1))
    assert (again.written, again.cleaned, again.learned) == (0, 0, 0)
    assert _in_the_clear(desk) == [] and again.sessions["written"] == 1


def test_a_run_that_learns_nothing_reads_no_old_text(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spread(desk)
    desk.typed(3, f"the password is {VALUE} ok")
    desk.run()
    monkeypatch.setattr(history_store.Store, "holding", None)
    desk.typed(3, "Water the beds.")
    assert desk.run().ok


def test_a_stop_at_any_step_is_made_good(desk: Desk, tmp_path: Path) -> None:
    _spread(desk)
    desk.run()
    desk.typed(3, f"the password is {VALUE} ok")
    shutil.copytree(desk.root, tmp_path / "before")
    end, step = 0, 0
    while True:
        asked = iter(range(1000))
        if not desk.run(stop=lambda: next(asked) >= end).stopped:
            break
        step += bool(_in_the_clear(desk)) and Known(desk.root / PRINTS).pending
        assert desk.run().ok
        assert _in_the_clear(desk) == [] and _agree(desk) == 5
        shutil.rmtree(desk.root)
        shutil.copytree(tmp_path / "before", desk.root)
        end += 1
    # Some of these stops came after the value was learned and before all text was clean.
    assert step >= 3


def test_what_a_run_learned_before_it_was_stopped_is_not_lost(desk: Desk) -> None:
    """The thread that named the value is done and is not read again. So the value must be kept before that."""
    _spread(desk)
    desk.run()
    desk.t3("t3-b", _sid(9), f"the password is {VALUE} ok")
    stops = iter([False])
    assert desk.run(stop=lambda: next(stops, True)).stopped
    assert VALUE not in desk.text("t3-b") and len(_in_the_clear(desk)) > 3
    assert desk.run().ok and _in_the_clear(desk) == []


@pytest.mark.parametrize("gone", [False, True])
def test_a_cleaning_that_dies_at_any_write_is_made_good(
    desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """The file of the session gets a new name, because its title held the value. No write may lose its text."""
    _spread(desk)
    desk.run()
    desk.typed(3, f"the password is {VALUE} ok")
    shutil.copytree(desk.root, tmp_path / "before")
    write = partial(files.atomic_write, durable=False)
    sessions, last = desk.homes.codex / "sessions", 0
    while True:
        done = 0

        def dies(path: Path, data: bytes) -> bool:
            nonlocal done
            if done == last:
                raise OSError("no space")
            done += 1
            return write(path, data)

        monkeypatch.setattr(history_store, "atomic_write", dies)
        try:
            desk.run()
            break
        except OSError:
            pass
        monkeypatch.setattr(history_store, "atomic_write", write)
        if gone:
            desk.sql("UPDATE orchestration_v2_projection_threads SET deleted_at='x'")
            sessions.rename(tmp_path / "away")
        assert desk.run().ok, last
        assert _in_the_clear(desk) == [] and _agree(desk) == 5, last
        if gone:
            desk.sql("UPDATE orchestration_v2_projection_threads SET deleted_at=NULL")
            (tmp_path / "away").rename(sessions)
        shutil.rmtree(desk.root)
        shutil.copytree(tmp_path / "before", desk.root)
        last += 1
    assert last >= 8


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
    monkeypatch.setattr(history_rules, "VERSION", "better")
    report = desk.run()
    assert report.ok and _agree(desk) == 4
    for path in desk.root.rglob("*"):
        assert "sunflower" not in path.name
        assert path.is_dir() or "sunflower" not in path.read_text()
    assert _count(desk, "The word is [password removed].") == 1
    assert desk.run().written == 0


def test_a_text_changed_by_hand_keeps_its_secret_and_is_named_every_night(
    desk: Desk,
) -> None:
    _spread(desk)
    desk.run()
    path = next(p for p in desk.root.glob("2026/02/01/*.md") if p.name != "_owner.md")
    path.write_text(path.read_text().replace("again", "AGAIN"))
    desk.typed(3, f"the password is {VALUE} ok")
    for _ in range(2):
        report = desk.run()
        assert report.unreadable == [path] and not report.ok
        assert "AGAIN" in path.read_text()
    # The rest of its source waits with it, and all others are clean.
    left = {Path(name).name for name in _in_the_clear(desk)}
    assert left == {
        path.name,
        "_owner.md",
        f"{history_text.key_of(f'codex:{_sid(1)}')}.json",
    }


def test_without_the_two_programs_nothing_is_missed(desk: Desk) -> None:
    report = desk.run()
    assert report.ok and report.sessions == {} and report.prompts == {}
    assert history.write(now=NOW).ok


def test_the_command_reads_both_programs(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    desk.codex(1, _item("UserMessage", "Water the seedlings."))
    desk.typed(2, "Close the gate")
    assert harness_cli.main(["history", "write"]) == 0
    out = capsys.readouterr().out
    assert "1 session files: 1 written." in out and "1 typed prompts: 1 written." in out
    assert harness_cli.main(["history", "write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"] == {"written": 1}
    assert harness_cli.main(["history", "find", "seedlings", "--owner"]) == 0
    assert f"thread codex:{_sid(1)}" in capsys.readouterr().out


def test_a_signal_stops_the_run_between_two_steps(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import signal

    for n in range(1, 4):
        desk.codex(n, _item("UserMessage", f"Task {n}."))
    real = history_sessions.read

    def signalled(*args: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        return real(*args)

    before = signal.getsignal(signal.SIGTERM)
    with monkeypatch.context() as patch:
        patch.setattr(history_sessions, "read", signalled)
        assert harness_cli.main(["history", "write"]) == 0
    assert "Stopped as asked" in capsys.readouterr().out
    assert signal.getsignal(signal.SIGTERM) is before
    assert harness_cli.main(["history", "write"]) == 0
    assert "3 session files: 3 written." in capsys.readouterr().out


def test_folders_become_project_names() -> None:
    name = history_text.project_of
    assert name("/srv/kim/seed-box") == "seed-box"
    assert name("/srv/kim/.t3/worktrees/seed-box/t3-1a2b/pkg") == "seed-box"
    assert name("") == "no project"
