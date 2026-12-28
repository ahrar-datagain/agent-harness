"""host.toml: what one machine says about itself. Each part belongs to the module that reads it."""

import math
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
    "machine_table",
    "machines",
    # Of an older version. Model versions are followed on every machine now, and a file that still has it stays valid.
    "model_versions",
    "moves",
    "places",
    "report",
    "room",
    "tools",
    "waiting",
)


ONLY_READERS_TO: Final = "only_readers_to"
"""In `[moves]`: the providers whose accounts this machine keeps for readers. No other thread goes there by itself."""
PROVIDERS: Final = ("claude", "codex", "gemini")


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
    moves: object = found.get("moves", {})
    if not isinstance(moves, dict) or set(cast(dict[str, object], moves)) - {ONLY_READERS_TO}:  # fmt: skip
        raise _invalid("moves_knows_only", known=ONLY_READERS_TO)
    to: object = cast(dict[str, object], moves).get(ONLY_READERS_TO, [])
    if not isinstance(to, list) or any(x not in PROVIDERS for x in cast(list[object], to)):  # fmt: skip
        raise _invalid("only_readers_to_needs_a_list_of_providers", known=".".join(PROVIDERS))  # fmt: skip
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
    checks: object = cast(dict[str, object], listener).get("checks", {})
    if not isinstance(checks, dict) or any(
        not root.startswith(("/", "~/")) or not _check(entry)
        for root, entry in cast(dict[str, object], checks).items()
    ):
        raise _invalid("listener_checks_need_project_paths_and_a_command_or_tools")
    return found


def machine_settings(config: paths.HarnessPaths) -> tuple[Path | None, dict[str, Any]]:
    """Keep the local mount path separate from the limits that other machines see."""
    tables = settings(config)
    volume, pairs = machine_volume(tables)
    return volume, _cutoffs(tables.get("room", {}), pairs)


def machine_volume(tables: dict[str, Any]) -> tuple[Path | None, dict[str, Any]]:
    """Validate the drive in the settings already read for this decision."""
    custom: object = tables.get("machine_table", {})
    if not isinstance(custom, dict):
        raise _invalid("machine_table_must_be_a_table")
    pairs = dict(cast(dict[str, Any], custom))
    volume = None
    if "backing_volume" in pairs:
        volume = backing_volume(pairs.pop("backing_volume"))
    return volume, pairs


def backing_volume(path: object) -> Path:
    """Validate the local mount name without loading the table's thresholds."""
    if (
        not isinstance(path, str)
        or not path.isprintable()
        or not Path(path).is_absolute()
    ):
        raise _invalid("invalid_machine_table_backing_volume")
    return Path(path)


def _cutoffs(room: object, custom: dict[str, Any]) -> dict[str, Any]:
    """Partly, then full. CPU and waits rise, free GiB falls. Only a table reads these settings."""
    from harness_core import listener_cost

    try:
        raw = tomllib.loads(Path(__file__).with_name("machine_sample.toml").read_text())
    except OSError, ValueError:
        return {"cutoff_error": "cannot read machine thresholds"}
    raw["t3_main"][1] = listener_cost.T3_BUSY
    if not isinstance(room, dict):
        return {"cutoff_error": "invalid room settings"}
    # Use the whole host, not the CPU subset of a particular worker pool.
    for field, setting in (
        ("cpu_pct", "keep_idle_cores"),
        ("memory_free_gb", "keep_free_memory_gb"),
        ("disk_free_gb", "keep_free_disk_gb"),
        ("disk_wait", "max_disk_wait"),
    ):
        reserve: Any = cast(dict[str, Any], room).get(setting, 0)
        if type(reserve) not in (int, float) or not 0 < reserve < math.inf:
            continue
        partly, full = raw[field]
        try:
            if field == "cpu_pct":
                reserve = 100 * (1 - reserve / (os.cpu_count() or 1))
            raw[field] = [partly * reserve / full, reserve]
        except OverflowError:
            return {"cutoff_error": f"invalid room.{setting}"}
    for key, pair in custom.items():
        if key not in raw:
            return {"cutoff_error": "unknown machine_table setting"}
        raw[key] = pair
    for key, pair in raw.items():
        error = {"cutoff_error": f"invalid machine_table.{key} thresholds"}
        if not isinstance(pair, list) or len(cast(list[Any], pair)) != 2:
            return error
        a, b = cast(list[Any], pair)
        if any(type(v) not in (int, float) or not 0 <= v < math.inf for v in (a, b)):
            return error
        if not (a > b if key.endswith("_gb") else a < b <= 100):
            return error
    return {"cutoffs": raw}


def _check(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    row = cast(dict[str, Any], entry)
    for key, value in row.items():
        if key == "jobs":
            if type(value) is not int or not 1 <= value <= 3:
                return False
        elif key in ("memory_mib", "seconds", "pause"):
            if type(value) is not int or value < 1:
                return False
        elif (
            key not in ("command", "quick", "line", "tools", "suffixes", "threads")
            or not isinstance(value, list)
            or not value
            and key != "threads"
            or any(
                not isinstance(x, str) or not x.strip() or not x.isprintable()
                for x in cast(list[object], value)
            )
        ):
            return False
    if any(
        not row[name][0].startswith(("/", "~/"))
        for name in ("command", "quick", "line")
        if name in row
    ):
        return False
    # One whole look at most: here, by the tools the harness knows, or on another machine.
    whole = row.keys() & {"command", "tools", "line"}
    if len(whole) > 1 or not whole and "quick" not in row:
        return False
    return set(row.get("tools", [])) <= {"ruff", "pyright"}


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
