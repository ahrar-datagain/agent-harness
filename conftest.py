"""Default identity isolation for both packages/**/tests and the integration tests, and the rules that no
test reaches the state of the machine it runs on, or a ticket program that is not a stand-in of its own."""

import itertools
import os
import pwd
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Collection, Generator, Mapping
from contextlib import suppress

# The guard below calls these by their own names, and nothing that looks them up in `os` again, as
# `os.path.realpath` does. A test that replaces one of them there, to count or to break the calls of
# the code under test, neither sees the guard nor blinds it.
from os import PathLike, fspath, getcwd, lstat, readlink, stat, stat_result
from os.path import normpath
from pathlib import Path
from stat import S_ISDIR, S_ISLNK
from typing import cast
from urllib.parse import unquote, urlsplit

import pytest

HOME = Path.home()
DAY_S = 24 * 60 * 60
# Downloaded programs only. Without them a test would fetch each of them again.
CACHES = {
    "UV_CACHE_DIR": "uv",
    "PYRIGHT_PYTHON_CACHE_DIR": "pyright-python",
    "PLAYWRIGHT_BROWSERS_PATH": "ms-playwright",
}


# Where a program finds itself that was started without `HOME`.
_NO_HOME = pwd.getpwuid(os.geteuid()).pw_dir
_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache")
# Each variable that names a folder, the usual one below the home, and what in it is real.
_PLACES = (
    ("XDG_STATE_HOME", ".local/state", ("agent-harness",)),
    ("XDG_CONFIG_HOME", ".config", ("agent-harness",)),
    ("XDG_DATA_HOME", ".local/share", ("agent-harness",)),
    ("T3CODE_HOME", ".t3", ("userdata", "caches")),
)


def _state(home: object, env: Mapping[str, str]) -> list[str]:
    """What the harness and T3 use as theirs in this environment."""
    return [
        f"{env.get(variable) or f'{home}/{usual}'}/{part}"
        for variable, usual, parts in _PLACES
        for part in parts
    ]


# The usual folders of both homes, and those that the shell of this run names instead. As written and
# with every link followed, so that neither way in is missed.
_REAL: tuple[tuple[object, Mapping[str, str]], ...] = (
    (HOME, {}),
    (_NO_HOME, {}),
    (HOME, os.environ),
)
MACHINE = tuple(
    {
        f(folder) + os.sep
        for home, env in _REAL
        for folder in _state(home, env)
        for f in (os.path.abspath, os.path.realpath)
    }
)
# The harness's settings in each of them. A run with a home of its own has to notice a change of the real ones too.
SETTINGS = {
    Path(env.get("XDG_CONFIG_HOME") or f"{home}/.config", "agent-harness").absolute()
    for home, env in _REAL
}
# A program that a test starts is not watched, so what counts is what it is given: its name, its environment, and the
# folder it starts in, if that is not the one of the test.
_STARTED: dict[str, tuple[int, int, int | None]] = {
    "subprocess.Popen": (0, 3, 2),
    "os.posix_spawn": (0, 2, None),
    "os.exec": (0, 2, None),
}
# These only speak to the manager of services, and that gives a service the real home whatever a test has set. Only a scope runs
# with what it is given, as any other program.
_TO_THE_MANAGER = ("systemctl", "systemd-run")
# Which arguments are paths, each with the argument that holds the folder it is relative to.
# `open` does not tell that folder, so a file opened below an open folder is not seen.
_WATCHED: dict[str, tuple[tuple[int, int | None], ...]] = {
    **dict.fromkeys(
        ("open", "sqlite3.connect", "os.listdir", "os.scandir", "os.chdir"),
        ((0, None),),
    ),
    **dict.fromkeys(
        ("os.truncate", "os.setxattr", "os.removexattr", "os.getxattr", "os.listxattr"),
        ((0, None),),
    ),
    "os.mkdir": ((0, 2),),
    "os.rmdir": ((0, 1),),
    "os.remove": ((0, 1),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.utime": ((0, 3),),
    "os.rename": ((0, 2), (1, 3)),
    "os.link": ((0, 2), (1, 3)),
    # What a link points to is only text. Whoever follows it is seen then.
    "os.symlink": ((1, 2),),
}
_ENCODING = (sys.getfilesystemencoding(), sys.getfilesystemencodeerrors())
_reached: list[str] = []
# Where a folder leads, and which one it was: its device and its number there.
_folders_seen: dict[str, tuple[str, int, int]] = {}


def _text(value: object) -> str:
    """A name or a path as text, or nothing if it is neither."""
    if isinstance(value, PathLike):
        value = fspath(value)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
    if isinstance(value, bytes):
        value = value.decode(*_ENCODING)
    return value if isinstance(value, str) else ""


def _path(value: object, folder: object) -> str:
    """The absolute path that a call names, as it is written, or nothing if it names none."""
    value = _text(value)
    if not value:
        return ""
    if value.startswith("file:"):
        value = unquote(urlsplit(value).path)
    if value.startswith("/"):
        return value
    if isinstance(folder, int) and folder >= 0:
        return f"/proc/self/fd/{folder}/{value}"
    try:
        return f"{getcwd()}/{value}"
    except OSError:
        return ""  # the folder is gone, and the call finds nothing either


def _which(info: stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _leads_to(path: str, left: list[None]) -> str:
    """Where a path leads with every link followed. `left` has one item for each link that may still be followed.

    Almost every file is opened in a folder that was looked at before, so folders are remembered. A test or a program
    that it has started can put a link in the place of one at any time. So each time it is asked whether the path still
    leads to that folder, and whether that folder still stands where it was."""
    # Folders can stand in each other by the thousand, so only a link starts this anew.
    folder, names = "", list[str]()
    while path:
        if (known := _folders_seen.get(path)) is not None:
            try:
                if _which(stat(path)) == known[1:] == _which(lstat(known[0])):
                    folder = known[0]
                    break
            except OSError:
                pass
            # Another thread can have found the same.
            _folders_seen.pop(path, None)
        path, _, name = path.rpartition("/")
        names.append(name)
    while names:
        name = names.pop()
        path += f"/{name}"
        if name in ("", "."):
            continue
        above = folder
        if name == "..":
            folder = above.rpartition("/")[0]
            continue
        folder = f"{above}/{name}"
        try:
            info = lstat(folder)
            if S_ISLNK(info.st_mode):
                # Without any left it is a circle, which the call refuses as well.
                if left:
                    left.pop()
                    target = readlink(folder)
                    folder = _leads_to(
                        target if target.startswith("/") else f"{above}/{target}", left
                    )
            # What stands behind the number of an open file changes from one moment to the next.
            elif S_ISDIR(info.st_mode) and not folder.startswith("/proc/"):
                _folders_seen[path] = (folder, *_which(info))
        except OSError, ValueError:
            pass  # it does not exist, or not yet
    return folder


def _refuse(name: str, how: str = "") -> None:
    # As it is written too: a link on the way may lead out of the folder again.
    for path in (normpath(name), _leads_to(name, [None] * 40)):
        if f"{path}/".startswith(MACHINE):
            _reached.append(path + how)
            raise PermissionError(f"a test reached for {path}{how}")


def _keep_out(event: str, args: tuple[object, ...]) -> None:
    """Refuse before the call, so that even a test that does this leaves no trace."""
    if event in _STARTED:
        program, env, folder = (
            None if at is None else args[at] for at in _STARTED[event]
        )
        name = _text(program).rpartition("/")[2]
        stands = _path(folder or ".", None)
        _refuse(stands, f" ({name} was started there)")
        pairs = cast(Mapping[object, object], os.environ if env is None else env)
        given = {_text(key): _text(value) for key, value in pairs.items()}
        home = given.get("HOME")
        # Git asks `HOME` alone. Without it, it finds no home at all.
        scope = "--scope" in cast(Collection[object], args[1])
        if (name in _TO_THE_MANAGER and not scope) or (name == "git" and not home):
            return
        for path in _state(home or _NO_HOME, given):
            # One that is relative is meant from where the program stands.
            path = path if path.startswith("/") else f"{stands}/{path}"
            _refuse(path, f" (through {name}, started without folders of its own)")
        return
    watched = _WATCHED.get(event)
    if watched is None:
        return
    if len(_folders_seen) > 50_000:
        _folders_seen.clear()
    for at, base in watched:
        name = _path(args[at], args[base] if base is not None else None)
        if name:
            _refuse(name)


def _fail_if_reached() -> None:
    if not _reached:
        return
    path = _reached[0]
    _reached.clear()
    pytest.fail(
        f"this test reached for {path}, which belongs to the machine it runs on. "
        "Give the code under test a folder of the test's own.",
        pytrace=False,
    )


_settings: dict[str, tuple[int, int] | None] = {}
_TENDED = "vault-tend.json"


def _last_change(path: str) -> tuple[int, int] | None:
    """When a file changed last, and its size. To ask for that is no reach for what is in it."""
    try:
        info = lstat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _leave_the_home_of_this_machine(home: Path) -> None:
    for key in tuple(os.environ):
        if key == "T3CODE_HOME" or (
            key.startswith("XDG_") and key not in ("XDG_RUNTIME_DIR", "XDG_DATA_DIRS")
        ):
            del os.environ[key]
    for key, folder in CACHES.items():
        os.environ.setdefault(key, str(_CACHE / folder))
    os.environ["HOME"] = str(home)
    # A run on another machine forbids it, so that the source stays as it was. Then each `harness` that a test starts would
    # compile all of the program anew, which costs it a second. So it is kept outside the source, for all of this run.
    os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
    os.environ["PYTHONPYCACHEPREFIX"] = sys.pycache_prefix = f"{home}/compiled"
    sys.dont_write_bytecode = False


def _refuse_too_many() -> None:
    """The 101st test file runs nothing, and neither does one that is too long."""
    at = Path(__file__).parent / "tests" / "limits.py"
    if said := runpy.run_path(str(at))["wrong"](at.parents[1]):
        raise pytest.UsageError("\n".join(said))


def pytest_configure(config: pytest.Config) -> None:
    _refuse_too_many()
    # Before any test file is imported, because importing one runs its code.
    shell = dict(os.environ)
    home = tempfile.TemporaryDirectory(prefix="harness-tests-")

    def restore() -> None:
        os.environ.clear()
        os.environ.update(shell)
        home.cleanup()

    config.add_cleanup(restore)
    for folder in SETTINGS:
        for path in (folder, *folder.rglob("*")):
            # Every five minutes the timer of the vault writes there what it has looked at, and then its folder is new as well.
            if path.name != _TENDED and not (path / _TENDED).exists():
                _settings[str(path)] = _last_change(str(path))
    _leave_the_home_of_this_machine(Path(home.name))
    sys.addaudithook(_keep_out)
    config.addinivalue_line(
        "markers",
        "ambient_agent_identity: explicitly use the test runner's real agent identity",
    )


DISK = Path("/var/tmp")
_DISK_FOLDER = "harness-on-disk-"
_on_disk = pytest.StashKey[Path]()
# Found before a test changes `PATH`.
_CHMOD, _RM = (shutil.which(name) or name for name in ("chmod", "rm"))


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """For a test marked `on_disk`, a folder on the disk also where temporary files are kept in memory.

    `harness run --temp-in-memory` does that. A volume in memory never gives the number of a removed file to a new one,
    so whoever has to tell the two apart has nothing to show there. It is also small: some commands refuse to work with
    so little free room.
    """
    if not (request.node.get_closest_marker("on_disk") and _in_memory(tmp_path)):
        return tmp_path
    stash = request.config.stash
    if _on_disk not in stash:
        mine = stash[_on_disk] = Path(tempfile.mkdtemp(prefix=_DISK_FOLDER, dir=DISK))
        # Only at the end, as pytest does with its own, when no test has anything replaced any more.
        request.config.add_cleanup(lambda: _remove(mine))
        for left in DISK.glob(f"{_DISK_FOLDER}*"):
            _clear(left, mine)
    return Path(tempfile.mkdtemp(prefix="test-", dir=stash[_on_disk]))


@pytest.fixture(autouse=True)
def no_proof_in_memory(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Who asks a volume in memory whether it uses numbers again hears no, and some code then goes on without the proof.

    So a test without the marker would pass there and show less. It fails instead. A process that it starts is not seen.
    """
    if request.node.get_closest_marker("on_disk"):
        return
    if not _in_memory(tmp_path_factory.getbasetemp()):
        return
    from harness_core.skills import ownership

    asked = ownership.stable_identity

    def checked(scratch: Path, mode: str = "copy") -> bool | None:
        if _in_memory(scratch):
            pytest.fail("this test needs the marker on_disk", pytrace=False)
        return asked(scratch, mode)

    monkeypatch.setattr(ownership, "stable_identity", checked)


def _in_memory(folder: Path) -> bool:
    """Whether this folder is on a volume in memory. That can be `/tmp` too. A Mac has no such list, and none of them."""
    device = folder.stat().st_dev
    number, mounts = (
        f"{os.major(device)}:{os.minor(device)}",
        Path("/proc/self/mountinfo"),
    )
    rows = mounts.read_text().splitlines() if mounts.exists() else ()
    return any(row.split()[2] == number and " - tmpfs " in row for row in rows)


def _clear(left: Path, mine: Path) -> None:
    """Remove what a run that was killed a day ago has left.

    Another run may do the same, and anybody may put something there, also a link. So it is moved into our own folder
    first, where nobody exchanges it any more.
    """

    def old() -> bool:
        info = left.lstat()
        ours = info.st_uid == os.geteuid() and S_ISDIR(info.st_mode)
        return ours and time.time() - info.st_mtime > DAY_S

    with suppress(OSError):
        if old():
            left = left.rename(mine / f"left-{left.name}")
            if old():
                _remove(left)


def _remove(folder: Path) -> None:
    """By programs of the system: the guard above would look at each file, and follow each link that leads in a circle."""
    # Some tests take the right to write from a folder. Without it, nobody can empty it.
    for program, *how in ((_CHMOD, "-R", "u+rwX"), (_RM, "-rf")):
        subprocess.run([program, *how, folder], check=False, capture_output=True)


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    report = yield
    try:
        _fail_if_reached()
    except pytest.fail.Exception as exc:
        report.outcome = "failed"
        report.longrepr = str(exc)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup() -> Generator[None]:
    try:
        return (yield)
    finally:
        _fail_if_reached()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call() -> Generator[None]:
    try:
        return (yield)
    finally:
        _fail_if_reached()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown() -> Generator[None]:
    try:
        return (yield)
    finally:
        _fail_if_reached()


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session: pytest.Session) -> Generator[None]:
    """Nothing is left to report a refusal after the last test, so the run itself fails."""
    try:
        return (yield)
    finally:
        try:
            _fail_if_reached()
        except pytest.fail.Exception as exc:
            session.config.get_terminal_writer().line(f"\n{exc}", red=True)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        # The net below all this, for what no test process sees, such as a service. Hardly anything else
        # writes there, so a person looks, even if it was somebody else.
        if changed := [
            path for path, was in _settings.items() if _last_change(path) != was
        ]:
            session.config.get_terminal_writer().line(
                f"\nChanged while these tests ran: {', '.join(changed)}. These are the settings of this "
                "machine. Look now whether a test did it.",
                red=True,
            )
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


_count = itertools.count()


@pytest.fixture(autouse=True)
def no_state_of_this_machine(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Every test starts with an empty home of its own, and keeps out of the machine's.

    `HOME` moves and the `XDG_*` folders and `T3CODE_HOME` are unset, so a test that then
    sets any one of them gets what it expects, whatever the shell had set. A process that a
    test starts inherits this. If the test process itself still reaches for the harness's or
    T3's real files, by an absolute or relative path, a link or the password database, the
    call is refused and the test fails with one line, also when the code under test hides
    the refusal. The same holds while the test files are imported and after the last test.

    A program is refused too if a test starts it without `HOME`, in one of these folders or
    with one of them: without `HOME` it finds the real home in the password database.

    This finds mistakes. It is no wall: what a program does that a test has started is not
    seen, Python does not tell when a file's status is read, and `open` does not tell which
    open folder a name is relative to. If the harness's settings on this machine change
    during a run, the run fails at its end.
    """
    home = tmp_path_factory.getbasetemp() / "homes" / str(next(_count))
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))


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
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """No test runs a ticket program that lies outside the folder pytest made for this run, and its one on the disk.

    A stand-in a test made is under one of them and is the run's own. The system's temporary folder is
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
    own = tmp_path_factory.getbasetemp()

    def of_this_run(named: str) -> bool:
        # The one on the disk is made for the first test that needs it.
        folders = (own, request.config.stash.get(_on_disk, own))
        try:
            return any(
                Path(named).resolve().is_relative_to(f.resolve()) for f in folders
            )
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
