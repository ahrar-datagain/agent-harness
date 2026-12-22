"""Default identity isolation for both packages/**/tests and the integration tests, and the rules that no
test reaches the state of the machine it runs on, or a ticket program that is not a stand-in of its own."""

import itertools
import os
import shutil
import sys
from collections.abc import Generator
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

HOME = Path.home()
# Downloaded programs only. Without them a test would fetch each of them again.
CACHES = {
    "UV_CACHE_DIR": "uv",
    "PYRIGHT_PYTHON_CACHE_DIR": "pyright-python",
    "PLAYWRIGHT_BROWSERS_PATH": "ms-playwright",
}


def _folder(variable: str, default: str) -> Path:
    return Path(os.environ.get(variable) or HOME / default)


_CACHE = _folder("XDG_CACHE_HOME", ".cache")
_T3 = _folder("T3CODE_HOME", ".t3")
MACHINE = tuple(
    str(folder)
    for folder in (
        _folder("XDG_STATE_HOME", ".local/state") / "agent-harness",
        _folder("XDG_CONFIG_HOME", ".config") / "agent-harness",
        _folder("XDG_DATA_HOME", ".local/share") / "agent-harness",
        _T3 / "userdata",
        _T3 / "caches",
    )
)
_WATCHED = {
    "open",
    "sqlite3.connect",
    "os.listdir",
    "os.scandir",
    "os.mkdir",
    "os.rename",
    "os.remove",
}
_reached: list[str] = []


def _path(value: object) -> str:
    if isinstance(value, os.PathLike):
        value = os.fspath(value)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
    if isinstance(value, bytes):
        value = os.fsdecode(value)
    if not isinstance(value, str):
        return ""
    return unquote(urlsplit(value).path) if value.startswith("file:") else value


def _keep_out(event: str, args: tuple[object, ...]) -> None:
    """Refuse before the call, so that even a test that does this leaves no trace."""
    if event not in _WATCHED:
        return
    for name in map(_path, args[:2]):
        if name.startswith(MACHINE):
            _reached.append(name)
            raise PermissionError(f"a test reached for {name}")


def pytest_configure(config: pytest.Config) -> None:
    sys.addaudithook(_keep_out)
    config.addinivalue_line(
        "markers",
        "ambient_agent_identity: explicitly use the test runner's real agent identity",
    )


_count = itertools.count()


@pytest.fixture(autouse=True)
def no_state_of_this_machine(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Generator[None]:
    """Every test starts with an empty home of its own, and keeps out of the machine's.

    `HOME` moves and the `XDG_*` folders and `T3CODE_HOME` are unset, so a test that then
    sets any one of them gets what it expects, whatever the shell had set. A process that a
    test starts inherits this. If the test process itself still reaches for the harness's or
    T3's real files, by an absolute path or the password database, the call is refused and
    the test fails with one line, also when the code under test hides the refusal.
    """
    home = tmp_path_factory.getbasetemp() / "homes" / str(next(_count))
    home.mkdir(parents=True)
    for key in tuple(os.environ):
        if key == "T3CODE_HOME" or (
            key.startswith("XDG_") and key not in ("XDG_RUNTIME_DIR", "XDG_DATA_DIRS")
        ):
            monkeypatch.delenv(key)
    for key, folder in CACHES.items():
        if key not in os.environ:
            monkeypatch.setenv(key, str(_CACHE / folder))
    monkeypatch.setenv("HOME", str(home))
    _reached.clear()
    yield
    if _reached:
        pytest.fail(
            f"this test reached for {_reached[0]}, which belongs to the machine it runs on. "
            "Give the code under test a folder of the test's own.",
            pytrace=False,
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
