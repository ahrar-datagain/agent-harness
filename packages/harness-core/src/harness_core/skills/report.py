"""Independent readiness evidence. Output uses caller indices, never private paths."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

type Outcome = Literal["ok", "failed", "degraded", "unmeasured"]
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
class Discovery:
    """Evidence from this run's effective provider listing. None means inconclusive."""

    home: Home
    skill: str
    release_id: str
    listed: bool | None


@dataclass(frozen=True)
class Observation:
    release_id: str
    outcome: Outcome

    @property
    def coverage(self) -> dict[str, int]:
        return {"expected": 1, "observed": int(self.outcome in ("ok", "failed"))}

    @property
    def gaps(self) -> tuple[str, ...]:
        return () if self.outcome == "ok" else (self.outcome,)

    def to_dict(self) -> dict[str, object]:
        return {
            "release_id": self.release_id,
            "outcome": self.outcome,
            "coverage": self.coverage,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True)
class Row:
    home: int
    skill: int
    before: State
    before_reason: str | None
    state: State
    action: str
    reason: str | None
    observations: Mapping[str, Observation]
    backups: tuple[Path, ...] = field(default=(), repr=False)
    """Where each folder is that was taken out of this place."""
    receipt_key: str | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, object]:
        return {
            "home": self.home,
            "skill": self.skill,
            "before": self.before,
            "before_reason": self.before_reason,
            "state": self.state,
            "action": self.action,
            "reason": self.reason,
            "backup": bool(self.backups),
            "observations": {
                name: value.to_dict() for name, value in self.observations.items()
            },
        }


@dataclass(frozen=True)
class Report:
    release_id: str | None
    rows: tuple[Row, ...]
    hashed_files: int
    issue: str | None = None
    skill_names: tuple[str, ...] = field(default=(), repr=False)

    @property
    def coverage(self) -> Outcome:
        return (
            "degraded"
            if self.issue or any(row.state == "unverifiable" for row in self.rows)
            else "ok"
        )

    @property
    def ok(self) -> bool:
        return (
            self.issue is None
            and bool(self.rows)
            and all(
                row.state == "ok"
                and row.reason is None
                and row.observations["skill_discovered"].outcome in ("ok", "unmeasured")
                for row in self.rows
            )
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "release_id": self.release_id,
            "ok": self.ok,
            "coverage": self.coverage,
            "issue": self.issue,
            "hashed_files": self.hashed_files,
            "rows": [row.to_dict() for row in self.rows],
        }
