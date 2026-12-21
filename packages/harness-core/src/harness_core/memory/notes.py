"""Read one memory note. A note is ordinary Markdown, usually with a small frontmatter block.

Claude Code writes ``name`` and ``description`` at the top level and the type either there or under ``metadata:``.
Some notes have no frontmatter. A strict YAML parser rejects real notes (an unquoted colon in a description is
enough), so the block is read line by line and whatever cannot be read is simply absent.
"""

import functools
import json
import re
import unicodedata
from dataclasses import dataclass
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

_CREDENTIAL_WORDS: Final = re.compile(
    r"(secret|token|passw|credential|apikey|api_key|\.env|private_key|\bkey\b)", re.I
)
_WORDS: Final = r"(?:secrets?|tokens?|passw\w*|passphrases?|credentials?|api[_-]?keys?|private[_-]?keys?|\bkeys?)\b"
_AFTER: Final = r"[\"'`*_)\]]*\s*(?:[:=]|\b(?:is|was|are)\b)[\"'`*_(\[\s]*\S{4,}"
_CREDENTIAL_VALUE: Final = re.compile(
    "(?:" + _WORDS + r"|(?<!\w)(?:pwd|pass)\b)" + _AFTER + r"|\bbearer\s+[\"'`]?\S{4,}"
    r"|(?<![A-Za-z0-9])auth\b[\"'`*_)\]]*\s*[:=][\"'`*_(\[\s]*\S{4,}",
    re.I,
)
"""A credential named in words with a value beside it: ``password is …``, ``token: …``, ``API_KEY=…``,
``pwd: …``, ``pass = …``, ``bearer …``, ``auth: …``. The word alone ("the key point", "token budget", "the
tests pass", "the auth flow") is not a value and is not matched."""
_CREDENTIAL_WORD: Final = re.compile(_WORDS, re.I)
"""The words that make a table cell or a table heading a credential's. The short forms are left out here on
purpose: a column headed "Pass" is a test result far more often than a password."""
_PIPE: Final = re.compile(r"(?<!\\)\|")
_RULE_CELL: Final = re.compile(r"\s*:?-+:?\s*")
_VALUE: Final = re.compile(r"\S{4,}")
_BLOCK_END: Final = re.compile(r"-----END [A-Z0-9 ]+-----")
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
    supersedes: str
    link_count: int
    targets: tuple[str, ...]
    """What it links to: ``[[name]]`` slugs and the file names of Markdown links."""
    cites: tuple[str, ...]
    cites_total: int


@functools.cache
def _token_shapes() -> leak.Ruleset:
    from harness_core import leak

    return leak.Ruleset.local(
        None, classes=frozenset(c for c in leak.ALL_CLASSES if c.startswith("token."))
    )


def token_shapes_id() -> str:
    """What identifies the token shapes `credential_lines` goes by: the leak engine's own digest of its rules,
    which changes with any edit to them. A search cache built under another one is read again."""
    from harness_core.leak import builtins

    return builtins.BUILTIN_DIGEST


def token_shape_hits(text: str) -> list[leak.Hit]:
    """Where a note holds a token shape. Such a note is refused when it is written through the harness."""
    from harness_core import leak

    return list(leak.scan_text(_token_shapes(), text, path="note").hits)


def credential_lines(text: str) -> frozenset[int]:
    """The 1-based numbers of the lines of a note that are never indexed and never printed, for any reader.

    A line is one when it holds
    - a token shape the leak engine knows: an API key, a connection string with a user and a password before
      the host, a private key block through its last line;
    - a credential named in words with a value beside it (`_CREDENTIAL_VALUE`);
    - a table row with a credential word in one cell and four or more characters in a later cell;
    - a row of a table whose heading row names a credential word, through the end of that table.

    ``text`` has no BOM and no CR. This is the one definition of the rule. Changing it changes what a search
    cache may hold, so `index.FORMAT` changes with it."""
    from harness_core import leak

    lines = text.split("\n")
    marked = {n for n, line in enumerate(lines, 1) if _CREDENTIAL_VALUE.search(line)}
    marked |= _table_lines(lines)
    for hit in leak.scan_text(_token_shapes(), text, path="note").hits:
        if not 1 <= hit.line <= len(lines):
            continue
        last = hit.line
        if hit.pattern_id == "token.pem":
            # The engine marks the first line of a key block; its body is the secret.
            closing = (
                n
                for n in range(hit.line, len(lines) + 1)
                if _BLOCK_END.search(lines[n - 1])
            )
            last = next(closing, len(lines))
        marked.update(range(hit.line, last + 1))
    return frozenset(marked)


def _cells(line: str) -> list[str] | None:
    """The cells of a line that has a pipe in it, without the empty piece before a leading pipe or after a
    trailing one. ``None`` for a line with no pipe."""
    if "|" not in line:
        return None
    parts = _PIPE.split(line.strip())
    if len(parts) < 2:
        return None
    if not parts[0].strip():
        parts.pop(0)
    if parts and not parts[-1].strip():
        parts.pop()
    return parts


def _table_lines(lines: list[str]) -> set[int]:
    """The 1-based numbers of table rows that hold, or sit under, a credential.

    A table is read only as far as this needs: a row is a line that starts with a pipe or has two; a heading is
    a line with a pipe whose next line is the rule of dashes; its body runs to the first line with no pipe."""
    marked: set[int] = set()
    at = 0
    while at < len(lines):
        cells = _cells(lines[at])
        if cells is None:
            at += 1
            continue
        named = next(
            (n for n, cell in enumerate(cells) if _CREDENTIAL_WORD.search(cell)), None
        )
        if named is not None:
            text = lines[at].strip()
            if (text.startswith("|") or text.count("|") >= 2) and any(
                _VALUE.search(cell) and not _RULE_CELL.fullmatch(cell)
                for cell in cells[named + 1 :]
            ):
                marked.add(at + 1)
            rule = _cells(lines[at + 1]) if at + 1 < len(lines) else None
            if rule and all(_RULE_CELL.fullmatch(cell) for cell in rule):
                at += 2
                while at < len(lines) and _cells(lines[at]) is not None:
                    marked.add(at + 1)
                    at += 1
                continue
        at += 1
    return marked


def credential_named(rel: str) -> bool:
    """A file whose name, or whose folder inside the store, suggests credentials. Such a file is never
    opened, moved or shown by name. The name is judged by the words the first archive run used; a path with a
    folder in it is also put to the leak engine's own rules about where credentials live."""
    if _CREDENTIAL_WORDS.search(rel.rsplit("/", 1)[-1]):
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
    wiki = [w.strip() for w in _WIKI.findall(body)]
    linked = [target.rsplit("/", 1)[-1] for target in _MD_LINK.findall(body)]
    cited = _cites(body)
    return Note(
        name=top.get("name") or stem,
        description=top.get("description") or title or first_line[:200],
        type=kind if kind in TYPES else UNKNOWN,
        heading=title,
        body=body,
        modified=_seconds(nested.get("modified") or top.get("modified") or ""),
        supersedes=nested.get("supersedes") or top.get("supersedes") or "",
        link_count=len(wiki) + len(linked),
        targets=tuple(dict.fromkeys([*wiki, *linked])),
        cites=tuple(cited[:MAX_CITES]),
        cites_total=len(cited),
    )
