"""An invocation and the native hook that preceded it may report different IDs."""

from pathlib import Path

import pytest

from harness_core import radar


@pytest.mark.parametrize(
    "env",
    [
        {"CODEX_THREAD_ID": "one", "CODEX_SESSION_ID": "two"},
        {"CLAUDE_CODE_SESSION_ID": "one"},
        {"ANTIGRAVITY_CONVERSATION_ID": "one"},
    ],
)
def test_actor_ids_require_co_present_identity(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for key in (
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    expected = {"host", *env.values()}
    for value in expected:
        assert radar.actor_ids(radar.Actor(value, "agent", value == "host")) == expected
    assert radar.actor_ids(radar.Actor("other", "agent", False)) == {"other"}
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert radar.actor_ids(radar.current_actor()) == set(env.values())
    assert radar.actor_ids(radar.Actor("host", "agent", True)) == {"host"}


def test_peer_id_from_radar_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import paths

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = paths.resolve()
    repo = tmp_path / "project"
    repo.mkdir()
    peer = ":".join(["thread", "delegated-task", "example"])
    radar.claim_paths(cfg, repo, radar.Actor(peer, "agent", True), ["entry.py"])
    data = radar.snapshot(cfg, repo, include_scratch=False)
    assert data["threads"][0]["actor_ref"] == radar.actor_ref(peer) != peer
    assert data["threads"][0]["thread_id"] == peer
    assert peer in radar.format_radar_text(data)
