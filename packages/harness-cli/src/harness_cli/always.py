import io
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
from functools import cache, partial
from hashlib import sha256
from pathlib import Path
from typing import Final, NamedTuple
from zoneinfo import ZoneInfo

from harness_core import (
    copies_night,
    desk,
    disk_night,
    files,
    git_packs,
    history_night,
    history_state,
    installation,
    live,
    neighbours,
    paths,
    processes,
    rules_look,
    selection,
    shared,
    shared_service,
    threads,
    ticket_stays,
    typescript,
    user_timer,
    vault_over,
    version_there,
    versions,
    who_hears,
)
from harness_core.errors import HarnessError, render
from harness_core.guard import settings
from harness_core.guard.settings import PROBLEMS
from harness_core.numbers import night

from . import compact, hooks, listener, review_hooks, vault

_SILENT: Final = "systemd or launchd for this user gave no answer, or said no"
_WORDS: Final = {
    **{code: said for code, said in vault.SAYS.items() if "{" not in said},
    "vault_not_opened": "something in it can't be opened. `harness vault come-over` names it",
    "machine_unnamed": f"{shared.NO_NAME}. This is tried again each night",
    "no_scheduler": _SILENT,
    "model_versions_unit_foreign": "a file was changed by hand and was left in place",
    "model_versions_run_at_work": "the service is still running",
    "model_versions_timer_on": "the timer is still enabled or active",
    "listener_silent": "it was started and does not answer. See: harness listener",
    "history_zone_unset": "nobody knows in which time zone a day ends here, because history.toml has no time_zone",
    "typescript_not_fetched": "TypeScript could not be fetched from registry.npmjs.org. This is tried again each night",
    "typescript_not_genuine": "what came as TypeScript is not the version that was tried here, so it was thrown away",
    "typescript_not_for_this_machine": "TypeScript has no program here for this kind of machine",
    "git_settings_closed": f"your Git settings are a link or can't be written, so please run `{git_packs.SET}` yourself",
}


def _quiet(do: Callable[[], object]) -> tuple[object, str]:
    said = io.StringIO()
    with redirect_stdout(said), redirect_stderr(said):
        done = do()
    return done, next(reversed(said.getvalue().splitlines()), "")


def _hooks(config: paths.HarnessPaths) -> Iterator[str]:
    build = partial(review_hooks.entry, "waiting")
    for home in review_hooks.active_homes(config):
        if review_hooks.shut_off(home.path):
            continue
        try:
            good, why = _quiet(
                partial(review_hooks.for_home, "waiting", build, config, home.path, "add", False, acp=home.provider == "antigravity", approved_stay=True)
            )
        except PROBLEMS as exc:
            good, why = False, review_hooks.why(exc)
        if not good:
            yield f"hooks of {home.name}, waiting: {why}"
        if home.provider == "claude":
            try:
                settings.fill_in(home.path, config.ensure_state_dir(config.state / "always"), "autoCompactWindow", compact.WINDOW)
            except PROBLEMS as exc:
                yield f"when {home.name} sums up: {review_hooks.why(exc)}"


def _loss(config: paths.HarnessPaths) -> Iterator[str]:
    build = partial(review_hooks.entry, "loss")
    for home in review_hooks.active_homes(config):
        if review_hooks.shut_off(home.path):
            continue
        try:
            good, why = _quiet(
                partial(
                    review_hooks.for_home,
                    "loss",
                    build,
                    config,
                    home.path,
                    "add",
                    False,
                    acp=home.provider == "antigravity",
                    approved_stay=True,
                )
            )
        except PROBLEMS as exc:
            good, why = False, review_hooks.why(exc)
        if not good:
            yield f"hooks of {home.name}, uncommitted work: {why}"


def _listener(config: paths.HarnessPaths, pending: list[hooks.Destination]) -> Iterator[str]:
    try:
        yield from listener.put(config, pending)
    except Exception as exc:
        why = _WORDS.get(exc.code, "") if isinstance(exc, HarnessError) else ""
        yield f"the listener for all hooks: {why or render(exc)}"


def _zone() -> str:
    name = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
    with suppress(OSError):
        name = name or Path("/etc/timezone").read_text().strip()
    for one in (name, name.partition("/")[2]):
        with suppress(OSError, ValueError, KeyError):
            return ZoneInfo(one).key
    if os.path.lexists("/etc/localtime"):
        raise HarnessError("history_zone_unset")
    return "UTC"


def _text() -> None:
    config = paths.resolve()
    file = config.history_toml
    if not os.path.lexists(file):
        config.ensure_config_dir(file.parent)
        files.atomic_write(file, f'time_zone = "{_zone()}"\nreaders = ["any"]\n'.encode())
    history_state.settings()
    history_night.apply()


def _commits(config: paths.HarnessPaths) -> None:
    if shared.ways(config) and not neighbours.name_here(config.state):
        raise HarnessError("machine_unnamed")
    if shared.goal(config):
        shared_service.apply()


def _given(config: paths.HarnessPaths) -> None:
    if vault_over.bring(config).lost:
        raise HarnessError("vault_not_opened")


def _runs(config: paths.HarnessPaths) -> Iterator[str]:
    if sys.platform != "linux":
        return
    try:
        user_timer.systemctl("daemon-reload")
    except HarnessError:
        yield f"the timers for the disk, the daily text, the copy of unfinished work and the numbers, and the services for commits and tickets: {_SILENT}"
        return
    parts: dict[str, Callable[[], None]] = {
        "retire the model timer": _retire_model_timer,
        "disk, every hour": disk_night.apply,
        "daily text": _text,
        "copy of unfinished work": copies_night.apply,
        "numbers of each project": night.apply,
        "commits to one place": partial(_commits, config),
        "what happens on its ticket": ticket_stays.SERVICE.apply,
    }
    yield from _each(parts)


def _each(parts: dict[str, Callable[[], None]]) -> Iterator[str]:
    for name, put_there in parts.items():
        try:
            put_there()
        except Exception as exc:
            why = _WORDS.get(exc.code, "") if isinstance(exc, HarnessError) else ""
            yield f"{name}: {why or render(exc)}"


def _retire_model_timer() -> None:
    pair = user_timer.Timer(
        "model-versions",
        "[Unit]\nDescription=Agent harness: looks for new model versions",
    )
    original = {
        pair.service: "549d3d1fbb05478adfe3f53efb76738ba350a8e922faddc41d705efb3e5a20d9",
        pair.timer: "9f0be890d53936d053ea47e5ad4c83dea8d20288f1e71640322d19947b2bb99c",
    }
    for name, text in pair.present().items():
        path = user_timer.folder() / name
        if path.is_symlink() or sha256(text.encode()).hexdigest() != original[name]:
            raise HarnessError("model_versions_unit_foreign", paths=[path])
    pair.remove()


def models() -> list[str]:
    if not threads.machine():
        return []
    error = selection.drain()["error"]
    return [f"model runs: {error}"] if error else []


def _tell(config: paths.HarnessPaths, missing: list[str], unknown: list[str]) -> None:
    name = neighbours.name_here(config.state) or os.uname().nodename
    why = ""
    if issues := missing + unknown:
        status = "Not on" if missing else "Could not verify"
        begins = f"{status} after the installation on {name}: "
        ends = f"{f' and {len(issues) - 1} more' * (len(issues) > 1)}. All of it, and to try again: harness skills install"
        room = desk.LETTERS - len(begins + ends)
        try:
            why = desk.clean(f"{begins}{issues[0].rstrip('.')[:room]}{ends}", "it")
        except HarnessError:
            why = f"{begins}see harness skills install"
    who_hears.matter(config.state, "harness-installation", "THE INSTALLATION", why)


def _one_at_a_time(config: paths.HarnessPaths, wait_s: float) -> AbstractContextManager[None]:
    mark = installation.finished(config)
    config.ensure_state_dir(mark.parent)
    return files.exclusive_lock(mark.with_name("lock"), timeout_s=wait_s)


class Ended(NamedTuple):
    missing: list[str]
    waits: list[str]
    unknown: list[str]


def put(config: paths.HarnessPaths, wait_s: float = 120) -> Ended | None:
    if not installation.runs_from_installed(config, Path(__file__)):
        return None
    with _one_at_a_time(config, wait_s):
        return _put(config)


def _put(config: paths.HarnessPaths) -> Ended:
    parts: dict[str, Callable[[], None]] = {
        "Git keeps what is fetched": git_packs.keep,
        "what was given before there was one vault": partial(_given, config),
        "who uses what was changed in the screens": partial(typescript.fetch, config),
        "its version, for the other accounts of this machine": partial(versions.leave_note, config),
    }
    hooks_ = [*_hooks(config)] and [*_hooks(config)]
    pending: list[hooks.Destination] = []
    asks = [*_listener(config, pending)]
    hooks_.extend(_loss(config))
    unknown: list[str] = []
    probe = cache(partial(review_hooks.ask_codex, config))
    if pending:
        time.sleep(60)
        for home in pending:
            why = listener.register(config, home, partial(probe, home.path.parent))
            if why is None:
                unknown.append(f"{home.name} did not report listener hook approvals on either attempt")
            elif why:
                asks.append(why)
    checks, _ = review_hooks.inspect_runtime_hooks(config, probe=probe)
    rows = [one for one in checks if one.state == "you" and any(f".{who}." in one.code for who in review_hooks.ASKS_A_PERSON)]
    for check in checks:
        if check.code.startswith("hooks.loss.") and check.state == "unknown":
            unknown.append(f"{check.message} {check.next}")
    said = {one.note: [f"{row.message} {row.next}" for row in rows if row.note == one.note] for one in rows}
    person = said.get(False, [])
    missing = [
        *hooks_,
        *asks,
        *person,
        *_each(parts),
        *_runs(config),
        *models(),
    ]
    mark = installation.finished(config)
    files.atomic_write(mark, "\n".join(missing + unknown).encode())
    with suppress(HarnessError, OSError, sqlite3.Error):
        _tell(config, [one for one in missing if one not in person], unknown)
    return Ended(missing, said.get(True, []), unknown)


def show(config: paths.HarnessPaths) -> bool:
    try:
        ended = put(config)
    except HarnessError as exc:
        ended = Ended([f"another installation is at work here, or something is wrong: {render(exc)}"], [], [])
    if ended is None:
        return False
    for home in review_hooks.active_homes(config):
        if review_hooks.shut_off(home.path):
            print(f"Left off: the hooks of {home.name}, because a person has switched off all of them.")
    for one in ended.waits:
        print(f"Waits for a person: {one}")
    for one in ended.unknown:
        print(f"Could not verify: {one}")
    for one in ended.missing:
        print(f"Not on: {one}")
    if not ended.missing and not ended.unknown:
        print("On: everything that belongs to the harness.")
    return bool(ended.missing or ended.unknown)


def nightly(config: paths.HarnessPaths) -> None:
    with suppress(HarnessError, OSError):
        if neighbours.name_here(config.state) and (root := version_there.checkout()) and live.mine(config, live.plan(root)):
            processes.apart([sys.executable, "-m", "harness_cli.newest"])
    with suppress(HarnessError, OSError, ValueError, sqlite3.Error):
        rules_look.nightly(config)
    with suppress(FileNotFoundError):
        if installation.finished(config).read_bytes():
            put(config)
            return
    models()


def alone() -> None:
    config = paths.resolve()
    with _one_at_a_time(config, 0):
        if installation.unfinished(config):
            _put(config)
