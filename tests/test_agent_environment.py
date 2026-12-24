"""Two simulated actors must not inherit the same runner identity."""

import pytest

from harness_core.actor import AGENT_ENVIRONMENT, actor_ids, agents, current_actor


def test_simulated_actors_share_no_runner_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert current_actor().provider == "shell"
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    monkeypatch.setenv("CODEX_THREAD_ID", "native-writer")
    writer = actor_ids(current_actor())
    monkeypatch.setenv("T3CODE_THREAD_ID", "reviewer")
    monkeypatch.setenv("CODEX_THREAD_ID", "native-reviewer")
    reviewer = actor_ids(current_actor())
    assert writer.isdisjoint(reviewer)


@pytest.mark.parametrize(
    ("name", "provider"),
    [("CLAUDECODE", "claude"), ("ANTIGRAVITY_HARNESS_PATH", "antigravity")],
)
def test_provider_hint_only(
    name: str, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli import hooks
    from harness_core.actor import direct_pairings, native_markers

    assert hooks.provider_hint() == "unknown"
    monkeypatch.setenv(name, "present")
    assert hooks.provider_hint() == provider
    assert current_actor().provider == "shell" and not native_markers()
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    assert actor_ids(current_actor()) == {"host"} and not direct_pairings(
        current_actor()
    )
    monkeypatch.setenv("CODEX_SESSION_ID", "native")
    assert hooks.provider_hint() == "unknown"


def test_every_sign_of_an_agent_is_one_and_settings_are_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert agents() == agents({}) == frozenset()
    settings = {
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "ANTIGRAVITY_HOME",
        "T3CODE_HOME",
        "T3CODE_ENVIRONMENT_ID",
        "T3CODE_PROVIDER_INSTANCE_ID",
    }
    for key in AGENT_ENVIRONMENT:
        assert bool(agents({key: "x"})) is (key not in settings), key
    monkeypatch.setenv("CODEX_SUBAGENT_ID", "child")
    assert agents() == {"codex"}
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    assert agents() == {"codex", "claude"}
