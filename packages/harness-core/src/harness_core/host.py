"""host.toml: what one machine says about itself. Each part belongs to the module that reads it."""

import os
import stat
import tomllib
from pathlib import Path
from typing import Any, Final, cast

from harness_core import paths
from harness_core.errors import HarnessError

# Whoever adds a part to the file adds its name here. A name that is not known is most likely a misspelled one,
# and passing over it would mean that its settings do not hold, without a word.
PARTS: Final = (
    "helpers",
    "listener",
    "machines",
    # Of an older version. Model versions are followed on every machine now, and a file that still has it stays valid.
    "model_versions",
    "places",
    "report",
    "room",
    "tools",
    "waiting",
)


def place(config: paths.HarnessPaths, text: str) -> Path:
    """A folder or a file as the settings name it: absolute, or below the home folder with `~/`."""
    return config.home / text[2:] if text.startswith("~/") else Path(text)


def settings(config: paths.HarnessPaths) -> dict[str, Any]:
    """Every part of the file by its name. Empty without the file."""
    raw = read(config.host_toml)
    if raw is None:
        return {}
    try:
        found = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        raise _invalid("not_readable_as_toml") from None
    if found.keys() - set(PARTS):
        raise _invalid("unknown_part", known=".".join(PARTS))
    listener: object = found.get("listener", {})
    if (
        not isinstance(listener, dict)
        or type(cast(dict[str, object], listener).get("light", False)) is not bool
    ):
        raise _invalid("listener_light_must_be_boolean")
    commands: object = cast(dict[str, object], listener).get("run", {})
    if not isinstance(commands, dict) or any(
        not root.startswith(("/", "~/"))
        or not isinstance(text, str)
        or not text.strip()
        or "\n" in text
        or "\r" in text
        for root, text in cast(dict[str, object], commands).items()
    ):
        raise _invalid("listener_run_needs_project_paths_and_one_line_commands")
    return found


def read(path: Path) -> bytes | None:
    """The file itself, and nothing that a link leads to."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise _invalid("not_a_plain_file") from None
    try:
        # Asked before it is wrapped: a folder can be opened, and only that fails with it.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _invalid("not_a_plain_file")
        with open(fd, "rb", closefd=False) as stream:
            return stream.read()
    except OSError:
        raise _invalid("not_readable") from None
    finally:
        os.close(fd)


def _invalid(reason: str, **more: str) -> HarnessError:
    return HarnessError("host_settings_invalid", detail={"reason": reason, **more})


def trouble(config: paths.HarnessPaths) -> str:
    """Why nothing in the file holds, if it is there and can't be used. One slip in it must not end all that stands there
    without a word."""
    try:
        settings(config)
    except HarnessError as exc:
        why = str(exc.detail.get("reason", exc.code)).replace("_", " ")
        if known := str(exc.detail.get("known", "")).replace(".", ", "):
            why += f". Known are: {known}"
        return f"{config.host_toml} is not valid ({why}). Until it is corrected, nothing that stands in it holds."
    return ""
