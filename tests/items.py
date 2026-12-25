"""Terminal work decisions on local temporary repositories, without remote ticket calls."""

import pytest

from harness_core import (
    colophon_tickets,
    paths,
)


@pytest.fixture
def config(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> paths.HarnessPaths:
    def offline(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(False, False, False, reason="offline")

    monkeypatch.setattr(colophon_tickets, "whoami", offline)
    return paths.resolve()
