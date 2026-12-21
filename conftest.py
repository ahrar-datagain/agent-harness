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
    from harness_core.actor import AGENT_ENVIRONMENT

    for key in AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
