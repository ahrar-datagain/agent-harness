"""The ``[memory]`` table of a workspace's ``.harness.toml``. `validate_memory` is pure: no I/O, no heavy import."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from harness_core.errors import HarnessError

READERS: Final = frozenset({"claude", "codex", "antigravity", "shell", "any"})
"""Who a workspace may let read its project notes: a provider `stores.caller` can tell, ``shell`` (a caller with no sign
of an agent at all), or ``any`` (every caller, named or not). A name no caller ever has would lock everybody out,
so it is refused."""
KEEPERS: Final = ("claude", "shell")
"""A Claude session, whose program keeps the notes, and a person at a terminal. They alone may name a file of another
project's notes."""
DEFAULT_PROJECT_READERS: Final[tuple[str, ...]] = ("any",)
"""Who gets a project's notes where no table names somebody: everybody, by the owner's ruling of 21 December 2026.
This line is the whole default. With `KEEPERS` here, a project's notes stay closed until its table opens them."""
_WORDS: Final = {
    "claude": "Claude sessions",
    "codex": "Codex sessions",
    "antigravity": "Antigravity sessions",
    "shell": "a person at a terminal",
    "any": "everybody",
}


@dataclass(frozen=True)
class MemoryPolicy:
    project_readers: tuple[str, ...] = field(
        default_factory=lambda: DEFAULT_PROJECT_READERS
    )
    old_after_days: int = 60
    """A status note this many days behind the newest note of its folder is given after the others, and marked."""
    max_note_bytes: int = 4 << 20


def in_words(readers: Sequence[str]) -> str:
    """Readers as a person says them: "Claude sessions and a person at a terminal"."""
    *most, last = [_WORDS[name] for name in readers] or ["nobody"]
    return f"{', '.join(most)} and {last}" if most else last


def _bad(key: str, reason: str) -> HarnessError:
    return HarnessError(
        "workspace_policy_invalid", detail={"key": f"memory.{key}", "reason": reason}
    )


def _integer(key: str, value: object) -> int:
    if type(value) is not int or value < 1:
        raise _bad(key, "expected_integer_from_1")
    return value


def validate_memory(raw: Mapping[str, Any]) -> MemoryPolicy:
    """Only a table this build fully understands is accepted. An unknown key is refused, never ignored."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "project_readers":
            names = cast(list[object], value) if isinstance(value, list) else None
            if names is None or any(
                type(name) is not str or name not in READERS for name in names
            ):
                raise _bad(key, "expected_known_providers")
            out[key] = tuple(dict.fromkeys(cast(list[str], names)))
        elif key in ("old_after_days", "max_note_bytes"):
            out[key] = _integer(key, value)
        else:
            raise _bad(key, "unknown_key")
    return MemoryPolicy(**out)


def load(workspace: Path) -> MemoryPolicy:
    from harness_core.workspace_policy import load_section

    return validate_memory(load_section(workspace, "memory"))
