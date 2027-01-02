import fcntl
import json
import math
import os
import stat
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import _directories, paths
from harness_core.catalog import Catalog
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Target = tuple[str, str]
_FILE: Final = "active-v1.json"
_AGE: Final = 20 * 60
_FIELDS: Final = {"provider", "model_index", "model_count", "catalog_at", "usage_at", "active_confirmed", "transition", "confirmed_at", "windows"}
_WINDOW: Final = {"used_pct", "reset_at", "read_at", "pace_pct_hour", "pace_at"}


class _Unconfirmed(ValueError):
    pass


def _leased(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise ValueError
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return _directories.key(info)
    raise _Unconfirmed


@contextmanager
def _opened(home: Path) -> Generator[tuple[int, tuple[int, ...]]]:
    with ExitStack() as stack:
        parent = None
        folders: dict[int, tuple[int, ...]] = {}
        for name in (str(home), ".cache", "account-helper"):
            leaf = name == "account-helper"
            try:
                parent = _directories.open_folder(name, fd=parent, owner="user", search=not leaf)
            except _directories.Refused as refusal:
                raise refusal.plain() from None
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if info.st_mode & stat.S_IWOTH or (leaf and stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError
            folders[parent] = _directories.key(info)
        fd = os.open(_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        identity = _leased(fd)
        yield fd, (*identity, *(part for key in folders.values() for part in key))
        if _directories.key(os.stat(_FILE, dir_fd=parent, follow_symlinks=False)) != identity or _leased(fd) != identity:
            raise ValueError
        if any(_directories.key(os.fstat(folder)) != key for folder, key in folders.items()):
            raise ValueError


@dataclass(frozen=True)
class Reading:
    reason: str
    windows: tuple[tuple[float, float], ...] = ()
    pace_pct_hour: float | None = None
    observed_at: float = 0
    valid_until: float = 0


@dataclass(frozen=True)
class Summary:
    reason: str
    targets: Mapping[Target, Reading] = field(default_factory=dict[Target, Reading])
    identity: tuple[int, ...] = ()

    def current(self, catalog: Catalog) -> bool:
        if self.reason != "current":
            return False
        try:
            t3 = catalog.home
            if t3 != paths.t3_home() or t3 != paths.resolve().home / ".t3":
                return False
            if not catalog.summary_current({name for name, _ in self.targets}):
                return False
            with _opened(t3.parent) as (_, identity):
                if identity != self.identity:
                    return False
            now = catalog.current_time().timestamp()
            return now >= catalog.now.timestamp() and all(now < row.valid_until for row in self.targets.values() if row.windows)
        except OSError, ValueError, HarnessError:
            return False


def _object(pairs: list[tuple[str, Any]]) -> Row:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _number(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(cast(float, value)):
        raise ValueError
    return cast(float, value)


def _reading(row: Row, published: float, now: float) -> Reading:
    usage = _number(row["usage_at"])
    confirmed = _number(row["confirmed_at"])
    if row["active_confirmed"] is not True or row["transition"] != "ready" or not 0 < confirmed <= usage <= published:
        raise ValueError
    if not isinstance(row["windows"], list) or not row["windows"]:
        raise ValueError
    first = usage
    until = min(confirmed, _number(row["catalog_at"])) + _AGE
    windows: list[tuple[float, float]] = []
    paces: list[float] = []
    for window in cast(list[Row], row["windows"]):
        if window.keys() != _WINDOW:
            raise ValueError
        used = _number(window["used_pct"])
        reset = _number(window["reset_at"])
        at = _number(window["read_at"])
        if not 0 <= used <= 100 or not 0 < at <= usage or reset <= at:
            raise ValueError
        windows.append((used, reset))
        first = min(first, at)
        until = min(until, at + _AGE, reset)
        if window["pace_pct_hour"] is None and window["pace_at"] is None:
            continue
        pace = _number(window["pace_pct_hour"])
        start = _number(window["pace_at"])
        change = pace * (at - start) / 3600
        if not 0 < start <= at - 900 or not 2 - 1e-9 <= change <= used + 1e-9:
            raise ValueError
        until = min(until, start + _AGE)
        paces.append(pace)
    if now >= until:
        return Reading("stale")
    measured = len(paces) == len(windows)
    return Reading("confirmed" if measured else "pace_unknown", tuple(windows), max(paces) if measured else None, first, until)


def read(catalog: Catalog) -> Summary:
    from harness_core import limits_read

    now = catalog.now.timestamp()
    try:
        allowed = catalog.usage_allowed.intersection({"codex", "claudeAgent"})
        if not allowed or catalog.home != paths.t3_home() or catalog.home != paths.resolve().home / ".t3":
            return Summary("unsupported")
        with _opened(catalog.home.parent) as (fd, identity):
            with os.fdopen(fd, "rb", closefd=False) as source:
                data: Row = json.load(source, object_pairs_hook=_object)
        if data.keys() != {"schema", "published_at", "targets"} or type(data["schema"]) is not int or data["schema"] != 1:
            return Summary("unsupported")
        published = _number(data["published_at"])
        if not 0 < published <= now or not isinstance(data["targets"], list):
            return Summary("invalid")
        if now - published >= _AGE:
            return Summary("stale")
        local, unverified = limits_read.snapshot(catalog)
        targets: dict[Target, Reading] = {}
        for row in cast(list[Row], data["targets"]):
            if row.keys() != _FIELDS or row["provider"] not in ("codex", "claudeAgent"):
                return Summary("invalid")
            instance = row["provider"]
            provider = catalog.providers.get(instance)
            if instance not in allowed or not provider or provider.problem or not provider.summary_ready or not provider.checked_at:
                continue
            models = provider.summary_order
            index, count = row["model_index"], row["model_count"]
            if type(index) is not int or type(count) is not int or not 0 <= index < count or count != len(models):
                return Summary("invalid")
            model = models[index]
            if not model or (instance, model) in targets:
                return Summary("invalid")
            if (instance, model) in unverified:
                targets[instance, model] = Reading("invalid")
                continue
            usage = provider.usage
            if not usage or usage.get("code") or usage["needs_access"] or usage["unavailable"] or not local["read"].get(instance):
                targets[instance, model] = Reading("unavailable")
                continue
            revision = _number(row["catalog_at"])
            if (
                not 0 < revision <= published
                or abs(revision - datetime.fromisoformat(provider.checked_at).timestamp()) > 1e-6
                or abs(_number(row["usage_at"]) - datetime.fromisoformat(usage["checked_at"]).timestamp()) > 1e-6
            ):
                return Summary("invalid")
            reading = _reading(row, published, now)
            windows = local["capacity"].get(instance, {}).get(model, ())
            if reading.windows and sorted(reading.windows) != sorted((used, reset) for used, reset in windows):
                return Summary("invalid")
            targets[instance, model] = reading
        if not targets:
            return Summary("missing")
        if not any(row.windows for row in targets.values()):
            if any(row.reason == "invalid" for row in targets.values()):
                return Summary("invalid")
            return Summary("stale" if all(row.reason == "stale" for row in targets.values()) else "unavailable")
        return Summary("current", targets, identity)
    except FileNotFoundError:
        return Summary("missing")
    except _Unconfirmed:
        return Summary("unconfirmed")
    except OSError, HarnessError:
        return Summary("unavailable")
    except AttributeError, LookupError, ValueError, TypeError, OverflowError, RecursionError:
        return Summary("invalid")
