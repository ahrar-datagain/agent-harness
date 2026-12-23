"""Read one memory note. A note is ordinary Markdown, usually with a small frontmatter block.

Claude Code writes ``name`` and ``description`` at the top level and the type either there or under ``metadata:``.
Some notes have no frontmatter. A strict YAML parser rejects real notes (an unquoted colon in a description is
enough), so the block is read line by line and whatever cannot be read is simply absent.
"""

import functools
import hashlib
import json
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from harness_core import leak

TYPES: Final = ("user", "feedback", "project", "reference")
UNKNOWN: Final = "unknown"
INDEX_NAME: Final = "MEMORY.md"
INDEX_BUDGET_BYTES: Final = 20_000
INDEX_BUDGET_LINES: Final = 150
"""The standing limit on a hand-kept index. Claude Code itself stops reading at 25 KB or 200 lines."""
HUB_LINKS: Final = 10
"""A note with this many links is a list of other notes, not a note that depends on them."""
MAX_CITES: Final = 64
"""Cited files kept per note. `Note.cites_total` keeps the real count, so a cut is always visible."""
HEAD_BYTES: Final = 64 * 1024
"""What is read of a note whose body is over the size limit: enough for its name, description and heading."""

NOT_SHOWN: Final = (
    "[line {line} of {file} is not shown: it matches a credential pattern]"
)
"""What stands in for a note's description when the line it comes from is a credential line."""

MAP_MARK: Final = "<!-- harness-memory-map v1 sha256:"
"""How a generated start map is known: this, the first sixteen characters of the SHA-256 of everything after the first
line, and `` -->``. A map that somebody edited no longer matches."""
_MAP_LINE: Final = re.compile(re.escape(MAP_MARK) + r"([0-9a-f]{16}) -->")
_LABEL: Final = re.compile(r"^\W*(SUPERSEDED|OBSOLETE|RETIRED|ARCHIVED|DEPRECATED)\b")
_STANDING: Final = re.compile(
    r"\b(owner|ruling|rule|rules|never|always|must|policy|decision|constraint|standing|do not|don't)\b",
    re.I,
)
_CREDENTIAL_WORDS: Final = re.compile(
    r"(secret|token|passw|credential|apikey|api_key|\.env|private_key|\bkey\b)", re.I
)
_FIELD: Final = re.compile(r"^([ \t]*)([A-Za-z_][\w-]*):[ \t]*(.*)$")
_CLOSE: Final = re.compile(r"^---[ \t]*$", re.M)
_HEADING: Final = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.M)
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
    modified: int | None
    """The note's own ``modified`` stamp in seconds since the epoch, when it has a readable one."""
    link_count: int
    cites: tuple[str, ...]
    cites_total: int

    @property
    def labelled(self) -> bool:
        """Its name, description or first heading starts with a word that says it is over, such as OBSOLETE."""
        return any(
            _LABEL.search(text) for text in (self.name, self.description, self.heading)
        )

    @property
    def standing(self) -> bool:
        """Its name or description has a word of a standing rule, such as "never" or "owner"."""
        return bool(_STANDING.search(f"{self.name} {self.description}"))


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
    """The 1-based numbers of the lines of a note that are never indexed and never printed, for any reader.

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
    """Case and accents folded the way the search index's tokenizer folds them."""
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    """The distinct words of a question, in order."""
    return list(dict.fromkeys(_TOKEN.findall(fold(text))))


def utc_date(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%d")


def _split(text: str) -> tuple[str, str]:
    """(frontmatter block, body). A block that never closes is not frontmatter."""
    if not text.startswith("---"):
        return "", text
    first, _, rest = text.partition("\n")
    if first.strip() != "---":
        return "", text
    close = _CLOSE.search(rest)
    if close is None:
        return "", text
    return rest[: close.start()], rest[close.end() :].lstrip("\n")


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


def _fields(block: str) -> tuple[dict[str, str], dict[str, str]]:
    top: dict[str, str] = {}
    nested: dict[str, str] = {}
    section = ""
    for line in block.split("\n"):
        match = _FIELD.match(line)
        if match is None:
            continue
        indent, key, value = match.groups()
        value = _unquoted(value.strip())
        if not indent:
            section = "" if value else key
            top.setdefault(key, value)
        elif section == "metadata":
            nested.setdefault(key, value)
    return top, nested


def _seconds(value: str) -> int | None:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp())


def sealed(body: str) -> str:
    """The text of a start map with the first line that marks it as generated."""
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    return f"{MAP_MARK}{digest} -->\n{body}"


def is_generated(text: str) -> bool:
    """Whether ``text`` is a start map exactly as it was generated."""
    return text == sealed(text.partition("\n")[2])


def is_edited(text: str) -> bool:
    """Whether ``text`` began as a start map and was changed since: its mark is there, wherever it is now."""
    return not is_generated(text) and any(
        _MAP_LINE.fullmatch(line.rstrip("\r")) for line in text.split("\n")
    )


def links_in(text: str) -> set[str]:
    """What a text links to: the paths of Markdown links and the names of ``[[links]]``."""
    return {
        *(target.removeprefix("./") for target in _MD_LINK.findall(text)),
        *(name.strip() for name in _WIKI.findall(text)),
    }


def _cites(body: str) -> list[str]:
    text = _URL.sub(" ", body)
    found = [p[2:] if p.startswith("./") else p for p in _PATH.findall(text)]
    return list(dict.fromkeys([*found, *_BARE.findall(text)]))


def source_lines(text: str) -> tuple[int, int]:
    """The 1-based numbers of the lines `parse` takes a note's name and description from, in that order. 0 means
    the note has no such line (its name is then the file's name)."""
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    name = description = body = 0
    if lines[0].strip() == "---":
        close = next(
            (n for n in range(1, len(lines)) if _CLOSE.fullmatch(lines[n])), None
        )
        if close is not None:
            body = close + 1
            seen: set[str] = set()
            for n in range(1, close):
                match = _FIELD.match(lines[n])
                if match is None or match.group(1) or match.group(2) in seen:
                    continue
                seen.add(match.group(2))
                if match.group(3).strip().strip("\"'"):
                    if match.group(2) == "name":
                        name = n + 1
                    elif match.group(2) == "description":
                        description = n + 1
    if not description:
        rest = range(body, len(lines))
        heading = next((n for n in rest if _HEADING.fullmatch(lines[n])), None)
        first = next((n for n in rest if lines[n].strip()), None)
        chosen = heading if heading is not None else first
        description = chosen + 1 if chosen is not None else 0
    return name, description


def parse(text: str, *, stem: str) -> Note:
    """Never raises: a note that cannot be read as expected is still a note, with fewer known fields."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    block, body = _split(text)
    top, nested = _fields(block)
    kind = (nested.get("type") or top.get("type") or "").lower()
    heading = _HEADING.search(body)
    title = heading.group(1) if heading else ""
    first_line = next((ln.strip() for ln in body.split("\n") if ln.strip()), "")
    cited = _cites(body)
    return Note(
        name=top.get("name") or stem,
        description=top.get("description") or title or first_line[:200],
        type=kind if kind in TYPES else UNKNOWN,
        heading=title,
        body=body,
        modified=_seconds(nested.get("modified") or top.get("modified") or ""),
        link_count=len(_WIKI.findall(body)) + len(_MD_LINK.findall(body)),
        cites=tuple(cited[:MAX_CITES]),
        cites_total=len(cited),
    )


@dataclass(frozen=True)
class Reading:
    """A note as the harness uses it."""

    note: Note
    """The note without its hidden lines: all that is ever indexed or shown."""
    hidden: tuple[int, ...]
    """The 1-based numbers of the lines left out."""
    labelled: bool
    standing: bool
    links: int
    """These three come from the whole note, hidden lines too: they decide whether it may retire, and tell no text."""


def read(text: str, *, file: str) -> Reading:
    """Take out every line that `credential_lines` names, and the lines the name and the description come from where
    the rule matches what would be shown of them. A quoted value can say with an escape what its line does not
    say, and a name and a description are shown side by side."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    stem = file.removesuffix(".md")
    whole = parse(text, stem=stem)
    named, described = source_lines(text)
    hidden = set(credential_lines(text))
    if credential_lines(whole.name):
        hidden.add(named)
    name = stem if named in hidden else whole.name
    if credential_lines(whole.description) or credential_lines(
        f"{name}: {whole.description}"
    ):
        hidden.add(described)
    hidden.discard(0)
    note = whole
    if hidden:
        kept = enumerate(text.split("\n"), 1)
        note = parse("\n".join("" if n in hidden else s for n, s in kept), stem=stem)
    if described in hidden:
        marker = NOT_SHOWN.format(line=described, file=file)
        note = replace(note, description=marker)
    return Reading(
        note, tuple(sorted(hidden)), whole.labelled, whole.standing, whole.link_count
    )
