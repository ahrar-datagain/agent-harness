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
# Work whose result is code that somebody hands in.
WRITING_KINDS: Final[tuple[str, ...]] = ("writer", "hard_change")

REASONS: Final[tuple[str, ...]] = (
    "owner_directive",
    "same_thread_continuity",
    "independence",
    "domain_fit",
    "capacity",
    "trial",
    "other",
)
