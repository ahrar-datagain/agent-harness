"""Where the daily text lies, and the one small file that says how it stands: `state.json`.

It holds what was read and in which revision, what belongs together, what a person forgot, how the last run went, and which
sources have entries that could not be read. It is replaced in one step, so nobody sees one part of it from another moment.

A seal covers all of it. What something else changed is refused and stops everything. Nothing in it is guessed or repaired:
it says what must never be written again."""

import hashlib
import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import time
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

from harness_core import paths
from harness_core.errors import HarnessError, os_error
from harness_core.files import atomic_write, lock_is_held, read_state
from harness_core.history_days import LOCK
from harness_core.history_known import Which
from harness_core.history_text import key_of
from harness_core.memory import stores
from harness_core.memory.policy import KEEPERS, READERS

__all__ = ["GONE", "Settings", "State", "at_work", "look", "settings"]

# A text in another form is refused, never changed. Its folder has another name too, so that an older version of the
# harness, which does not know this one, looks elsewhere.
_FORM: Final = 5
_FOLDER: Final = "history-text"
_STATE: Final = "state.json"
# In the place of a revision: this source is no more, and its files say so.
GONE: Final = "gone"


@dataclass(frozen=True, slots=True)
class Settings:
    root: Path
    zone: ZoneInfo
    # The hour of the nightly run in the owner's zone.
    nightly: time = time(6)
    # Who may search the text, by the names the notes use. It holds what was said for every client.
    readers: tuple[str, ...] = KEEPERS

    def may_read(self) -> bool:
        """Whether whoever runs this may be shown the text. The notes tell callers apart in the same way."""
        return "any" in self.readers or stores.caller() in self.readers

    @property
    def secrets(self) -> Path:
        """The known secrets lie by themselves, outside the text."""
        name = key_of(os.path.realpath(self.root))
        return paths.resolve().state / "history-secrets" / f"{name}.json"


def settings() -> Settings:
    """`history.toml` in the harness's configuration folder. `time_zone` is required, because it decides where a day
    ends and cannot change once text exists. `dir`, `nightly` and `readers` are optional."""
    where = paths.resolve()
    file = where.history_toml
    try:
        doc = tomllib.loads(file.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        doc = {}
    except OSError as exc:
        raise os_error("history_config", exc, paths=[file]) from None
    except ValueError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    name = doc.pop("time_zone", None)
    folder, hour = doc.pop("dir", None), doc.pop("nightly", "06:00")
    readers = doc.pop("readers", [*KEEPERS])
    if name is None:
        raise HarnessError("history_zone_unset", paths=[file])
    root = where.state / _FOLDER
    try:
        if doc or not isinstance(name, str):
            raise ValueError
        zone = ZoneInfo(name)
        if folder is not None:
            root = Path(folder).expanduser()
            if not root.is_absolute():
                raise ValueError
        if not re.fullmatch(r"\d\d:\d\d", hour):
            raise ValueError
        nightly = time.fromisoformat(hour)
        if not isinstance(readers, list) or not READERS.issuperset(
            cast(list[object], readers)
        ):
            raise ValueError
    except OSError, TypeError, ValueError, KeyError, RuntimeError:
        raise HarnessError("history_config_invalid", paths=[file]) from None
    return Settings(root, zone, nightly, tuple(cast(list[str], readers)))


def at_work(config: Settings) -> bool:
    """Whether a run holds the folder at this moment. A session that may only read can ask too."""
    return lock_is_held(config.root / LOCK)


@dataclass(slots=True)
class State:
    """Sources go by their keys here (`history_text.key_of`)."""

    path: Path
    zone: str
    # The mark: every file is clean of these first values of the list, and this version of the rule for secrets went through
    # all of them. The list is always as far as this or further.
    secrets: Which
    rule: str = ""
    # The revision in which each source was read, and how many files it had once all it said stood in them.
    read: dict[str, str] = field(default_factory=dict[str, str])
    # What belongs together, also if T3 no longer says so: the threads of a session, and whom a helper worked for or what a
    # session was forked from.
    links: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    helpers: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    # What a person forgot, with the day.
    forgotten: dict[str, str] = field(default_factory=dict[str, str])
    # The sources with something that could not be read: the name as it stands in the text, and how much.
    unread: dict[str, tuple[str, int]] = field(
        default_factory=dict[str, tuple[str, int]]
    )
    # The sessions that T3 ran and has no thread for. Nothing of them is written.
    alone: list[str] = field(default_factory=list[str])
    # Files of the text that something else changed.
    damaged: list[str] = field(default_factory=list[str])
    # The last run: when it `began` and `ended`, its `error` and `where` that was, the last `good` one, and what it
    # counted.
    run: dict[str, Any] = field(default_factory=dict[str, Any])

    def save(self) -> None:
        said = {k: v for k, v in asdict(self).items() if k != "path"}
        atomic_write(self.path, json.dumps(_whole(self.zone, said)).encode())


def _whole(zone: str, said: object) -> dict[str, object]:
    seal = hashlib.sha256(json.dumps(said).encode()).hexdigest()
    return {"form": _FORM, "zone": zone, "seal": seal, "state": said}


def look(config: Settings) -> State | None:
    """How the text stands, or ``None`` if there is none yet. A folder with anything else in it is not ours."""
    path = config.root / _STATE
    if not path.exists():
        if config.root.is_dir() and any(
            p.name[0] != "." for p in config.root.iterdir()
        ):
            raise HarnessError("history_dir_not_empty", paths=[config.root])
        return None
    code = "history_state_damaged"
    try:
        raw = cast(dict[str, Any], read_state(path))
        # Another version may seal in another way, so its form is looked at first.
        if raw["form"] != _FORM:
            code = "history_form_changed"
        elif raw["zone"] != config.zone.key:
            code = "history_zone_changed"
        elif raw == _whole(raw["zone"], raw["state"]):
            said = raw["state"] | {"secrets": Which(*raw["state"]["secrets"])}
            return State(path, **said)
    except HarnessError as exc:
        if exc.code != "state_file_invalid":
            raise
    except LookupError, TypeError:
        pass
    raise HarnessError(code, paths=[path])
