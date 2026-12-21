"""Two simulated actors must not inherit the same runner identity."""

import pytest

from harness_core.actor import actor_ids, current_actor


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
