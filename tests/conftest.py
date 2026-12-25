"""Opt-in isolation for tests that exercise the user's Git and agent environment."""

import functools
import json
import os
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness_core import merge_preview, sensors


@pytest.fixture
def candidate_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep exercising the candidate under development while release writes are off."""
    from harness_core import landings

    monkeypatch.setattr(landings, "CANDIDATE_READY", True)


@pytest.fixture
def compared_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A close asks about the same commits three times, each time in a new process."""
    compare = functools.cache(merge_preview.compare)

    def once(
        repo: Path, merges: Sequence[merge_preview.Merge], workspace: Path
    ) -> list[merge_preview.Preview]:
        return compare(repo, tuple(merges), workspace)

    monkeypatch.setattr(merge_preview, "compare", once)


@pytest.fixture
def isolated_agent_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith(
            ("XDG_", "T3CODE_", "CODEX_", "CLAUDE_", "ANTIGRAVITY_", "HARNESS_", "GIT_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Else every invented machine would leave a process behind that sleeps for minutes.
    monkeypatch.setenv("HARNESS_DESK_ALARM", "off")


@pytest.fixture
def review_catalog(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Keep default-reviewer tests independent of the developer's installed providers."""
    root = tmp_path_factory.mktemp("review-catalog")
    (root / "userdata").mkdir()
    (root / "caches").mkdir()
    providers = {
        "codex": ("gpt-test-1", "reasoningEffort"),
        "claudeAgent": ("claude-test-1", "effort"),
        "antigravity": ("gemini-test-1", "thought_level"),
    }
    (root / "userdata/settings.json").write_text(
        json.dumps(
            {
                "providerInstances": {
                    key: {"enabled": True, "driver": key} for key in providers
                }
            }
        )
    )
    for instance, (slug, key) in providers.items():
        descriptor = {"id": key, "type": "select", "options": [{"id": "high"}]}
        model = {
            "slug": slug,
            "isDefault": True,
            "capabilities": {"optionDescriptors": [descriptor]},
        }
        (root / "caches" / f"{instance}.json").write_text(
            json.dumps(
                {
                    "instanceId": instance,
                    "driver": instance,
                    "enabled": True,
                    "installed": True,
                    "checkedAt": datetime.now(UTC).isoformat(),
                    "status": "ready",
                    "models": [model],
                }
            )
        )
    monkeypatch.setenv("T3CODE_HOME", str(root))
    return root


# The tables of T3 that the daily text reads, with the columns and indexes of a real file.
_T3_TABLES = """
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
 subagent_id TEXT PRIMARY KEY, thread_id TEXT, completed_at TEXT, payload_json TEXT, child_thread_id TEXT);
CREATE TABLE orchestration_v2_projection_runtime_requests(
 runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, node_id TEXT, kind TEXT, status TEXT,
 created_at TEXT, resolved_at TEXT, payload_json TEXT);
CREATE INDEX orchestration_v2_projection_turn_items_thread_type_idx
 ON orchestration_v2_projection_turn_items(thread_id, type, status);
CREATE TABLE orchestration_v2_projection_provider_threads(
 provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT);
"""


# T3 writes an entry to its log in the transaction of each change. These triggers do the same.
_T3_LOG = """
CREATE TABLE orchestration_events(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, aggregate_kind TEXT, stream_id TEXT);
CREATE INDEX idx_orch_events_stream_sequence ON orchestration_events(aggregate_kind, stream_id, sequence);
""" + "".join(
    f"""
CREATE TRIGGER log_{table}_{act} AFTER {act} ON orchestration_v2_projection_{table} BEGIN
 INSERT INTO orchestration_events(event_id, aggregate_kind, stream_id)
 VALUES('event:' || hex(randomblob(8)), 'thread', {row}.thread_id);
END;"""
    for table in ("threads", "messages", "turn_items", "runtime_requests", "subagents")
    for act, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
)


@pytest.fixture
def t3_log() -> str:
    return _T3_LOG


@pytest.fixture
def t3_tables() -> str:
    return _T3_TABLES + _T3_LOG


@pytest.fixture
def printed_lines() -> Callable[[str], dict[str, re.Pattern[str]]]:
    """Every text of the code that names a command about something, by the mark at its function.

    `sensors.named_commands` reads the marks, and its rule asks for one at every function
    of a module that has any. So what a test follows is said where the line is written.
    """

    def about(word: str) -> dict[str, re.Pattern[str]]:
        found: dict[str, re.Pattern[str]] = {}
        core = Path(str(sensors.__file__)).parent
        for source in sorted(core.rglob("*.py")):
            for said in sensors.named_commands(source.read_text()):
                at = f"{source.name}:{said.line}"
                assert said.about, f"{at} has no commands-about mark"
                if said.about == word:
                    pattern = "".join(
                        ".*" if part is None else re.escape(part) for part in said.parts
                    )
                    at = f"{source.name}:{said.function}:{pattern[:70]}"
                    found[at] = re.compile(pattern, re.DOTALL)
        assert found, word
        return found

    return about
