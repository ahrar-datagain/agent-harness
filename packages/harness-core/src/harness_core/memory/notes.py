import functools
import json
import re
import unicodedata
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, NamedTuple

if TYPE_CHECKING:
    from harness_core import leak

TYPES: Final = ("user", "feedback", "project", "reference")
UNKNOWN: Final = "unknown"
INDEX_NAME: Final = "MEMORY.md"
INDEX_BUDGET_BYTES: Final = 20_000
INDEX_BUDGET_LINES: Final = 150
MAX_CITES: Final = 64
HEAD_BYTES: Final = 64 * 1024

_LABEL: Final = re.compile(r"^\W*(SUPERSEDED|OBSOLETE|RETIRED|ARCHIVED|DEPRECATED)\b")
_CREDENTIAL_WORDS: Final = re.compile(
    r"(secret|token|passw|credential|apikey|api_key|\.env|private_key|\bkey\b)", re.I
)
_FIELD: Final = re.compile(r"^([ \t]*)([A-Za-z_][\w-]*):[ \t]*(.*)$")
_CLOSE: Final = re.compile(r"---[ \t]*")
_HEADING: Final = re.compile(r"#{1,6}[ \t]+(.+?)[ \t]*")
_MD_LINK: Final = re.compile(r"\]\(<?([^)>#\s]+\.md)>?(?:#[^)]*)?\)")
_WIKI: Final = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_URL: Final = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+")
_PATH: Final = re.compile(
    r"(?<![\w/.~-])((?:~/|\.{1,2}/|/)?(?:[\w.@+-]+/)+[\w.@+-]*[\w@+-]\.[A-Za-z][A-Za-z0-9]{0,7})(?![\w/-])"
)
_BARE: Final = re.compile(r"`([\w@+-][\w.@+-]*\.[A-Za-z][A-Za-z0-9]{0,7})`")
_TOKEN: Final = re.compile(r"[^\W_]+")


@dataclass(frozen=True)
class Note:
    name: str
    description: str
    type: str
    heading: str
    body: str


@dataclass(frozen=True)
class Reading:
    note: Note
    hidden: int
    labelled: bool
    supersedes: str


class _Field(NamedTuple):
    value: str = ""
    line: int = 0


@functools.cache
def _token_shapes() -> leak.Ruleset:
    from harness_core import leak

    return leak.Ruleset.local(
        None, classes=frozenset(c for c in leak.ALL_CLASSES if c.startswith("token."))
    )


def token_shape_hits(text: str) -> list[leak.Hit]:
    from harness_core import leak

    return list(leak.scan_text(_token_shapes(), text, path="note").hits)


def credential_lines(text: str) -> frozenset[int]:
    from harness_core import credential_text

    found = credential_text.find(text)
    if not found:
        return frozenset()
    starts = [0, *(m.end() for m in re.finditer("\n", text))]
    return frozenset(
        number
        for place in found
        for number in range(
            bisect_right(starts, place.start),
            bisect_right(starts, max(place.start, place.end - 1)) + 1,
        )
    )


def visible(text: str) -> tuple[list[str], set[int]]:
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    hidden = set(credential_lines("\n".join(lines)))
    return ["" if n in hidden else line for n, line in enumerate(lines, 1)], hidden


def credential_word(rel: str) -> bool:
    return bool(_CREDENTIAL_WORDS.search(rel))


@functools.lru_cache(maxsize=1 << 14)
def credential_named(rel: str) -> bool:
    if credential_word(rel):
        return True
    parts = {name.removesuffix(".md") for name in rel.split("/")}
    if any(credential_lines(part) for part in {rel, *parts}):
        return True
    if "/" not in rel:
        return False
    from harness_core.leak.builtins import path_classes

    return bool({"file.env", "file.credential_location"} & set(path_classes(rel)))


def fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    return list(dict.fromkeys(_TOKEN.findall(fold(text))))


def utc_date(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%d")


def _unquoted(value: str) -> str:
    if len(value) < 2 or value[0] != value[-1] or value[0] not in "\"'":
        return value
    if value[0] == "'":
        return value[1:-1].replace("''", "'")
    try:
        text = json.loads(value)
    except ValueError:
        return value[1:-1]
    return text if isinstance(text, str) else value[1:-1]


def plain(text: str) -> str:
    return (
        text
        if text.isprintable()
        else "".join(c if c.isprintable() else " " for c in text)
    )


def _frontmatter(
    lines: Sequence[str],
) -> tuple[dict[str, _Field], dict[str, _Field], int]:
    top: dict[str, _Field] = {}
    nested: dict[str, _Field] = {}
    if lines[0].rstrip() != "---":
        return top, nested, 0
    close = next((n for n in range(1, len(lines)) if _CLOSE.fullmatch(lines[n])), 0)
    section = ""
    for number, line in enumerate(lines[1:close], 2):
        match = _FIELD.match(line)
        if match is None:
            continue
        indent, key, value = match.groups()
        field = _Field(plain(_unquoted(value.strip())), number)
        if not indent:
            section = "" if field.value else key
            top.setdefault(key, field)
        elif section == "metadata":
            nested.setdefault(key, field)
    return top, nested, close + 1 if close else 0


def read(text: str, *, file: str) -> Reading:
    lines, hidden = visible(text)
    top, nested, start = _frontmatter(lines)
    none, stem = _Field(), plain(file.removesuffix(".md"))
    first = heading = none
    for number, line in enumerate(lines[start:], start + 1):
        if not first.value and line.strip():
            first = _Field(plain(line.strip()[:200]), number)
        if line.startswith("#") and (found := _HEADING.fullmatch(line)):
            heading = _Field(plain(found.group(1)), number)
            break
    named = top.get("name", none)
    if credential_lines(named.value):
        hidden.add(named.line)
        named = none
    name, description = named.value or stem, ""
    for said in (top.get("description", none), heading, first):
        if not said.value or said.line in hidden:
            continue
        if credential_lines(said.value) or credential_lines(f"{name}: {said.value}"):
            hidden.add(said.line)
            continue
        description = said.value
        break
    title = "" if heading.line in hidden else heading.value
    kind = (nested.get("type", none).value or top.get("type", none).value).lower()
    rest = ("" if n in hidden else line for n, line in enumerate(lines, 1) if n > start)
    note = Note(
        name=name,
        description=description,
        type=kind if kind in TYPES else UNKNOWN,
        heading=title,
        body="\n".join(rest).lstrip("\n"),
    )
    return Reading(
        note,
        len(hidden),
        any(_LABEL.search(text) for text in (name, description, title)),
        nested.get("supersedes", none).value or top.get("supersedes", none).value,
    )


def links_in(text: str) -> set[str]:
    return {
        *(target.removeprefix("./") for target in _MD_LINK.findall(text)),
        *(name.strip() for name in _WIKI.findall(text)),
    }


def cites(body: str) -> tuple[tuple[str, ...], int]:
    text = _URL.sub(" ", body)
    found = [p[2:] if p.startswith("./") else p for p in _PATH.findall(text)]
    every = list(dict.fromkeys([*found, *_BARE.findall(text)]))
    return tuple(every[:MAX_CITES]), len(every)
