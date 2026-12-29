"""Independent readiness evidence. Output uses caller indices, never private paths."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

type State = Literal[
    "ok",
    "missing",
    "foreign",
    "drifted",
    "broken_link",
    "stale_link",
    "layout_mismatch",
    "incomplete",
    "unverifiable",
]


@dataclass(frozen=True)
class Home:
    provider: str
    skills_dir: Path
    mode: Literal["link", "copy"] = "link"


@dataclass(frozen=True)
class Row:
    home: int
    skill: int
    state: State
    action: str
    reason: str | None
    backups: tuple[Path, ...] = field(default=(), repr=False)
    """Where each folder is that was taken out of this place."""
    receipt_key: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Report:
    rows: tuple[Row, ...]
    issue: str | None = None
    skill_names: tuple[str, ...] = field(default=(), repr=False)
