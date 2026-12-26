"""The word of a reader is one line, `<piece> READY yes|no <commits>`. Nothing else is one, so that nobody has to guess what was meant.

A yes that is missed costs a question. One that was never said puts something live that nobody has read."""

import re
from collections.abc import Iterator
from typing import Final, NamedTuple

UNIT: Final = 60
_ID: Final = r"[0-9a-f]{40}(?:\.\.[0-9a-f]{40})?"
_WORD: Final = re.compile(
    rf"(?:and )?(?P<unit>\S.*?) READY (?P<word>yes|no) +(?P<ids>{_ID}(?:(?:,? and |[ ,;]+){_ID})*)(?=[ ,;.]|$)[ ,;.]*"
)
# In a no a short ID counts as well. Letters alone can be a word.
_SHORT: Final = r"\b(?=[a-f]*\d)[0-9a-f]{7,40}\b(?:\.\.[0-9a-f]{7,40}\b)?"
# What only looks like one. A reader hears of it, so it has to stand where a word would stand.
_LIKE: Final = re.compile(
    r"(?P<unit>.{0,80}?)\bREADY\b(?: FOR [A-Z ]+)?\W{0,4}(?:yes|no)\b(?!\s*[|/]\s*(?:yes|no)\b).*\b[0-9a-f]{7,}\b",
    re.I,
)
# A word in a line that is wrong otherwise. `READY yes|no` is none.
_LOOSE: Final = re.compile(r"\bREADY\b\W{0,4}(yes|no)\b(?!\W*(?:or\b|[|/])\W*(?:yes|no)\b)", re.I)  # fmt: skip
# A sentence about a word, an order or a condition. A piece can be called ASKED ONCE.
_TALK: Final = re.compile(
    r"\b(?:(?:NOT|NEVER|[Nn]o|[Nn]ot|[Nn]or|[Nn]ever|[Nn]obody|[Ii]f|[Oo]nce|[Ww]hen|[Uu]ntil|[Uu]nless|[Oo]r|[Ee]ither|[Pp]lease"
    r"|[Ss]ays?|[Ss]aid|[Ww]ould|[Ww]ill|[Ww]rite|[Aa]nswer|[Rr]eply|[Ee]xample|[Ii]s|[Ii]t)\b)|n't\b|[<>]"
)


class Said(NamedTuple):
    """One word. `place` is which one in its line, and an ID is a commit or two with `..` between them."""

    line: int
    place: int
    unit: str
    yes: bool
    ids: tuple[str, ...]


def said(text: str, own: bool = True) -> list[Said]:
    """Every word in a text. In a page or a message to somebody (`own` is false) a yes between ``` or ` is an example of what to say:
    orders write it like that, and readers don't. A no holds even if its line is wrong otherwise."""
    out: list[Said] = []
    for n, row, shown in _rows(text):
        for place, (unit, yes, ids) in enumerate(_words(row) or _noes(row)):
            if own or not (yes and (shown or "`" in row)):
                out.append(Said(n, place, unit, yes, ids))
    return out


def odd(text: str) -> list[int]:
    """The lines that look like a word and don't have its form, so that nobody takes them for one."""
    return [
        n
        for n, row, shown in _rows(text)
        if not shown
        and (like := _LIKE.match(_plain(row)))
        and not _TALK.search(like["unit"])
        and not _words(row)
    ]


def numbers(unit: str) -> set[str]:
    """The tickets in a name. A day and an hour are none."""
    day = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
    unit = re.sub(rf"(?<!\d)\d\d?/\d\d?(?:/\d{{2,4}})?(?!\d)|\b\d\d?:\d\d\b|\b\d\d? {day}\b|\b{day} \d\d?\b", " ", unit)  # fmt: skip
    return set(re.findall(r"(?<!\w)\d{2,5}(?=[A-Za-z]?\b)", unit.replace("_", " ")))


def _rows(text: str) -> Iterator[tuple[int, str, bool]]:
    """The lines that nobody quotes, and whether each stands between ```."""
    shown = False
    for n, row in enumerate(text.split("\n"), 1):
        if row.lstrip().startswith("```"):
            shown = not shown
        elif not row.lstrip().startswith(">"):
            yield n, row, shown


def _plain(row: str) -> str:
    return re.sub(r"^(?:[-+] |\d+[.)] |#+ )\s*", "", re.sub(r"[*`]", "", row).strip())


def _words(row: str) -> list[tuple[str, bool, tuple[str, ...]]]:
    """The words of a line, if it holds nothing else."""
    row, at = _plain(row), 0
    out: list[tuple[str, bool, tuple[str, ...]]] = []
    while at < len(row):
        one = _WORD.match(row, at)
        if one is None or not _names(one["unit"]):
            return []
        out.append((one["unit"], one["word"] == "yes", tuple(dict.fromkeys(re.findall(_ID, one["ids"])))))  # fmt: skip
        at = one.end()
    return out


def _noes(row: str) -> list[tuple[str, bool, tuple[str, ...]]]:
    """Each no in a line that doesn't have the form. Where a yes names the same commit beside it, both are an example."""
    # What stands before a word, the word, and what follows it up to the next one.
    first, *said = _LOOSE.split(_plain(row))
    before, shown = [first, *said[1::2]], set[str]()
    out: list[tuple[str, bool, tuple[str, ...]]] = []
    for unit, word, rest in zip(before, said[::2], said[1::2], strict=False):
        # What stands in brackets is mostly what it stands on.
        ids = re.findall(_SHORT, re.sub(r"\([^)]*\)", "", rest)) or re.findall(_SHORT, rest)  # fmt: skip
        if word.lower() == "yes":
            shown.update(ids)
        elif ids:
            name = re.split(rf"[.:;,(|\]]\s*|{_ID}\s*", unit.strip())[-1]
            out.append((name if _names(name) else "", False, tuple(dict.fromkeys(ids))))
    return [one for one in out if not shown.intersection(one[2])]


def _names(unit: str) -> bool:
    """A name, and not a sentence or a cell of a table."""
    return len(unit) <= UNIT and not re.search(r"[.:;?!|](?:\s|$)", unit) and not re.search(f"{_TALK.pattern}|{_ID}", unit)  # fmt: skip
