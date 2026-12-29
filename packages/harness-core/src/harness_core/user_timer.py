"""What every nightly run of the harness needs from systemd: values and folders for a unit file, and the user's manager.

Each run says what stands in its own two files. `Timer` writes, checks and removes them, for all runs in the same way."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal, NamedTuple

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.files import atomic_write

__all__ = [
    "Stays",
    "Timer",
    "asks",
    "environment",
    "folder",
    "lasting",
    "places",
    "quoted",
    "systemctl",
]

# Folders that a program looks for under another name, with the place it takes by itself.
_PASSED_ON: Final = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "T3CODE_HOME": ".t3",
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}


def quoted(value: str) -> str:
    """One value for a unit file."""
    for old, new in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(old, new)
    return f'"{value}"'


def environment() -> str:
    """The lines for a service that looks where this session looks: the search path, and every folder that is not in its
    usual place."""
    home = paths.resolve().home
    now = {**os.environ, "T3CODE_HOME": str(paths.t3_home(home=home))}
    env = {"PATH": f"{home / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"}
    env |= {
        name: value
        for name, usual in _PASSED_ON.items()
        if (value := now.get(name)) and Path(value) != home / usual
    }
    return "".join(f"Environment={quoted(f'{k}={v}')}\n" for k, v in env.items())


def folder() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(paths.resolve().home / ".config")
    return Path(base) / "systemd" / "user"


def systemctl(*argv: str, check: bool = True) -> str:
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
        raise HarnessError("no_scheduler") from None
    if check and done.returncode:
        raise HarnessError("no_scheduler", detail={"step": argv[0]})
    return done.stdout


def asks(what: Literal["enabled", "active"], unit: str) -> str:
    """What the manager says of a unit. Empty if it did not answer."""
    return systemctl(f"is-{what}", unit, check=False).strip()


def lasting(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Without the lines about the terminal in which they were written."""
    return {
        name: [x for x in text.splitlines() if not x.startswith("Environment=")]
        for name, text in files.items()
    }


class Stays(NamedTuple):
    """One program of ours that systemd keeps running. It ends by itself every few minutes and is started again, so a new harness
    comes to something."""

    unit: str
    mark: str
    about: str
    command: str
    memory: str
    not_ours: str
    not_installed: str
    still_on: str

    def text(self) -> str:
        """It calls the installed program, so an update needs no new file."""
        harness = quoted(str(paths.resolve().home / ".local/bin/harness"))
        return (
            f"{self.mark}\n[Unit]\nDescription=Harness: {self.about}\n"
            "StartLimitIntervalSec=0\n\n[Service]\n"
            f"ExecStart={harness} {self.command}\n{environment()}"
            "Restart=always\nRestartSec=5\n"
            # bfq and mq-deadline honour idle I/O. A disk with [none] ignores it: https://docs.kernel.org/block/ioprio.html
            f"Nice=19\nIOSchedulingClass=idle\nCPUWeight=1\nMemoryMax={self.memory}\n\n"
            "[Install]\nWantedBy=default.target\n"
        )

    def there(self) -> str:
        """Our file, if it is there. One of the same name that we did not write is never touched."""
        at = folder() / self.unit
        try:
            text = at.read_text()
        except FileNotFoundError:
            return ""
        if not text.startswith(self.mark):
            raise HarnessError(self.not_ours, paths=[at])
        return text

    def state(self) -> Literal["none", "old", "off", "on"]:
        text = self.there()
        if not text:
            return "none"
        if lasting({self.unit: text}) != lasting({self.unit: self.text()}):
            return "old"
        active = asks("active", self.unit) in ("active", "activating")
        return "on" if active and asks("enabled", self.unit) == "enabled" else "off"

    def apply(self) -> None:
        """Write the service and switch it on. Again changes nothing but to bring it up to date. Without a manager for this user
        nothing is written: the program alone can be there without one. It starts anew even if it runs, because what is new in
        the file holds only from then. The import stands in here because this file goes along with a command to another machine,
        and that end has only the few files that it needs (`trip.CODE`)."""
        from harness_core.installation import runs_from_installed

        if not runs_from_installed(paths.resolve(), Path(__file__)):
            raise HarnessError(self.not_installed)
        before = self.there()
        systemctl("daemon-reload")
        at = folder()
        at.mkdir(parents=True, exist_ok=True)
        if before != self.text():
            atomic_write(at / self.unit, self.text().encode(), mode=0o644)
        systemctl("daemon-reload")
        systemctl("enable", self.unit)
        systemctl("restart", self.unit)

    def remove(self) -> bool:
        """Switch it off and remove it. Returns whether there was one. The file stays until systemd says that nothing runs."""
        if not self.there():
            return False
        systemctl("disable", "--now", self.unit, check=False)
        if asks("active", self.unit) not in ("inactive", "failed", "unknown"):
            raise HarnessError(self.still_on)
        # harness: allow-private-unlink This file carries our mark, which was read just before.
        (folder() / self.unit).unlink(missing_ok=True)
        systemctl("daemon-reload")
        return True


def places(files: Mapping[str, str]) -> dict[str, list[str]]:
    """Where each service looks, if it is not the usual place. The search path does not count."""
    return {
        name: sorted(
            x
            for x in text.splitlines()
            if x.startswith("Environment=") and not x.startswith('Environment="PATH=')
        )
        for name, text in files.items()
    }


class Timer(NamedTuple):
    """The service and the timer of one run. Its errors begin with `area`, so that each command explains its own."""

    area: str
    mark: str
    """The first line of both files. One of the same name without it is somebody else's, never touched."""

    @property
    def service(self) -> str:
        return f"harness-{self.area}.service"

    @property
    def timer(self) -> str:
        return f"harness-{self.area}.timer"

    def present(self) -> dict[str, str]:
        """Our files that are there."""
        found: dict[str, str] = {}
        for name in (self.service, self.timer):
            try:
                text = (folder() / name).read_text()
            except FileNotFoundError:
                continue
            if not text.startswith(self.mark):
                raise HarnessError(f"{self.area}_unit_foreign", paths=[folder() / name])
            found[name] = text
        return found

    def state(
        self, wanted: Mapping[str, str]
    ) -> Literal["none", "old", "elsewhere", "off", "ok"]:
        """Whether the timer is there as this version writes it, looks where this session looks, and waits for its time. A timer
        can be enabled for the next start of the machine and still not run now."""
        present = self.present()
        if not present:
            return "none"
        if lasting(present) != lasting(wanted):
            return "old"
        if places(present) != places(wanted):
            return "elsewhere"
        on = asks("enabled", self.timer), asks("active", self.timer)
        return "ok" if on == ("enabled", "active") else "off"

    def apply(self, wanted: Mapping[str, str]) -> None:
        """Write the timer and switch it on. Again changes nothing. Without a manager for this user nothing is written: the
        program alone can be there without one."""
        present = self.present()
        systemctl("daemon-reload")
        folder().mkdir(parents=True, exist_ok=True)
        for name, text in wanted.items():
            if present.get(name) != text:
                atomic_write(folder() / name, text.encode(), mode=0o644)
        systemctl("daemon-reload")
        systemctl("enable", "--now", self.timer)

    def remove(self) -> bool:
        """Switch the timer off and remove it. Returns whether there was one. The files stay until the scheduler itself has
        said that nothing of it runs any more."""
        present = self.present()
        if not present:
            return False
        systemctl("disable", "--now", self.timer, check=False)
        gone = ("inactive", "failed", "unknown")
        on = ("enabled", "enabled-runtime", "")
        if asks("active", self.timer) not in gone or asks("enabled", self.timer) in on:
            raise HarnessError(f"{self.area}_timer_on")
        if asks("active", self.service) not in gone:
            raise HarnessError(f"{self.area}_run_at_work")
        for name in present:
            # harness: allow-private-unlink These two files carry our mark, which was read just before.
            (folder() / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        return True
