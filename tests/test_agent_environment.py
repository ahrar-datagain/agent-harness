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
