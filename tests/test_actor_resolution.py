"""Bindings must distinguish what a process observed from a contact hint."""

from pathlib import Path

import pytest

from harness_core import files, paths, radar


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in (
        "T3CODE_HOME",
        "T3CODE_THREAD_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "CODEX_SUBAGENT_ID",
        "CLAUDE_CODE_SUBAGENT_ID",
        "CLAUDE_CODE_AGENT_ID",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return paths.resolve()


def test_explicit_environment_and_payload_are_preserved(
    isolated: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "ambient")
    actor = radar.current_actor(
        {"T3CODE_THREAD_ID": "host", "CLAUDE_CODE_SESSION_ID": "explicit"},
        session_id="payload",
    )
    assert radar.actor_ids(actor) == {"host", "explicit", "payload"}
    assert radar.actor_ids(radar.current_actor({}, session_id="ambient")) == {"ambient"}
    assert radar.current_actor({}).provider == "shell"


def test_all_observed_markers_survive_provider_priority(
    isolated: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {
        "T3CODE_THREAD_ID": "host",
        "CODEX_THREAD_ID": "cx",
        "CODEX_SESSION_ID": "second",
        "ANTIGRAVITY_CONVERSATION_ID": "ag",
        "CLAUDE_CODE_SESSION_ID": "cl",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    actor = radar.current_actor()
    assert radar.actor_ids(actor) == set(env.values())
    assert radar.owner_ids("cl") == set(env.values())
    assert radar.owner_ids("other") == {"other"}
    assert (
        radar.current_actor({**env, "T3CODE_THREAD_ID": ""}).provider == actor.provider
    )


def test_hook_payload_can_drain_and_release_native_state(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.radar import _pending_slot  # pyright: ignore[reportPrivateUsage]

    state = isolated.state / "radar"
    ws = tmp_path / "project"
    ws.mkdir()
    native = radar.current_actor(session_id="original")
    radar.claim_paths(isolated, ws, native, ["native.md"])
    isolated.ensure_state_dir(state / "pending")
    files.update_state(
        _pending_slot(state, "original"), lambda _: {"notice": "native update"}
    )
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    notice = radar.acp_context(
        "PreInvocation",
        {"hookEventName": "PreInvocation", "conversationId": "original"},
        state,
        config=isolated,
    )
    assert notice == "native update"
    radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "session_id": "original", "cwd": str(ws)},
        state,
        config=isolated,
    )
    assert not radar.active_claims(isolated, ws)[0]
