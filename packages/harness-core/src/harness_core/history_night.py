"""Whether the daily text is kept up, the line about it at every session start, and the timer of the nightly run.

`health` is the one answer. It needs no timer, so it also notices a timer that is off and a machine that was.

Where the nightly run is switched on, every session begins with one line (`line`): that there is such a text, up to which
night, and how to search it. Agents come upon it that way without a person who tells them. The same line says when no night
went well, and from the second one on it asks the session to tell its user. It holds times, counts and reasons, never a
title or a word of any text. Nothing is sent to anybody.
"""

import os
import shlex
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, NamedTuple

from harness_core import history, paths
from harness_core.errors import HarnessError
from harness_core.files import atomic_write
from harness_core.history_state import at_work, look, settings
from harness_core.installation import runs_from_installed

__all__ = ["Health", "apply", "health", "line", "remove", "timer", "units"]

# One night and the time its retries take. After another one, a person has to know.
_LATE: Final = timedelta(hours=26)
_ASKS: Final = timedelta(hours=50)
# Two clocks, or one that is set right, differ by less. A time further ahead is wrong.
_AHEAD: Final = timedelta(minutes=10)

# These say that the settings or what lies in the folder are damaged. A run stops at them as well. Every other error is
# the reader's own, a sandbox for example, and says nothing about the night.
_DAMAGED: Final = (
    "history_config_invalid",
    "history_dir_not_empty",
    "history_form_changed",
    "history_state_damaged",
    "history_zone_changed",
    "history_zone_unset",
)

type State = Literal[
    "off", "running", "good", "stopped", "late", "died", "failed", "unknown"
]
_BAD: Final = ("late", "died", "failed")


class Health(NamedTuple):
    state: State
    what: str = ""
    # The last good night, in the owner's zone.
    good: datetime | None = None
    # Whether it has lasted so long that a person has to know.
    asks: bool = False

    @property
    def bad(self) -> bool:
        """``stopped`` is not bad: somebody ended the last run, and the next one goes on."""
        return self.state in _BAD


def _set_up() -> datetime:
    when = paths.resolve().history_toml.stat().st_mtime
    return datetime.fromtimestamp(when, UTC)


def _time(raw: object) -> datetime | None:
    if raw is None:
        return None
    try:
        at = datetime.fromisoformat(str(raw))
        if at.tzinfo is not None:
            return at
    except ValueError:
        pass
    raise HarnessError("history_state_damaged")


def health(now: datetime | None = None) -> Health:
    now = datetime.now(UTC) if now is None else now
    try:
        config = settings()
        state = look(config)
        run = state.run if state else {}
        began, ended, good = (_time(run.get(k)) for k in ("began", "ended", "good"))
        if state and at_work(config):
            return Health("running", "", good and good.astimezone(config.zone))
    except HarnessError as exc:
        if (
            exc.code == "history_zone_unset"
            and not paths.resolve().history_toml.exists()
        ):
            return Health("off")
        if exc.code not in _DAMAGED:
            what = f"How the nightly run went cannot be read from here: {exc.code}. This says nothing about the night."
            return Health("unknown", what)
        what = f"The nightly run cannot start: {exc.code}."
        return Health("failed", what, asks=True)

    def shown(when: datetime) -> str:
        return f"{when.astimezone(config.zone):%-d %b %H:%M}"

    whole = good.astimezone(config.zone) if good else None
    asks = now - (good or _set_up()) > _ASKS
    error = str(run.get("error") or "")
    if good and good - now > _AHEAD:
        what = f"The last good run is dated {shown(good)}, which is still to come. A clock was wrong, so nobody can say how old the text is."
        return Health("late", what, whole, asks=True)
    if began and not ended:
        what = f"The run of {shown(began)} never finished."
        return Health("died", what, whole, asks)
    if began and error and error not in history.BUSY:
        what = f"The run of {shown(began)} ended with {error}."
        return Health("failed", what, whole, asks)
    if good is None or now - good > _LATE:
        since = f"since {shown(good)}" if good else "yet"
        what = f"No run was started {since}. Is the timer on?"
        if began and error:
            what = f"No run went well {since}. T3 was busy at every try, last {shown(began)}."
        elif began and run.get("stopped"):
            what = f"No run went well {since}. The last one was stopped."
        return Health("late", what, whole, asks)
    if began and run.get("stopped"):
        what = f"The run of {shown(began)} was stopped. The next one goes on."
        return Health("stopped", what, whole)
    return Health("good", "", whole)


# --- the line at session start -------------------------------------------------------------------------------------


def line(*, now: datetime | None = None) -> str:
    """One line for the start of every session and for a hand-off, or nothing where no nightly run is switched on or the
    text is not for whoever asks. Settings that cannot be read are said."""
    try:
        if not _present(_folder()):
            return ""
        with suppress(HarnessError):
            if not settings().may_read():
                return ""
    except HarnessError, OSError:
        return ""
    found = health(now)
    if found.state == "off":
        return ""
    since = f" up to {found.good:%-d %b %H:%M}" if found.good else ""
    text = (
        f"History: what was said in T3, Codex and Claude is plain text{since}. Look there before you ask your user again: "
        '`harness history find "a phrase" word`.'
    )
    if found.state == "unknown":
        return f"{text} {found.what} If other sessions say so too, tell your user."
    if not found.bad:
        return text
    if found.asks:
        return f"{text} {found.what} This is not the first night. Tell your user: what Claude deletes before the next good run is lost. `harness history status` says more."
    return f"{text} {found.what} The next run tries again."


# --- the timer -----------------------------------------------------------------------------------------------------

_RUN: Final = "harness-history"
_UNITS: Final = (f"{_RUN}.service", f"{_RUN}.timer")
_MARK: Final = "# Written by `harness history nightly`. A change here is overwritten."
# Folders that a program looks for under another name, with the place it takes by itself.
_PASSED_ON: Final = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "T3CODE_HOME": ".t3",
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}


def _quoted(value: str) -> str:
    for old, new in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(old, new)
    return f'"{value}"'


def units() -> dict[str, str]:
    """The timer and its service. They call the installed program, so an update needs no new files."""
    config, chosen = paths.resolve(), settings()
    harness = config.home / ".local/bin/harness"
    env = {"PATH": f"{harness.parent}:/usr/local/bin:/usr/bin:/bin"}
    env |= {
        name: value
        for name, usual in _PASSED_ON.items()
        if (value := os.environ.get(name)) and Path(value) != config.home / usual
    }
    given = "".join(f"Environment={_quoted(f'{k}={v}')}\n" for k, v in env.items())
    hour = f"{chosen.nightly:%H:%M}:00 {chosen.zone.key}"
    service = (
        f"{_MARK}\n[Unit]\nDescription=Harness: write the daily text\n"
        "# A busy source ends the run with 75: again after 20 minutes, three times.\n"
        "StartLimitIntervalSec=12h\nStartLimitBurst=4\n\n[Service]\nType=oneshot\n"
        f"ExecStart={_quoted(str(harness))} history write\n{given}"
        "Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax=4G\n"
        "TimeoutStartSec=2h\nTimeoutStopSec=3min\n"
        # 1 is a run that ended with something to look at, 2 a wrong command. Neither gets better by itself.
        "Restart=on-failure\nRestartSec=20min\nRestartPreventExitStatus=1 2\n"
    )
    timer = (
        f"{_MARK}\n[Unit]\nDescription=Harness: write the daily text every night\n\n"
        f"[Timer]\nOnCalendar=*-*-* {hour}\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return dict(zip(_UNITS, (service, timer), strict=True))


def _folder() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(paths.resolve().home / ".config")
    return Path(base) / "systemd" / "user"


def _systemctl(*argv: str, check: bool = True) -> str:
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        done = subprocess.run(
            ["systemctl", "--user", *argv],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except OSError, subprocess.SubprocessError:
        raise HarnessError("history_no_scheduler") from None
    if check and done.returncode:
        raise HarnessError("history_no_scheduler", detail={"step": argv[0]})
    return done.stdout


def _present(folder: Path) -> dict[str, str]:
    """Our files that are there. A file of the same name that we did not write is never touched."""
    found: dict[str, str] = {}
    for name in _UNITS:
        try:
            text = (folder / name).read_text()
        except FileNotFoundError:
            continue
        if not text.startswith(_MARK):
            raise HarnessError("history_unit_foreign", paths=[folder / name])
        found[name] = text
    return found


def _lasting(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Without the lines about the terminal in which they were written."""
    return {
        name: [x for x in text.splitlines() if not x.startswith("Environment=")]
        for name, text in files.items()
    }


def _folders(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Where each service looks for its sources and its text, if it is not the usual place. The search path does not count."""
    return {
        name: sorted(
            x
            for x in text.splitlines()
            if x.startswith("Environment=") and not x.startswith('Environment="PATH=')
        )
        for name, text in files.items()
    }


def timer() -> Literal["none", "old", "elsewhere", "off", "ok"]:
    """Whether the timer is there as this version writes it, looks where this session looks, and waits for its time."""
    present, wanted = _present(_folder()), units()
    if not present:
        return "none"
    if _lasting(present) != _lasting(wanted):
        return "old"
    if _folders(present) != _folders(wanted):
        return "elsewhere"
    # A timer can be enabled for the next start of the machine and still not run now.
    return "ok" if (_is("enabled"), _is("active")) == ("enabled", "active") else "off"


def _is(what: Literal["enabled", "active"], unit: str = f"{_RUN}.timer") -> str:
    return _systemctl(f"is-{what}", unit, check=False).strip()


def apply() -> None:
    """Write the timer and switch it on. Again changes nothing."""
    if not runs_from_installed(paths.resolve(), Path(__file__)):
        raise HarnessError("history_not_installed")
    folder, wanted = _folder(), units()
    present = _present(folder)
    _systemctl("--version")
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in wanted.items():
        if present.get(name) != text:
            atomic_write(folder / name, text.encode(), mode=0o644)
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", f"{_RUN}.timer")


def remove() -> bool:
    """Switch the timer off and remove it, also without any settings. Returns whether there was one. The files stay until
    the scheduler itself has said that nothing of it runs any more."""
    folder = _folder()
    present = _present(folder)
    if not present:
        return False
    _systemctl("disable", "--now", f"{_RUN}.timer", check=False)
    if _is("active") not in ("inactive", "failed", "unknown") or _is("enabled") in (
        "enabled",
        "enabled-runtime",
        "",
    ):
        raise HarnessError("history_timer_on")
    if _is("active", f"{_RUN}.service") not in ("inactive", "failed", "unknown"):
        raise HarnessError("history_run_at_work")
    for name in present:
        # harness: allow-private-unlink These two files carry our mark, which was read just before.
        (folder / name).unlink(missing_ok=True)
    _systemctl("daemon-reload")
    return True


def shown() -> str:
    return "\n".join(
        f"# {shlex.quote(str(_folder() / name))}\n{text}"
        for name, text in units().items()
    )
