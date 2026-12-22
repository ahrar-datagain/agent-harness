"""Default identity isolation for both packages/**/tests and the integration tests, and the rule that no
test runs a ticket program that is not a stand-in of its own."""

import os
import shutil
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
    """No test runs a ticket program that lies outside the folder pytest made for this run.

    A stand-in a test made is under that folder and is the run's own. The system's temporary folder is
    everybody's, so it is not. Two things keep everything else out:

    - Whatever `HARNESS_COLOPHON_BIN` held when the run was started is not passed on to a test, or to
      any process a test starts, unless it names something under the run's own folder. It makes no
      difference whether it can be run, or has spaces around it: a test never depends on the shell that
      started the run.
    - A test that would still run a program from elsewhere, named by an argument or found by a later
      change that reopens the path, fails at that call instead of waiting for someone to notice. A name
      that cannot be run at all is nobody's program, and passes.
    """
    from harness_core import colophon_tickets

    resolve = colophon_tickets.resolve_binary
    own = tmp_path_factory.getbasetemp().resolve()

    def of_this_run(named: str) -> bool:
        try:
            return Path(named).resolve().is_relative_to(own)
        except OSError:
            return False

    def somebodys(named: str | None) -> bool:
        program = shutil.which(named) if named else None
        return bool(program) and not of_this_run(program)

    inherited = os.environ.get("HARNESS_COLOPHON_BIN")
    # Read as `resolve_binary` reads it: without the spaces around it.
    if inherited is not None and not of_this_run(inherited.strip()):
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
