"""Default identity isolation for both packages/**/tests and the integration tests."""

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "ambient_agent_identity: explicitly use the test runner's real agent identity",
    )


@pytest.fixture(autouse=True)
def isolate_agent_identity(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.node.get_closest_marker("ambient_agent_identity") is not None:
        return
    from harness_core.actor import native_markers

    for key in (
        "T3CODE_THREAD_ID",
        "T3CODE_ENVIRONMENT_ID",
        "T3CODE_PROVIDER_INSTANCE_ID",
        "T3CODE_HOME",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "ANTIGRAVITY_HOME",
        "CODEX_SUBAGENT_ID",
        "CLAUDE_CODE_SUBAGENT_ID",
        "CLAUDE_CODE_AGENT_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        *(key for key, _ in native_markers()),
    ):
        monkeypatch.delenv(key, raising=False)
