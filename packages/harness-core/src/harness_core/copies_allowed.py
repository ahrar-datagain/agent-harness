"""What may go into the copy of unfinished work, and what is cut out of it.

Everything here is a list of what may. Whatever is on none of them stays out and is named, so a new kind of file can never
get in unseen. What goes in is text and code. Tables, pictures, office files, dumps and archives can hold somebody's data."""

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import credential_text, secret_files
from harness_core.errors import HarnessError
from harness_core.workspace_policy import invalid

RULE: Final = hashlib.sha256(
    b"".join(Path(one).read_bytes() for one in (__file__, secret_files.__file__))
    # It has the leak scan's own list in it.
    + credential_text.VERSION.encode()
).hexdigest()[:16]
"""Another one as soon as anything changes that decides what may go in. Then every file is looked at anew."""

SECTION: Final = "copies"
KINDS: Final = frozenset(
    "py pyi ts tsx mts js jsx mjs cjs css scss sh toml yml yaml md sql".split()
)
_NAMES: Final = frozenset(("dockerfile", "makefile"))
_KEPT_OUT: Final = frozenset((".lead-instruments",))
_SQL: Final = 300_000

LINK: Final = "120000"
PART: Final = "160000"
"""How Git marks a link, and a submodule."""

KIND: Final = "a kind that is never copied"
NAMED: Final = "its name says that it holds secrets"
LARGE: Final = "that go in"
FULL: Final = "leave room for"
NO_TEXT: Final = "no text in UTF-8"
ROWS: Final = "sql that may hold data"
"""How a reason ends why a file stays out."""
CUT: Final = "cut "
"""What was said of a file begins with this if it is in the copy without its secrets. Their kinds follow."""


# Branches and remote ones count by themselves, and have rules of their own.
_KEEPS: Final = re.compile(r"refs/(?!heads\b|remotes\b|stash\b)[^/]")


class Settings(NamedTuple):
    """`[copies]` in the policy of a project."""

    lines: tuple[str, ...] = ()
    """Lasting lines at the server beside the main one and those that `[migrations]` names."""
    old: tuple[str, ...] = ()
    """The beginnings of names that keep old states."""
    paths: tuple[str, ...] = ()
    """Files of other kinds that the project wants in. They count only after its lead has confirmed them."""
    file_mb: float = 2
    piece_mb: float = 100


def validate(raw: Mapping[str, Any]) -> Settings:
    """A wrong one is refused by its name, and an unknown one too: somebody relies on it."""

    def wrong(key: str, wanted: str) -> HarnessError:
        return invalid(".harness.toml", f"{SECTION}.{key}", wanted)

    known = Settings()
    for key, value in raw.items():
        if key not in known._fields:
            raise wrong(key, "unknown_key")
        if key.endswith("_mb"):
            if type(value) not in (int, float) or not 0 < value <= 100_000:
                raise wrong(key, "expected_megabytes")
            known = known._replace(**{key: float(value)})
            continue
        texts = cast(list[object], value) if isinstance(value, list) else [None]
        if not all(isinstance(one, str) and one.strip() for one in texts):
            raise wrong(key, "expected_list_of_texts")
        names = tuple(map(str, texts))
        if key == "old" and not all(map(_KEEPS.match, names)):
            raise wrong(key, "expected_names_below_refs")
        known = known._replace(**{key: names})
    return known


def why_not(path: str, mode: str) -> str:
    """Why a file must not go in, going by its path alone. Empty if it may."""
    parts = path.lower().split("/")
    name = parts[-1]
    # Here a template stays out too. Nobody misses it, and one that somebody has filled in is no template any more.
    if secret_files.by_path(path) or any(
        one.startswith(".env") or one in _KEPT_OUT for one in parts
    ):
        return NAMED
    if mode == PART:
        return "a repository of its own inside this one, only its commit is noted"
    # Of a link only goes in where it leads to.
    if mode == LINK or name in _NAMES:
        return ""
    ending = name.rpartition(".")[2] if "." in name.lstrip(".") else ""
    if ending in KINDS:
        return ""
    return f"{ending or 'without an ending'}, {KIND}"


def too_large(size: int, limit_mb: float) -> str:
    if size <= limit_mb * 1_000_000:
        return ""
    return f"{size / 1_000_000:.1f} MB, more than the {limit_mb:g} MB {LARGE}"


def content(data: bytes, sql: bool) -> tuple[bytes, str]:
    """What of a file may go in, and what is to be said of it: nothing, `CUT` with what was cut out, or why it stays out."""
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return b"", NO_TEXT
    if "\0" in text:
        return b"", NO_TEXT
    if sql and (len(data) > _SQL or not only_defines(text)):
        return b"", ROWS
    found = credential_text.in_code(text)
    if not found:
        return data, ""
    kinds = ", ".join(sorted({one.kind for one in found}))
    return credential_text.without(text, found).encode(), CUT + kinds


# --- sql --------------------------------------------------------------------------------------------------------------

# What is no statement: comments, texts, and the bodies of functions between two dollar signs.
_ASIDE: Final = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|(?P<body>\$(?P<tag>\w*)\$.*?\$(?P=tag)\$)",
    re.S,
)
_DEFINES: Final = re.compile(
    r"\s*(?:alter|analyze|begin|comment|commit|create|drop|end|grant|reindex|reset|revoke|set|start|vacuum)\b",
    re.I,
)
# What brings rows along in one of these: a list of them, a table made from a question, and a command of psql. A partition
# is `for values`, and that is a bound.
_ROWS: Final = re.compile(
    r"(?<!\bfor )\bvalues\b|\btable\b.*\bas\s*\(?\s*(?:execute|select|table|values|with)\b|\\",
    re.I | re.S,
)


def only_defines(text: str) -> bool:
    """Whether every statement is known to define something and to bring no rows along. A body between dollar signs is a
    program. Whoever wants to know what it holds would have to understand all of it, so such a file stays out."""
    body = False

    def plain(found: re.Match[str]) -> str:
        nonlocal body
        body = body or found["body"] is not None
        return " "

    rest = _ASIDE.sub(plain, text)
    return not body and all(
        _DEFINES.match(one) and not _ROWS.search(one)
        for one in rest.split(";")
        if one.strip()
    )
