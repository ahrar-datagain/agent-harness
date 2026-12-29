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
    r"(?!\s+of\b)"
    r"|tenant\s+(?:management|fairness|isolation|(?:and\s+user\s+)?visibility)"
    r"|idempoten(?:t|cy)\s+keys?\s+(?:with|including|must\s+include)\s+`?tenant_id"
    r"|threads?\s+with\s+client\s+data|no\s+client\s+data\s+on\s+(?:a\s+)?page"
    r"|show\s+(?:a|another)\s+client\s+what\s+is(?:n['’]t|\s+not)\s+theirs"
    r"|(?:never|do\s+not)\s+(?:type|enter)\s+(?![^.!?;]{0,112}\b(?:without|unless|outside)\b)"
    r"[^.!?;]{0,64}\b(?:card|bank)\b"
    r"[^.!?;]{0,24}\b(?:numbers?|details?))\b",
    re.IGNORECASE,
)


def lines(text: str) -> Iterator[int]:
    plain = text.replace("**", "").replace("__", "")
    line, start = 1, 0
    for match in _POLICY.finditer(plain):
        line += plain.count("\n", start, match.end())
        start = match.end()
        yield line
