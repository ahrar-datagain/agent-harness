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

# Work that may try a new version out first. The rest is too costly to redo.
TRIAL_KINDS: Final[frozenset[str]] = frozenset({"writer", "research", "docs", "probe"})
