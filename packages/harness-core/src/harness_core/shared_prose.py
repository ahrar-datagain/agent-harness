import re
from collections.abc import Iterator
from typing import Final

RULE: Final = "arch.project_policy"
MESSAGE: Final = "This instruction assumes a particular kind of product."
FIX: Final = "Keep shared instructions general. Put product requirements in the project's own instructions."

_POLICY: Final = re.compile(
    r"\b(?:(?:money|payments?|invoices?)\s+\(?"
    r"(?:amounts?|files?|flows?|polic(?:y|ies)|changes?|must|require|need)"
    r"|(?:for|on|involving|check|verify|approve|process|reconcile)\s+"
    r"(?:(?:any|each|every|all|the)\s+)?(?:payments?(?!\s+required\b)|invoices?)"
    r"|(?:checks?|verify|calculate|recompute|reconcile)\s+(?:(?:the|all)\s+)?amounts"
    r"(?!\s+of\b))\b",
    re.IGNORECASE,
)


def lines(text: str) -> Iterator[int]:
    plain = text.replace("**", "").replace("__", "")
    line, start = 1, 0
    for match in _POLICY.finditer(plain):
        line += plain.count("\n", start, match.end())
        start = match.end()
        yield line
