"""What of unfinished work may go along to others, as a copy or as a snapshot, and what is cut out of it.

What somebody has committed is meant for the server and for all who work on the project, so all of its text goes along. Beside it
lie reports, exports and files of clients that nobody meant for anyone else. Of what is in no commit, or only put aside, goes
what is on a list: programs, settings and plain documents. A file that the commit below has already is known, so its other
version goes along too, unless it is of a kind that mostly holds rows of data. What stays out is named."""

import functools
import hashlib
import re
from collections.abc import Mapping, Sequence
from itertools import pairwise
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
PROGRAMS: Final = frozenset(
    """py pyi ts tsx mts js jsx mjs cjs css scss sass less vue svelte astro go rs java kt kts scala groovy gradle swift m mm c h
    cc cpp cxx hh hpp cs fs vb rb php pl pm lua r jl dart ex exs erl hs clj proto graphql gql prisma""".split()
)
KINDS: Final = PROGRAMS | frozenset(
    "sh bash zsh fish ps1 bat cmd tf hcl toml yml yaml md sql".split()
)
NEVER: Final = frozenset(
    """avif bmp gif heic icns ico jpeg jpg png psd tif tiff webp pdf doc docx odp ods odt ppt pptx rtf xls xlsb xlsm xlsx
    7z bz2 gz jar rar tar tgz war whl xz zip zst m4a mov mp3 mp4 ogg wav webm eot otf ttf woff woff2
    bak db dump parquet sqlite sqlite3""".split()
)
"""What stays out even if it is committed: pictures, office files, archives, recordings, fonts and dumps."""
DATA: Final = frozenset("csv tsv jsonl ndjson log".split())
"""What goes in only as it was committed. In such a file somebody puts real rows for a test, and never commits them."""
_NAMES: Final = frozenset(("dockerfile", "makefile"))
_KEPT_OUT: Final = frozenset((".lead-instruments",))
_SQL: Final = 300_000

LINK: Final = "120000"
PART: Final = "160000"
"""How Git marks a link, and a submodule."""

KIND: Final = "a kind that is never copied"
LOOSE: Final = "a kind that goes in only from a commit"
NAMED: Final = "its name says that it holds secrets"
SAID: Final = "its name has a password or key in it"
HINT: Final = "its name and its contents say that it may hold secrets"
LARGE: Final = "that go in"
FULL: Final = "leave room for"
"""How a reason ends why a file stays out."""
NO_TEXT: Final = "no text in UTF-8"
ROWS: Final = "sql that may hold data"
MAY: Final = "may hold a password"
"""Said of a file that goes in all the same: `credential_text.perhaps`."""
WHOLE: Final = ("", MAY)
"""What is said of a file that is in the copy as it is."""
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


def why_not(path: str, mode: str, meant: bool, known: bool = False) -> str:
    """Why a file must not go in, going by its path alone. Empty if it may. `meant` says that it is in a commit, and `known`
    that it is a version in no commit of a file that the commit below has."""
    if _tells(path):
        return SAID
    parts = path.lower().split("/")
    name = parts[-1]
    # Here a template stays out too. Nobody misses it, and one that somebody has filled in is no template any more.
    around, _, last = path.rpartition("/")
    if secret_files.by_path(f"{around}/{secret_files.without_template(last)}") or any(
        one.startswith(".env") or one in _KEPT_OUT for one in parts
    ):
        return NAMED
    if mode == PART:
        return "a repository of its own inside this one, only its commit is noted"
    # Of a link only goes in where it leads to.
    if mode == LINK or name in _NAMES:
        return ""
    ending = _ending(name)
    if ending in KINDS or meant and ending not in NEVER:
        return ""
    if known and ending not in NEVER | DATA:
        return ""
    return f"{ending or 'without an ending'}, {KIND if ending in NEVER else LOOSE}"


@functools.lru_cache(1 << 16)
def _tells(path: str) -> bool:
    """Whether the path itself holds a secret. The same ones come again with every branch."""
    return bool(in_words(path))


def in_words(text: str) -> list[credential_text.Found]:
    """Every secret in what somebody has written: a name, a path, a title or a message. Names are often made of several words
    with `_` between them, so what follows one is looked at as if it stood alone."""
    found = credential_text.find(text)
    for one in _JOINED.finditer(text):
        begin = one.end()
        found += [
            its._replace(start=begin, end=begin + its.end)
            for its in credential_text.in_code(text[begin : begin + _NAME])
            if not its.start
        ]
    return sorted(found)


# No key is shorter, or has only small letters for so long.
_JOINED: Final = re.compile(r"_(?!_)(?=[\w-]{16})(?=[a-z_-]{0,40}[A-Z0-9])")
_NAME: Final = 1_000
"""Longer than any name of a file, and than nearly all keys."""


def safe(text: str) -> str:
    """What somebody has written, without what looks like a password. For sentences and names the whole rule for secrets
    counts. Of a doubtful one it names only the beginning, so here the whole word goes."""
    found = (one if one.sure else _whole(text, one) for one in in_words(text))
    return credential_text.without(text, credential_text.joined(found))


def _whole(text: str, one: credential_text.Found) -> credential_text.Found:
    """The whole word that somebody has found the beginning of. In a path the next folder is another name. Everywhere else a
    password can have such a stroke in it, and in an address too."""
    after = _ENDS.search(text, one.end)
    end = after.start() if after else len(text)
    before = _ENDS.split(text[max(0, one.start - _NAME) : one.start])[-1]
    if "/" in before and "://" not in before and "?" not in before:
        stroke = text.find("/", one.start + 1, end)
        end = stroke if stroke > 0 else end
    return one._replace(end=end)


_ENDS: Final = re.compile(r"[\s\"'`“”‘’<>()\[\]{},;|\\]")


def _ending(name: str) -> str:
    return name.rpartition(".")[2] if "." in name.lstrip(".") else ""


def way(path: str) -> str:
    """How the content of a file is read. The same words can be a program in one file and settings in another. A `tokens.json`
    holds what somebody signs in with, or the colours and sizes of a design."""
    name = path.lower().rpartition("/")[2]
    if _TOKENS.fullmatch(name):
        return "tokens"
    ending = _ending(name)
    return ending if ending == "sql" else "program" if ending in PROGRAMS else "text"


_TOKENS: Final = re.compile(r"(.+[._-])?tokens?\.(ya?ml|json|toml|ini|conf)")
_LONG: Final = re.compile(r"""[:=]\s*["']?([\w+/=-]{16,})""")
# Also one in a list, and one with dots in it. What stands before a colon is only a name.
_VALUE: Final = re.compile(
    r"""["']([\w+/=.-]{12,})["'](?!\s*:)|(?:[:=]|^[ \t]*-)[ \t]*([\w+/=.-]{12,})""",
    re.M,
)


def _signs_in(text: str) -> bool:
    """Whether a file of tokens has a value that can be a key: a long one of letters and numbers, or one in which they take
    turns. No colour and no size is one. A name such as `Inter-SemiBold-600` counts as one too, and is only left out."""
    values = {*_LONG.findall(text), *(m[1] or m[2] for m in _VALUE.finditer(text))}
    return any(map(_like_a_key, values))


def _like_a_key(value: str) -> bool:
    digits = [one.isdigit() for one in value if one.isalnum()]
    turns = _turns(digits)
    if turns >= 4 or turns > 0 and len(value) >= 16 and "." not in value:
        return True
    # In a name made of words a capital stands only here and there.
    parts = ([_kind(one) for one in part] for part in _RUN.findall(value))
    return any(_turns(kinds) * 3 >= len(kinds) for kinds in parts)


_RUN: Final = re.compile(r"[A-Za-z0-9]{12,}")


def _turns(these: Sequence[object]) -> int:
    return sum(one != next_ for one, next_ in pairwise(these))


def _kind(one: str) -> tuple[bool, bool]:
    return one.isdigit(), one.isupper()


def too_large(size: int, limit_mb: float) -> str:
    if size <= limit_mb * 1_000_000:
        return ""
    return f"{size / 1_000_000:.1f} MB, more than the {limit_mb:g} MB {LARGE}"


def content(data: bytes, how: str) -> tuple[bytes, str]:
    """What of a file may go in, and what is to be said of it: one of `WHOLE`, `CUT` with what was cut out, or why it stays
    out. `how` is the `way` of its path."""
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return b"", NO_TEXT
    if "\0" in text:
        return b"", NO_TEXT
    if how == "sql" and (len(data) > _SQL or not only_defines(text)):
        return b"", ROWS
    found = credential_text.in_code(text)
    rest = credential_text.without(text, found)
    may = [MAY] if _perhaps(rest, how == "program") else []
    if how == "tokens" and (found or may or _signs_in(text)):
        return b"", HINT
    if not found:
        return data, "".join(may)
    kinds = ", ".join([*sorted({one.kind for one in found}), *may])
    return rest.encode(), CUT + kinds


def _perhaps(text: str, program: bool) -> bool:
    """Whether a file has to be named, because it may hold a password that nobody cuts out. In a document or a script the rule
    for sentences counts too. In a program that one takes names and calls for passwords."""
    return credential_text.perhaps(text, program) or (
        not program and any(one.sure for one in credential_text.find(text))
    )


# --- sql --------------------------------------------------------------------------------------------------------------

# What is no statement: comments, texts, and the bodies of functions between two dollar signs.
_ASIDE: Final = re.compile(
    r"--[^\n]*|/\*.*?\*/|(?<!\w)e'(?:[^'\\]|\\.|'')*'|(?P<text>'(?:[^']|'')*')|\"(?:[^\"]|\"\")*\"|(?P<body>\$(?P<tag>\w*)\$.*?\$(?P=tag)\$)",
    re.S | re.I,
)
# Its body can stand between single signs too, or right behind it.
_PROGRAM: Final = re.compile(
    r"\bcreate\b(?:(?!\btrigger\b)[^;])*?\b(?:function|procedure)\b", re.I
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
        # Whether a stroke before the sign ends a text or not is another thing in each database.
        doubt = "\\'" in (found["text"] or "")
        body = body or doubt or found["body"] is not None
        return " '' " if found[0][-1] == "'" and found[0][0] in "'eE" else " "

    rest = _ASIDE.sub(plain, text)
    return not (body or _PROGRAM.search(rest)) and all(
        _DEFINES.match(one) and not (_ROWS.search(one) or _made_of_rows(one))
        for one in rest.split(";")
        if one.strip()
    )


_VIEW: Final = re.compile(r"\b(?:view|rule)\b", re.I)
# A value that is written there is a text, of which only its signs are left, or a number.
_QUESTION: Final = re.compile(
    r"[()]|\b(?:select|from(?!\s+dual\b))\b|''|(?<![\w.])\d", re.I
)


def _made_of_rows(statement: str) -> bool:
    """Whether a view or a rule has a `select` that asks no table and has values of its own: `select 'kim', 7`."""
    if not _VIEW.search(statement):
        return False
    # Of each pair of brackets that is open: whether it has a `select`, whether that one asks a table, and has a value.
    open_ = [[False, False, False]]
    for found in _QUESTION.finditer(statement):
        select, asks, value = open_[-1]
        match found[0].lower():
            case "(":
                open_.append([False, False, False])
            case ")":
                if select and value and not asks:
                    return True
                open_.pop()
                open_ = open_ or [[False, False, False]]
                # What is handed over in a call is a value of the `select` around it.
                open_[-1][2] |= value and not select
            case "select":
                if select and value and not asks:
                    return True
                open_[-1] = [True, False, False]
            case "from":
                open_[-1][1] = True
            case _:
                open_[-1][2] = True
    return any(select and value and not asks for select, asks, value in open_)
