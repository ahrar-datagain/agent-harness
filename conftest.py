"""Default identity isolation for both packages/**/tests and the integration tests, and the rule that no
test runs a ticket program that is not a stand-in of its own."""

import os
import shutil
import tempfile
from pathlib import Path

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


@pytest.fixture(autouse=True)
def no_ticket_program_outside_the_test_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No test runs a ticket program that lies outside the run's temporary folders.

    A stand-in a test made is under them and passes; a program that cannot be run at all is nobody's and
    passes too. Anything else is somebody's real program, signed in or not. Two things keep it out:

    - A program named for the whole shell (`HARNESS_COLOPHON_BIN` exported by a person) is not passed on
      to the test or to any process the test starts.
    - A test that would still run one, named by an argument or found by a later change that reopens the
      path, fails at that call instead of waiting for someone to notice.
    """
    from harness_core import colophon_tickets

    resolve = colophon_tickets.resolve_binary
    own = (
        tmp_path_factory.getbasetemp().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    )

    def somebodys(named: str | None) -> bool:
        program = shutil.which(named) if named else None
        return bool(program) and not any(
            Path(program).resolve().is_relative_to(folder) for folder in own
        )

    if somebodys(os.environ.get("HARNESS_COLOPHON_BIN")):
        monkeypatch.delenv("HARNESS_COLOPHON_BIN")

    def checked(explicit: str | None = None) -> str | None:
        found = resolve(explicit)
        if somebodys(found):
            pytest.fail(
                "this test would run a ticket program outside the test run's own folders. "
                "Name a stand-in with HARNESS_COLOPHON_BIN or the binary argument.",
                pytrace=False,
            )
        return found

    monkeypatch.setattr(colophon_tickets, "resolve_binary", checked)
