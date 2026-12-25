"""What is on wherever the harness is installed, without anybody switching it on. Every installation ends with it.

A part that is there already is not changed. What somebody has decided stays: hooks that are switched off for a whole agent, an
entry that Codex has asked a person about, and every file that is not ours. What could not be put there is said with the reason,
and the next installation tries it again."""

import io
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import (
    AbstractContextManager,
    redirect_stderr,
    redirect_stdout,
    suppress,
)
from functools import partial
from pathlib import Path
from typing import Final, NamedTuple
from zoneinfo import ZoneInfo

from harness_core import (
    desk,
    disk_night,
    files,
    git_packs,
    history_night,
    history_state,
    installation,
    neighbours,
    paths,
    shared,
    shared_service,
    threads,
    user_timer,
    who_hears,
)
from harness_core.errors import HarnessError, render
from harness_core.guard import settings

from . import compact, hooks, review_hooks, roster_versions
from .guard import PROBLEMS

_PROJECT: Final = "agent-harness"
"""As T3 calls the project whose lead answers for the installations."""
_SILENT: Final = "systemd for this user gave no answer, or said no"
_WORDS: Final = {
    "machine_unnamed": f"{shared.NO_NAME}. This is tried again each night",
    "no_scheduler": _SILENT,
    "history_zone_unset": "nobody knows in which time zone a day ends here, because history.toml has no time_zone",
    "git_settings_closed": f"your Git settings are a link or can't be written, so please run `{git_packs.SET}` yourself",
}
_FEATURES: Final[tuple[review_hooks.Feature, ...]] = (
    "radar",
    "waiting",
    "scale",
    "handed",
)


def _quiet(do: Callable[[], object]) -> tuple[object, str]:
    """What it returns, and the last line that it would have shown to a person."""
    said = io.StringIO()
    with redirect_stdout(said), redirect_stderr(said):
        done = do()
    return done, next(reversed(said.getvalue().splitlines()), "")


def _why(exc: BaseException) -> str:
    """Without the path of a file or a name, because it goes to the desk of a lead on another machine."""
    if isinstance(exc, settings.Edited):
        return "somebody has changed an entry of ours there, or put it there twice"
    return str(exc) if isinstance(exc, settings.Unsafe) else render(exc)


def _shut_off(file: Path) -> bool:
    """Whether a person has switched off all hooks in these settings. That stays, and nothing is missing then."""
    with suppress(OSError, ValueError, AttributeError):
        return json.loads(file.read_text("utf-8-sig")).get("disableAllHooks") is True
    return False


def _hooks(config: paths.HarnessPaths) -> Iterator[str]:
    """The entries of each agent that is set up here, also of each account that T3 has for Antigravity."""
    for home in hooks.destinations(config):
        acp = home.name.startswith("T3 Antigravity ")
        if home.provider == "antigravity" and not acp:
            continue
        for feature in _FEATURES:
            try:
                build = partial(review_hooks.entry, feature)
                # Another word in an entry of Codex, and a person would have to approve it again. The doctor says what differs,
                # and what is not approved yet.
                if _shut_off(home.path):
                    break
                good, why = _quiet(partial(review_hooks.for_home, feature, build, config, home.path, "add", False, acp=acp, approved_stay=True))  # fmt: skip
            except PROBLEMS as exc:
                good, why = False, _why(exc)
            if not good:
                yield f"hooks of {home.name}, {feature}: {why}"
        if home.provider == "claude":
            code, why = 0, ""
            if not _shut_off(home.path):
                code, why = _quiet(partial(compact.run, ["add", "--agent", "claude"]))
            if code:
                yield f"hooks of {home.name}, compact: {why}"
            try:
                settings.fill_in(home.path, config.ensure_state_dir(config.state / "always"), "autoCompactWindow", compact.WINDOW)  # fmt: skip
            except PROBLEMS as exc:
                yield f"when {home.name} sums up: {_why(exc)}"


def _zone() -> str:
    """The time zone of this machine by its name. Once there is a text it can't change, so nobody guesses here."""
    name = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
    with suppress(OSError):
        name = name or Path("/etc/timezone").read_text().strip()
    # Some machines name it below another folder of the same table, such as `posix`.
    for one in (name, name.partition("/")[2]):
        with suppress(OSError, ValueError, KeyError):
            return ZoneInfo(one).key
    if os.path.lexists("/etc/localtime"):
        raise HarnessError("history_zone_unset")
    return "UTC"


def _text() -> None:
    """The day of the daily text ends where this machine says, unless somebody has named another place. It is written down,
    because it can't change any more once there is a text. A file that is there belongs to whoever has written it."""
    config = paths.resolve()
    file = config.history_toml
    if not os.path.lexists(file):
        config.ensure_config_dir(file.parent)
        files.atomic_write(file, f'time_zone = "{_zone()}"\nreaders = ["any"]\n'.encode())  # fmt: skip
    history_state.settings()
    history_night.apply()


def _commits(config: paths.HarnessPaths) -> None:
    """Only where the settings name another machine that has the commits of all, or one that gets a copy."""
    if shared.ways(config) and not neighbours.name_here(config.state):
        raise HarnessError("machine_unnamed")
    if shared.goal(config):
        shared_service.apply()


def _runs(config: paths.HarnessPaths) -> Iterator[str]:
    """What systemd starts. A Mac has another program for that, and there nothing of it is missing."""
    if sys.platform != "linux":
        return
    try:
        user_timer.systemctl("daemon-reload")
    except HarnessError:
        # Without it nothing is written, or files would lie there that nobody starts, and every session would hear of them.
        yield f"the timers for the disk and the daily text, and the service for commits: {_SILENT}"
        return
    parts: dict[str, Callable[[], None]] = {
        "disk, every hour": disk_night.apply,
        "daily text": _text,
        "commits to one place": partial(_commits, config),
    }
    yield from _each(parts)


def _each(parts: dict[str, Callable[[], None]]) -> Iterator[str]:
    for name, put_there in parts.items():
        try:
            put_there()
        except Exception as exc:
            # Whatever is wrong with one of them, the others come all the same.
            why = _WORDS.get(exc.code, "") if isinstance(exc, HarnessError) else ""
            yield f"{name}: {why or render(exc)}"


def models() -> list[str]:
    """Read from T3 which version of each model line has worked here. Without T3 there is nothing to read."""
    if not threads.machine():
        return []
    code, why = _quiet(partial(roster_versions.run, ["upgrade"]))
    return [f"model versions: {why}"] if code else []


def _tell(config: paths.HarnessPaths, missing: list[str]) -> None:
    """It lies on the desk of whoever leads the harness, as something that can't wait, until a later run finds nothing missing.
    From there it goes the way of every thread that is stuck, also to another machine. Without T3 only the last line of the
    installation says it."""
    if not (here := threads.machine()):
        return
    now, mine = time.time(), (here, "harness-installation")
    world = desk.world(config.state, here)
    old = [one for one in world.asks if one.sender == mine and not one.over]
    name = neighbours.name_here(config.state) or os.uname().nodename
    why = ""
    if missing:
        begins = f"Not on after the installation on {name}: "
        ends = f"{f' and {len(missing) - 1} more' * (len(missing) > 1)}. All of it, and to try again: harness skills install"
        room = desk.LETTERS - len(begins + ends)
        try:
            why = desk.clean(f"{begins}{missing[0][:room]}{ends}", "it")
        except HarnessError:
            why = f"Something is not on after the installation on {name}. To see it: harness skills install"
        # Whoever works on this repository and of whom nobody knows who leads them: the harness finds the lead for them.
        world.projects[mine] = _PROJECT
    whom = who_hears.of(world, mine).whom if why else None
    if why and not whom:
        # Nobody leads it as far as this machine knows. It would go to the owner. It is tried again each night.
        return
    if [one.text for one in old] == [why] * bool(why):
        return
    with desk.writing(config.state) as db:
        db.executemany("UPDATE desk_asks SET over = ? WHERE id = ?", [(now, one.id) for one in old])  # fmt: skip
    if whom:
        desk.say(config.state, mine, whom, "THE INSTALLATION", now, asks={desk.STUCK: (why, "")})  # fmt: skip
    desk.spread(config.state, now)


def _one_at_a_time(
    config: paths.HarnessPaths, wait_s: float
) -> AbstractContextManager[None]:
    mark = installation.finished(config)
    config.ensure_state_dir(mark.parent)
    return files.exclusive_lock(mark.with_name("lock"), timeout_s=wait_s)


class Ended(NamedTuple):
    missing: list[str]
    # What is there and doesn't run before a person has said yes.
    waits: list[str]


def put(config: paths.HarnessPaths, wait_s: float = 120) -> Ended | None:
    """Put everything there, and say what is missing and why. None if this isn't the installed harness: a checkout, a test
    and a trial change nothing on this machine. Of two at the same moment the second waits, and finds all of it there."""
    if not installation.runs_from_installed(config, Path(__file__)):
        return None
    with _one_at_a_time(config, wait_s):
        return _put(config)


def _put(config: paths.HarnessPaths) -> Ended:
    git = {"Git keeps what is fetched": git_packs.keep}
    # A change that was cut off stops all others in that file, until the one that it belongs to has had its turn.
    hooks_ = [*_hooks(config)] and [*_hooks(config)]
    # Asked only now, because each new entry can have moved another one, and Codex knows them by their place.
    rows = [one for one in review_hooks.inspect_runtime_hooks(config)[0] if one.state == "you" and any(f".{who}." in one.code for who in review_hooks.ASKS_A_PERSON)]  # fmt: skip
    said = {one.note: [f"{row.message} {row.next}" for row in rows if row.note == one.note] for one in rows}  # fmt: skip
    missing = [*hooks_, *said.get(False, []), *_each(git), *_runs(config), *models()]
    mark = installation.finished(config)
    files.atomic_write(mark, "\n".join(missing).encode())
    with suppress(HarnessError, OSError, sqlite3.Error):
        _tell(config, missing)
    return Ended(missing, said.get(True, []))


def show(config: paths.HarnessPaths) -> bool:
    """The same at the end of an installation, for whoever reads it. Returns whether something is missing."""
    try:
        ended = put(config)
    except HarnessError as exc:
        ended = Ended([f"another installation is at work here, or something is wrong: {render(exc)}"], [])  # fmt: skip
    if ended is None:
        return False
    for home in hooks.destinations(config):
        if _shut_off(home.path):
            print(f"Left off: the hooks of {home.name}, because a person has switched off all of them.")  # fmt: skip
    for one in ended.waits:
        print(f"Waits for a person: {one}")
    print("\n".join(f"Not on: {one}" for one in ended.missing) or "On: everything that belongs to the harness.")  # fmt: skip
    return bool(ended.missing)


def nightly(config: paths.HarnessPaths) -> None:
    """What the timer of the disk calls once a night, when nobody needs the machine. What was missing is tried once more."""
    with suppress(FileNotFoundError):
        if installation.finished(config).read_bytes():
            put(config)
            return
    models()


def alone() -> None:
    """The same from the start of a session, if an installation ended before it came to this. Of several only one does it."""
    config = paths.resolve()
    with _one_at_a_time(config, 0):
        if installation.unfinished(config):
            _put(config)
