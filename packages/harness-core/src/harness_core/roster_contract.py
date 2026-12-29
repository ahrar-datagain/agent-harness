"""The kinds of work that somebody asks a model for."""

from typing import Final

KINDS: Final[tuple[str, ...]] = (
    "writer",
    "hard_change",
    "review",
    "evaluate",
    "plan_challenge",
    "audit",
    "research",
    "design",
    "docs",
    "probe",
)
