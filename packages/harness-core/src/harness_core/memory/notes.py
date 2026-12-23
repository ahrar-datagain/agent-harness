"""Read one note. A note is ordinary Markdown, usually with a small frontmatter block.

Claude Code writes ``name`` and ``description`` at the top level and the type either there or under ``metadata:``.
Some notes have no frontmatter. A strict YAML parser rejects real notes (an unquoted colon in a description is
enough), so the block is read line by line and whatever cannot be read is simply absent.

`read` is the only way from a file to what the harness searches and shows. It takes out what looks like a credential
before anybody asks anything, so that no hidden word can change an answer.
"""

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
"""The standing limit on a hand-kept index. Claude Code itself stops reading at 25 KB or 200 lines."""
MAX_CITES: Final = 64
"""Cited files that are looked at for one note. `cites` tells the real count too, so a cut is always visible."""
HEAD_BYTES: Final = 64 * 1024
"""What is read of a note whose body is over the size limit: enough for its name, description and heading."""

NOT_SHOWN: Final = (
    "[line {line} of {file} is not shown: it matches a credential pattern]"
)
"""What stands in for a note's description when the line it comes from is a credential line."""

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
    """What of a note may be searched and shown."""

    name: str
    description: str
    type: str
    heading: str
    body: str


@dataclass(frozen=True)
class Reading:
    note: Note
    hidden: int
    """How many lines were left out."""
    labelled: bool
    """Its author says that it is over: its name, description or first heading starts with a word such as OBSOLETE."""
    supersedes: str
    """The note it says it takes over from, as `write.claim` words it. Like ``labelled`` it comes from the whole note, also
    from a line that is not shown: it decides what is current."""


class _Field(NamedTuple):
    value: str = ""
    line: int = 0
    """The 1-based number of the line it comes from. 0: from none."""


@functools.cache
def _token_shapes() -> leak.Ruleset:
    from harness_core import leak

    return leak.Ruleset.local(
        None, classes=frozenset(c for c in leak.ALL_CLASSES if c.startswith("token."))
    )


def token_shape_hits(text: str) -> list[leak.Hit]:
    """Where a note holds a token shape. Such a note is refused when it is written through the harness."""
    from harness_core import leak

    return list(leak.scan_text(_token_shapes(), text, path="note").hits)


def credential_lines(text: str) -> frozenset[int]:
    """The 1-based numbers of the lines of a note that are never searched and never printed, for any reader.

    `credential_text` says what a credential is. A note's line goes for every place it names, also a doubtful one such as
    "the token is expired": a harmless line left out costs one line in a search, and the note itself still has it."""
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


@functools.lru_cache(maxsize=1 << 14)
def credential_named(rel: str) -> bool:
    """A file whose name, or whose folder inside the store, suggests credentials or holds one. Such a file is never
    opened or shown by name. The name is judged by a list of words and by the rule for a note's lines. A path with a
    folder in it is also put to the leak engine's own rules about where credentials live."""
    if _CREDENTIAL_WORDS.search(rel.rsplit("/", 1)[-1]):
        return True
    parts = {name.removesuffix(".md") for name in rel.split("/")}
    if any(credential_lines(part) for part in {rel, *parts}):
        return True
    if "/" not in rel:
        return False
    from harness_core.leak.builtins import path_classes

    return bool({"file.env", "file.credential_location"} & set(path_classes(rel)))


def fold(text: str) -> str:
    """Case and accents folded the way the search's tokenizer folds them."""
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    """The distinct words of a question, in order."""
    return list(dict.fromkeys(_TOKEN.findall(fold(text))))


def utc_date(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%d")


def _unquoted(value: str) -> str:
    """A quoted scalar's text. Whatever does not read as one is kept as it stands, without its quotes."""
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
    """One line that a terminal shows as it is. A quoted value can hold a line end, a control sequence or half a character."""
    return (
        text
        if text.isprintable()
        else "".join(c if c.isprintable() else " " for c in text)
    )


def _frontmatter(
    lines: Sequence[str],
) -> tuple[dict[str, _Field], dict[str, _Field], int]:
    """The fields at the top level, those under ``metadata``, and how many lines the block takes. Of a key that is there
    twice the first counts. A block that never closes is not frontmatter."""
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
    """A note as the harness uses it. Never raises: what cannot be read as expected is still a note, with fewer known
    fields.

    Every line that `credential_lines` names goes, and so do a name and a description whose value the rule names once it is
    unquoted, or once the two stand side by side. Something safe takes their place, never another line of the note."""
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    hidden = set(credential_lines("\n".join(lines)))
    top, nested, start = _frontmatter(lines)
    body = enumerate(lines[start:], start + 1)
    first = next((_Field(ln.strip(), n) for n, ln in body if ln.strip()), _Field())
    heading = next(
        (
            _Field(plain(found.group(1)), n)
            for n, line in enumerate(lines[start:], start + 1)
            if line.startswith("#") and (found := _HEADING.fullmatch(line))
        ),
        _Field(),
    )
    none, stem = _Field(), plain(file.removesuffix(".md"))
    named = top.get("name", none)
    said = top.get("description", none)
    if not said.value:
        said = (
            heading if heading.value else _Field(plain(first.value[:200]), first.line)
        )
    name, description = named.value or stem, said.value
    labelled = any(_LABEL.search(text) for text in (name, description, heading.value))
    if named.line in hidden or credential_lines(name):
        hidden.add(named.line)
        name = stem
    if (
        said.line in hidden
        or credential_lines(description)
        or credential_lines(f"{name}: {description}")
    ):
        hidden.add(said.line)
        description = NOT_SHOWN.format(line=said.line, file=plain(file))
    hidden.discard(0)
    kind = (nested.get("type", none).value or top.get("type", none).value).lower()
    claim = nested.get("supersedes", none).value or top.get("supersedes", none).value
    rest = (
        "" if number in hidden else line
        for number, line in enumerate(lines[start:], start + 1)
    )
    note = Note(
        name=name,
        description=description,
        type=kind if kind in TYPES else UNKNOWN,
        heading="" if heading.line in hidden else heading.value,
        body="\n".join(rest).lstrip("\n"),
    )
    return Reading(note, len(hidden), labelled, claim)


def links_in(text: str) -> set[str]:
    """What a text links to: the paths of Markdown links and the names of ``[[links]]``."""
    return {
        *(target.removeprefix("./") for target in _MD_LINK.findall(text)),
        *(name.strip() for name in _WIKI.findall(text)),
    }


def cites(body: str) -> tuple[tuple[str, ...], int]:
    """The files a note names, at most `MAX_CITES` of them, and how many there are."""
    text = _URL.sub(" ", body)
    found = [p[2:] if p.startswith("./") else p for p in _PATH.findall(text)]
    every = list(dict.fromkeys([*found, *_BARE.findall(text)]))
    return tuple(every[:MAX_CITES]), len(every)
