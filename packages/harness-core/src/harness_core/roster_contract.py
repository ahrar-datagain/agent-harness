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


def task_text(text: str) -> str:
    return "".join(c for c in " ".join(text.split()) if c.isprintable())
