"""Shared vocabulary for advice and recorded choices."""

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
# Work whose result is code that somebody hands in. Only these hand-ins say whether a
# model writes well here.
WRITING_KINDS: Final[tuple[str, ...]] = ("writer", "hard_change")

# Work that may try a new version out first. The rest is too costly to redo.
TRIAL_KINDS: Final[frozenset[str]] = frozenset({"writer", "research", "docs", "probe"})

REASONS: Final[tuple[str, ...]] = (
    "owner_directive",
    "same_thread_continuity",
    "independence",
    "domain_fit",
    "capacity",
    "trial",
    "other",
)
