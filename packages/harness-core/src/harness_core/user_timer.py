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

_PASSED_ON: Final = {
    "CLAUDE_CONFIG_DIR": ".claude",
    "CODEX_HOME": ".codex",
    "T3CODE_HOME": ".t3",
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_STATE_HOME": ".local/state",
}


def quoted(value: str) -> str:
    for old, new in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(old, new)
    return f'"{value}"'


def environment() -> str:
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
    return systemctl(f"is-{what}", unit, check=False).strip()


def lasting(files: Mapping[str, str]) -> dict[str, list[str]]:
    return {
        name: [x for x in text.splitlines() if not x.startswith("Environment=")]
        for name, text in files.items()
    }


class Stays(NamedTuple):
    unit: str
    mark: str
    about: str
    command: str
    memory: str
    not_ours: str
    not_installed: str
    still_on: str

    def text(self) -> str:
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
        from harness_core.installation import runs_from_installed

        if not runs_from_installed(paths.resolve(), Path(__file__)):
            raise HarnessError(self.not_installed)
        same = self.there() == self.text()
        systemctl("daemon-reload")
        at = folder()
        at.mkdir(parents=True, exist_ok=True)
        if not same:
            atomic_write(at / self.unit, self.text().encode(), mode=0o644)
        systemctl("daemon-reload")
        systemctl("enable", self.unit)
        systemctl("start" if same else "restart", self.unit)

    def remove(self) -> bool:
        if not self.there():
            return False
        systemctl("disable", "--now", self.unit, check=False)
        if asks("active", self.unit) not in ("inactive", "failed", "unknown"):
            raise HarnessError(self.still_on)
        (folder() / self.unit).unlink(missing_ok=True)
        systemctl("daemon-reload")
        return True


def places(files: Mapping[str, str]) -> dict[str, list[str]]:
    return {
        name: sorted(
            x
            for x in text.splitlines()
            if x.startswith("Environment=") and not x.startswith('Environment="PATH=')
        )
        for name, text in files.items()
    }


class Timer(NamedTuple):
    area: str
    mark: str

    @property
    def service(self) -> str:
        return f"harness-{self.area}.service"

    @property
    def timer(self) -> str:
        return f"harness-{self.area}.timer"

    def _error(self, what: str) -> str:
        return f"{self.area.replace('-', '_')}_{what}"

    def present(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for name in (self.service, self.timer):
            try:
                text = (folder() / name).read_text()
            except FileNotFoundError:
                continue
            if not text.startswith(self.mark):
                raise HarnessError(self._error("unit_foreign"), paths=[folder() / name])
            found[name] = text
        return found

    def state(
        self, wanted: Mapping[str, str]
    ) -> Literal["none", "old", "elsewhere", "off", "ok"]:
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
        present = self.present()
        systemctl("daemon-reload")
        folder().mkdir(parents=True, exist_ok=True)
        for name, text in wanted.items():
            if present.get(name) != text:
                atomic_write(folder() / name, text.encode(), mode=0o644)
        systemctl("daemon-reload")
        systemctl("enable", "--now", self.timer)

    def remove(self) -> bool:
        present = self.present()
        if not present:
            return False
        systemctl("disable", "--now", self.timer, check=False)
        gone = ("inactive", "failed", "unknown")
        on = ("enabled", "enabled-runtime", "")
        if asks("active", self.timer) not in gone or asks("enabled", self.timer) in on:
            raise HarnessError(self._error("timer_on"))
        if asks("active", self.service) not in gone:
            raise HarnessError(self._error("run_at_work"))
        for name in present:
            (folder() / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        return True
