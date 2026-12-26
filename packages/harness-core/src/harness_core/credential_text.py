"""Which parts of a text are credentials. The one rule for text that people and agents write.

`find` names every place, what it is, and whether the value itself is clearly a secret (`Found.sure`). Each reader takes
what it needs. The daily text of what was said replaces only the sure ones, because a false hit there damages a sentence.
A reader that would rather lose a line than show a secret takes the others too.

`taught` says which values a reader may look for elsewhere from then on. That is another question with a rule of its own:
a wrong hit of `find` costs one word in one message, and a wrong memory takes that word out of everything. So `find` is
wide and may guess, and `taught` is a short list to which nothing new in `find` adds anything.

The shared leak rules decide what blocks a push, so they accept a written password only in a form that is almost never
something else. They are part of this rule. Its other shapes cover what people type, and change no check of a push.

The same text always gives the same result, whatever was read before it, and a `note` that already stands in the place
of a secret is never taken for one. A text can be one line of several megabytes, so every search here is linear in its
length: a shape is tried only where one of its words stands, a repeat that something may follow is possessive or has a
limit, and what stands before a hit is looked up in a window of fixed width.
"""

import functools
import hashlib
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Final, NamedTuple

from harness_core.leak import Ruleset
from harness_core.leak.builtins import BUILTIN_DIGEST, TOKEN_CLASSES

__all__ = [
    "NOTE",
    "SHAPES",
    "VERSION",
    "Found",
    "find",
    "in_code",
    "joined",
    "note",
    "perhaps",
    "taught",
    "without",
]

VERSION: Final = hashlib.sha256(
    Path(__file__).read_bytes() + str(BUILTIN_DIGEST).encode()
).hexdigest()
"""Names the rule: any change of this file or of the leak rules is a new version."""


class Found(NamedTuple):
    start: int
    end: int
    kind: str
    """In plain words, such as ``password`` or ``github secret``."""
    sure: bool
    """The value itself is clearly a secret. If not, only its place suggests one, as in "the token is expired"."""


@functools.cache
def _tokens() -> Ruleset:
    return Ruleset.local(classes=frozenset(TOKEN_CLASSES))


def note(kind: str) -> str:
    """What a reader puts in the place of a secret."""
    return f"[{kind} removed]"


NOTE: Final = re.compile(r"\[[a-z0-9 ]{1,40} removed\]")


def _without_notes(text: str) -> str:
    if " removed]" not in text:
        return text
    # No shape goes over so many line ends, and what stands before a note does not end its line. Places stay.
    return NOTE.sub(lambda m: "\v" + "\n" * (len(m[0]) - 1), text)


def _prepared(text: str) -> tuple[str, str]:
    """The text as the shapes read it, and the same in small letters."""
    text = _without_notes(text)
    low = text.lower()
    if len(low) != len(text):
        # One letter of Turkish becomes two characters. Places in both texts must agree.
        low = "".join(c.lower() if c.isascii() else c for c in text)
    return text, low


def _certain(text: str) -> list[Found]:
    """What says by itself that it is a secret, in whatever text it stands, and what looks like a private key."""
    found = [
        Found(
            start,
            end,
            _KEY if pid == "token.pem" else pid.removeprefix("token.") + " secret",
            True,
        )
        for start, end, pid in _tokens().spans(text, denylist=False)
    ]
    return found + list(_keys(text))


def find(text: str) -> list[Found]:
    """Every credential in ``text``, by place. Places can overlap."""
    text, low = _prepared(text)
    found = _certain(text)
    for shape in SHAPES.values():
        found += shape(text, low)
    return sorted(found, key=lambda one: (one.start, -one.end))


def in_code(text: str) -> list[Found]:
    """What is sure in a program or its settings too: tokens, whole private keys, and the password in an address or a command.

    The other shapes are made for sentences, and in code they take `password: str` for a password."""
    text, low = _prepared(text)
    found = [*_certain(text), *_addresses(text, low), *_flags(text, low)]
    return joined(one for one in found if one.sure)


def perhaps(text: str, program: bool) -> bool:
    """Whether a file may hold a short password: something in quotes beside such a name, as in `password = "Winter-26"`. In
    what is no program it needs no quotes: `password=Winter-26`. Most of them are inventions of a test or an example, so
    `in_code` leaves them alone, and a reader can only name the file."""
    shapes = [_IN_QUOTES] if program else [_IN_QUOTES, _BARE]
    return any(
        any(c.isalpha() for c in m["v"])
        and any(c.isdigit() or c in _SIGNS for c in m["v"])
        and not _NOT_A_VALUE.fullmatch(m["v"])
        for shape in shapes
        for m in shape.finditer(text)
    )


def joined(found: Iterable[Found]) -> list[Found]:
    """The same places, where those that overlap or touch are one. So whoever cuts them out leaves nothing of a key whose
    first line alone was found as well."""
    result: list[Found] = []
    for one in sorted(found, key=lambda one: (one.start, -one.end)):
        if result and one.start <= (last := result[-1]).end:
            result[-1] = last._replace(end=max(last.end, one.end))
        else:
            result.append(one)
    return result


def without(text: str, places: Sequence[Found]) -> str:
    """The text with a note in each of these places, which are `joined`."""
    for one in reversed(places):
        text = f"{text[: one.start]}{note(one.kind)}{text[one.end :]}"
    return text


def _places(low: str, *words: str) -> Iterator[int]:
    """Where one of ``words`` stands. ``low`` is the text in small letters."""
    for word in words:
        at = low.find(word)
        while at >= 0:
            yield at
            at = low.find(word, at + 1)


# --- private keys ------------------------------------------------------------------------------------------------------

_KEY: Final = "private key"
_PART: Final = "possible key"
_EDGE: Final = re.compile(
    r"-----(BEGIN|END) [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
)
_B: Final = r"[A-Za-z0-9+/]"
_START: Final = r"(?<![A-Za-z0-9+/=])"
# Between two lines of a key: a line end, also one written out as `\n`, with quotes, an indentation or a line number.
_GAP: Final = r"(?:[\s\"'`>|,+#*:-]|\\++[nrt]|\d{1,6}(?=[\t|:]))*+"
_CHUNK: Final = _B + r"{16,}+={0,2}+"
_BODY: Final = re.compile(rf"{_CHUNK}(?:{_GAP}{_CHUNK})*+")
_RUN: Final = re.compile(_START + _BODY.pattern)
_CHUNKS: Final = re.compile(_CHUNK)
_ONLY_GAP: Final = re.compile(_GAP)
_HEAD: Final = re.compile(
    rf"{_GAP}(?:(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID):[^\n\\]{{0,200}}+{_GAP})*+"
)
# The last line of a key is shorter than the others.
_SHORT: Final = rf"(?P<v>=?{_B}{{1,76}}+={{0,2}}+)"
_LAST: Final = re.compile(rf"{_GAP}{_SHORT}(?=[ \t]*+(?:[\\\"'`\n]|\Z))")
_LAST_BEFORE: Final = re.compile(rf"{_START}{_SHORT}{_GAP}\Z")
_LONG: Final = re.compile(_START + _B + "{40}")
_FULL: Final = 48
# How a private key begins when its first line is gone: the binary forms, OpenSSH's own, and a whole key file that is
# once more in base64, as container settings hold it.
_KEY_START: Final = re.compile(
    r"n?(?:MII..[AQgw]IBA|MI[E-H].AgE|M[A-P][AEIMQUYcgkosw048]CAQ|b3BlbnNzaC1rZXktdjE|LS0tLS1CRUdJTi)"
)
_NEAR_EDGE: Final = 256


def _full(value: str) -> bool:
    return len(value) >= _FULL and all(
        re.search(kind, value) for kind in ("[A-Z]", "[a-z]", "[0-9]")
    )


def _word(value: str) -> bool:
    """A plain word or number, not the last characters of a key."""
    return value.isdigit() or (
        value.isalpha() and (value.islower() or value.isupper() or value.istitle())
    )


def _keys(text: str) -> Iterator[Found]:
    """Private keys, also one of which a text holds only a part.

    With both its lines a key is everything from the first through the last. With one of them it is what looks like a key
    beside that line; after a first line the rest of the text is a doubtful place too. With neither, two long lines or
    more that only encoded data can be, or one that begins as a private key does."""
    edges = list(_EDGE.finditer(text)) if "PRIVATE KEY" in text else []
    if not edges and _LONG.search(text) is None:
        return
    runs = [m.span() for m in _RUN.finditer(text)]
    keys: list[tuple[int, int]] = []
    before = at = 0
    while at < len(edges):
        start, end = edges[at].span()
        stop = edges[at + 1].start() if at + 1 < len(edges) else len(text)
        if edges[at][1] == "END":
            start = _back(text, runs, before, start)
        elif at + 1 < len(edges) and edges[at + 1][1] == "END":
            at += 1
            end = edges[at].end()
        else:
            yield Found(start, stop, _KEY, False)
            if head := _HEAD.match(text, end, stop):
                if body := _BODY.match(text, head.end(), stop):
                    end = body.end()
                if (last := _LAST.match(text, end, stop)) and not _word(last["v"]):
                    end = last.end()
        yield Found(start, end, _KEY, True)
        keys.append((start, end))
        before = end
        at += 1
    known = iter([*keys, (len(text) + 1, 0)])
    key = next(known)
    for first, close in runs:
        while key[1] and key[1] <= first:
            key = next(known)
        if key[0] >= close:
            yield from _parts(text, first, close)


def _back(text: str, runs: list[tuple[int, int]], before: int, start: int) -> int:
    """Where a key begins of which only the end is there. ``start`` is where its last line begins."""
    last = _LAST_BEFORE.search(text, max(before, start - _NEAR_EDGE), start)
    if last and not _word(last["v"]):
        start = last.start()
    at = bisect_left(runs, (start, 0)) - 1
    if at < 0 or runs[at][0] < before:
        return start
    first, close = runs[at]
    # What looks like the key can end with that last line or just above it.
    joined = close >= start or (
        close >= start - _NEAR_EDGE and _ONLY_GAP.fullmatch(text, close, start)
    )
    return first if joined else start


def _parts(text: str, first: int, close: int) -> Iterator[Found]:
    chunks = list(_CHUNKS.finditer(text, first, close))
    full = [c for c in chunks if _full(c[0])]
    if len(full) >= 2:
        yield Found(full[0].start(), close, _PART, True)
        return
    for chunk in chunks:
        if len(chunk[0]) >= 40 and _KEY_START.match(chunk[0]):
            yield Found(chunk.start(), chunk.end(), _PART, True)


# --- passwords in a sentence -------------------------------------------------------------------------------------------

_PASSWORD: Final = (
    r"(?:pass(?:word|wort|wd|phrase|code)|pwd|kennwort|contrase[nñ]a|mot de passe)"
)
_PASSWORDS: Final = ("pass", "pwd", "pw", "kennwort", "contrase", "mot de passe")
"""How each word of `_PASSWORD` begins."""
# "is", "was", "=" and the same word in the other languages spoken here.
_IS: Final = r"(?:is|was|are|hai|ist|es|est|to|=>|->|:=|[:=→])"
_QUOTE: Final = r"[\\\"'`*_“”‘’]{0,6}"
_LIMIT: Final = 128
"""A longer value is judged by its beginning, and goes whole."""
_VALUE: Final = rf"[^\s\"`“”<>]{{3,{_LIMIT}}}"

# "password (staging): …"
_ASIDE: Final = r"(?:[ \t]{0,4}\([^()\n]{1,30}\))?"

_STATED: Final = re.compile(
    rf"(?i)(?<![\w/.-])(?:{_PASSWORD}|(?P<pw>pw)){_QUOTE}(?P<aside>{_ASIDE})"
    r"(?:[ \t]+(?:for|of|on|to|ka|ki)[ \t][^\n.!?:=]{1,40}?)?"
    rf"[ \t]{{0,4}}(?:{_IS}|(?P<dash>[-–—](?=[ \t])))(?:[ \t]{{0,2}}[:=])?[ \t]{{0,4}}(?:(?:now|still|just|simply)[ \t]+)?{_QUOTE}(?P<v>{_VALUE})"
)
_NEAR: Final = re.compile(
    rf"(?i)(?<![\w/.-])(?:{_PASSWORD}s?|log(?:in|[ \t]in)|sign[ \t-]?in|credentials?|creds)(?![\w/-])"
)
_NEAR_WIDTH: Final = 64
_GUESS: Final = "possible password"
"""The kind of a place that only the words around it suggest."""
_ENDS: Final = r"\s\"'`“”‘’<>()\[\]{},;|\\"
_TOKEN: Final = re.compile(rf"[^{_ENDS}]{{4,{_LIMIT}}}+")
_REST: Final = re.compile(rf"[^{_ENDS}]*+")
_ORDINARY: Final = frozenset(
    """a about above absent again all allowed already also always an and any anything as asked at available back bad be
    because been before being below blank both but by can changed clear correct could different do does done each
    either empty enough enter exactly expired false field fine for form from given gone good has have here hidden if
    in incorrect input invalid it its just kept known less like long lost made masked maybe me missing more must my
    necessary needed never new no none not nothing now null of off ok okay old on one only optional or our out over
    part plain present prompt public ready redacted required reset right safe same secret secure seen sent set shared
    short shown so some still stored strong such text that the their them then there they this to too true unknown
    unset until up used valid visible we weak what when where which who why will with without wrong yes yet you your""".split()
)
_ORDINARY_ENDING: Final = re.compile(r"[a-z]{2,}(?:ed|ing|ly|able|ible|ory)")
_PLACEHOLDER: Final = re.compile(
    r"(?i)[*•.x_-]+|\$[{(].*|\$(?!(?-i:[A-Z][a-z]+\d\d+)\Z)(?:env:)?[a-z_]\w*(?:[/.:\[-].*)?\Z|\$(?:\d\w?|y|argon2\w{0,2})\$[\w=,$]{0,24}\Z|%[{(].*|%[a-z_]\w*%\Z|%[a-z]{1,2}\Z|\{.*|\[secret"
)
_NOT_A_VALUE: Final = re.compile(
    _PLACEHOLDER.pattern + r"|https?://.*|[~.]{0,2}/.*|[\w./-]+\.[a-z]{1,5}(?::\d+)*"
)
_NUMBERISH: Final = re.compile(
    r"(?i)[#~v]?\d[\d.,:/x-]*(?:[a-z]{1,4}|%)?|[a-z]{1,4}-?\d{1,5}"
)


_DESCRIBED: Final = re.compile(
    r"(?i)(?:(?P<case>case[ \t-](?:in)?sensitive)"
    r"|(?:utf-?(?:8|16|32)|unicode|ascii|base-?64|hex|md5|sha-?\d{1,3}|bcrypt|argon2(?:id?)?|scrypt|pbkdf2|oauth-?2?(?:\.0)?)(?:[ \t-](?:encoded|hashed))?)"
    r"(?=[.,;:?!)]{0,2}(?:\s|\Z))"
)
"""What is said of a password, although its first word is no ordinary one. With anything directly behind it, it can be
the beginning of one."""
_ASSIGNED: Final = re.compile(r"(?:[:=→]|[=-]>)[\s\\\"'`*_“”‘’(\[>+-]{0,60}\Z")
_ADDRESS: Final = re.compile(
    r"[\w.+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}(?:[A-Za-z]{2,24}|\d{1,3})"
)
_VERSION: Final = re.compile(r"(?i)[a-z]{2,20}[-_/]?v?\d{1,4}(?:\.\d{1,5}){1,3}")
"""An address and "Python3.15" have the signs and digits of a password. Beside a sign-in word they are what they look
like. "password: name@place" is a password all the same."""
_TICKET: Final = re.compile(r"[A-Z][A-Z0-9]+-\d{1,6}")
"""The number of a ticket is a name too. Only one that a sign gives to the sign-in word can be a password: "login: SUMMER-2026"."""
_GIVEN_TO: Final = re.compile(rf"{_QUOTE}[ \t]{{0,3}}(?::=|=>|->|[:=→])")


def _described(text: str, start: int) -> bool:
    """Whether the words at ``start`` only describe a password. Behind a sign the name of an encoding is the password:
    "the password is UTF-8 encoded" says how it is stored, "password = UTF-8!" says what it is."""
    m = _DESCRIBED.match(text, start)
    return m is not None and (
        m["case"] is not None
        or _ASSIGNED.search(text, max(0, start - 64), start) is None
    )


def _telling(value: str) -> bool:
    """Whether a word after "the password is" can be the password."""
    word = value.lower().rstrip("!")
    return not (
        len(value) < 3
        or word in _ORDINARY
        or _ORDINARY_ENDING.fullmatch(word)
        or _NOT_A_VALUE.match(value)
    )


def _clip(value: str) -> str:
    """A full stop or bracket after a value belongs to the sentence. "!" may belong to the password."""
    return value.rstrip(".,;:?)]}'*_’")


def _end(text: str, start: int, value: str, cut: int) -> int:
    """Where a value ends that was read up to ``cut``: with its clipped end, or with all of it if a limit cut it."""
    if cut - start >= _LIMIT and (rest := _REST.match(text, cut)):
        return rest.end()
    return start + len(value)


_CLOSING: Final = {"“": "”", "‘": "’"}


def _quoted(text: str, start: int, mark: str = "") -> int:
    """Where a value ends that stands between quotes from ``start`` on, or 0. Whatever sign is its last one belongs to it.
    Many words are prose up to the quote of something else: the first one was never closed."""
    mark = mark or text[max(0, start - 1) : start]
    if mark and mark in "\"'`“‘":
        end = text.find(_CLOSING.get(mark, mark), start, start + 2 * _LIMIT)
        if end > start and "\n" not in (inside := text[start:end]):
            if end - start <= _LIMIT or " " not in inside:
                return start + len(inside.rstrip("\\"))
    return 0


def _phrase(text: str, start: int) -> int:
    """Where several words end that stand between quotes from ``start`` on, or 0. A password can be more than one."""
    end = _quoted(text, start)
    return end if " " in text[start:end] else 0


def _sentence(phrase: str) -> bool:
    """Whether words between quotes speak of a password, as "must be at least 8 characters" does, and are none."""
    words = phrase.split()
    telling = sum(_telling(_clip(word)) for word in words)
    return 2 * telling < len(words) or _NEAR.search(phrase) is not None


def _stated(text: str, low: str) -> Iterator[Found]:
    first = done = 0
    for at in _places(low, *_PASSWORDS):
        if first <= at < done:
            # What was just taken holds this word. The words are looked up one after another: this one can stand before it.
            continue
        if (m := _STATED.match(text, at)) is None:
            continue
        start = m.start("v")
        if closed := _phrase(text, start):
            if not _sentence(text[start:closed]):
                first, done = at, closed
                yield Found(start, done, "password", True)
            continue
        value = _clip(m["v"])
        if not _telling(value) or _described(text, start):
            continue
        if (m["pw"] or m["dash"] or m["aside"]) and not (
            _password(value) or _value(text, start, _password)
        ):
            # "pw" is also a name in programs, and after a dash or a bracket comes a remark.
            continue
        first = at
        done = max(_end(text, start, value, m.end("v")), _quoted(text, start))
        yield Found(start, done, "password", True)


_SIGNS: Final = "!@#$%^&*?+=~"
# The value can have a type before it, as in `password: str = "…"`.
_CALLED: Final = rf"(?:{_PASSWORD}|secret|token|api_?key)"
_BARE: Final = re.compile(
    rf"(?im)^[^\n:=#]{{0,80}}?{_CALLED}[\"']?[ \t]{{0,3}}[:=][ \t]{{0,3}}(?P<v>[^\s\"']{{6,64}})[ \t\r]*(?:[ \t]#.*)?$"
)
_IN_QUOTES: Final = re.compile(
    rf"(?i){_CALLED}[\"']?\s{{0,3}}(?::\s{{0,3}}\w[\w.| \[\]]{{0,40}}=|[:=]|=>)\s{{0,3}}"
    r"(?P<q>[\"'])(?P<v>[^\s\"']{6,64})(?P=q)"
)


def _looks_random(value: str) -> bool:
    if _NOT_A_VALUE.fullmatch(value) or _NUMBERISH.fullmatch(value) or "/" in value:
        return False
    letters = any(c.isalpha() for c in value)
    digits = any(c.isdigit() for c in value)
    signs = any(c in _SIGNS for c in value)
    return letters and (digits or signs) and "_" not in value.strip("_")


def _near(text: str, low: str) -> Iterator[Found]:
    for at in _places(low, *_PASSWORDS, "log", "sign", "cred"):
        if (m := _NEAR.match(text, at)) is None:
            continue
        stop = text.find("\n", m.end(), m.end() + _NEAR_WIDTH)
        for word in _TOKEN.finditer(
            text, m.end(), stop if stop >= 0 else m.end() + _NEAR_WIDTH + _LIMIT
        ):
            if word.start() > m.end() + _NEAR_WIDTH:
                break
            value = _clip(word[0])
            if (
                len(value) >= 6
                and _looks_random(value)
                and not _ADDRESS.fullmatch(value)
                and not _VERSION.fullmatch(value)
                and (_GIVEN_TO.match(text, m.end()) or not _TICKET.fullmatch(value))
                and not _DESCRIBED.match(text, word.start())
            ):
                end = _end(text, word.start(), value, word.end())
                yield Found(word.start(), end, _GUESS, True)


_WORD_HERE: Final = rf"(?P<v>[^{_ENDS}]{{6,{_LIMIT}}}+)[\"'`*)]{{0,3}}[ \t]{{1,3}}"
_IS_THE: Final = re.compile(
    rf"(?i)(?<![^\s\"'`(*]){_WORD_HERE}(?:is|as)[ \t]{{1,3}}(?:the|my|our|your)[ \t]{{1,3}}(?:[\w-]{{1,30}}[ \t]{{1,3}}){{0,2}}\Z"
)
_TO_ENTER: Final = re.compile(
    rf"(?i)\b(?:use|try|with|enter|type)[ \t]{{1,3}}[\"'`*(]{{0,3}}{_WORD_HERE}(?:to|for)[ \t]{{1,3}}\Z"
)
_HAI: Final = re.compile(
    rf"(?i)(?<![\w/.-]){_PASSWORD}[ \t]{{1,3}}[\"'`*]{{0,3}}{_WORD_HERE}(?:hai|h|hain|tha|rakh\w{{0,4}}|use|laga\w{{0,3}})\b"
)


def _before(text: str, low: str) -> Iterator[Found]:
    """A password that stands before what it is: "… is the password", "password … hai". That "use … to log in" means one
    is a guess."""
    for at in _places(low, *_PASSWORDS, "log", "sign"):
        if _NEAR.match(text, at) is None:
            continue
        shape, kind = _IS_THE, "password"
        if low.startswith(("log", "sign"), at):
            shape, kind = _TO_ENTER, _GUESS
        for m in (shape.search(text, max(0, at - 240), at), _HAI.match(text, at)):
            if (
                m
                and _password(value := _clip(m["v"]))
                and not _ADDRESS.fullmatch(value)
                and not _VERSION.fullmatch(value)
                and not _DESCRIBED.match(text, m.start("v"))
            ):
                yield Found(m.start("v"), m.start("v") + len(value), kind, True)


# --- a secret in a command or an address -------------------------------------------------------------------------------

_LINE: Final = r"[^\n]{0,200}?[ \t]"
_FLAGS: Final = {
    word: re.compile(rf"(?i){shape}[\"']?(?P<v>[^\s\"']{{4}})")
    for word, shape in {
        "curl": rf"\bcurl\b{_LINE}(?:-u|--user)[ \t=]{{0,2}}[\"']?[^\s:\"']{{1,64}}:",
        "wget": rf"\bwget\b{_LINE}--(?:http-)?password[ \t=]",
        "mysql": rf"\bmysql\w{{0,10}}\b{_LINE}-p[ \t]?",
        "mariadb": rf"\bmariadb\b{_LINE}-p[ \t]?",
        "sshpass": r"\bsshpass[ \t]{1,3}-p[ \t]?",
        "docker": rf"\bdocker[ \t]{{1,3}}login\b{_LINE}-p[ \t]?",
        "redis-cli": rf"\bredis-cli\b{_LINE}-a[ \t]?",
        "--pass": r"--pass(?:word|wd|phrase)?[ \t=]",
        "hooks.slack.com": r"hooks\.slack\.com/services/T\w{6,20}/B\w{6,20}/",
    }.items()
}


# The quote before a password in a command, or before the name in front of it: "kim:…".
_OPENED: Final = re.compile(r"([\"'])(?:[^\s:\"']{1,64}:)?\Z")
_ARGUMENT: Final = re.compile(r"[^\s\"'`]{4,400}")
# In a query, a form or a call the next name begins there.
_NEXT: Final = re.compile(r"[&;,](?=[\w.-]{1,64}=)")
# Signs that can belong to a password or to what follows it without a blank.
_BREAK: Final = re.compile(r"[<>|;&,()\[\]{}\\]")


def _flags(text: str, low: str) -> Iterator[Found]:
    """What a command gets as its password, and the address of a Slack hook, which is one by itself."""
    for word, shape in _FLAGS.items():
        for at in _places(low, word):
            if m := shape.match(text, at):
                start = m.start("v")
                if end := _value(text, start, _password, command=True):
                    yield Found(start, end, "password", True)


_LOGIN_SCHEME: Final = re.compile(
    r"(?i)(?<![a-z0-9])(?:https?|postgres(?:ql)?|mysql|mariadb|rediss?|mongodb|amqps?|mssql|sqlserver|sftp|ftps?|ldaps?"
    r"|smtps?|imaps?|pop3s?)(?:\+[a-z0-9._-]{1,32})?\Z"
)
_HOST_ENDS: Final = r"\s/?#|()\[\]{}\"'`<>"
_USER: Final = rf"://[^:{_HOST_ENDS}]{{0,256}}:"
# A name with a dot or with a port or path behind it, `localhost`, or a number, up to where an address can end.
_HOST: Final = (
    r"(?:(?:\[[0-9A-Fa-f:.]{2,45}\]|localhost|[\w-]{1,63}(?:\.[\w-]{1,63}){1,8})(?=[\s/?#,;:|)\]}>\"'`<\\*]|\.(?:\s|\Z)|\Z)"
    r"|[\w-]{1,63}(?=:\d|/))"
)
_TO_A_HOST: Final = re.compile(rf"{_USER}(?P<v>[^\s/\"'`<>]{{1,1024}}?)@{_HOST}")
_LOGIN: Final = re.compile(rf"{_USER}(?P<v>[^\s/\"'`<>]{{1,2048}})@(?=[\w.\[-])")


def _logins(text: str) -> Iterator[tuple[int, re.Match[str]]]:
    """Each ``scheme://name:password@host``, with the place where it begins. ``v`` goes up to the last ``@`` that can stand
    before a host, because a password can have any sign in it, and something before it can look like a host."""
    for at in _places(text, "://"):
        if (
            (scheme := _LOGIN_SCHEME.search(text, max(0, at - 48), at))
            and (m := _LOGIN.match(text, at))
            and not _PLACEHOLDER.fullmatch(m["v"])
        ):
            yield scheme.start(), m


def _addresses(text: str, low: str) -> Iterator[Found]:
    """An address with a password as people write it. The shared leak rules stop at the first ``@``. That is enough to
    stop a push, and there more would stop harmless ones."""
    for start, m in _logins(text):
        yield Found(start, m.end(), "dsn secret", True)


# --- a value below its name --------------------------------------------------------------------------------------------

_BELOW: Final = r"(?:[\\\"'`*_“”‘’)\] \t]{0,20}\r?\n[ \t]{0,40}(?:\r?\n[ \t]{0,40})?(?:[>+*-][ \t]{1,8})?(?:```\w{0,20}[ \t]{0,8}\r?\n[ \t]{0,40})?)?"
"""From a name and its sign to a value on the next line: over an empty line, into a list, a quotation or a block."""


def _alone(text: str, start: int, end: int = 0) -> bool:
    """Whether one word is all of its line, as a value below its name is."""
    if not end:
        word = _TOKEN.match(text, start)
        end = word.end() if word else start
    return _TAIL.match(text, end) is not None


_TAIL: Final = re.compile(r"[\\\"'`*_“”‘’)\],;. \t\r]{0,20}(?:\n|\Z)")


# --- codes -------------------------------------------------------------------------------------------------------------

_GROUPS: Final = r"(?:\d{3}[ -]\d{3}(?: \d{3})?|\d{4} \d{4}|\d\d(?: \d\d){2,3})(?! ?\d)"
"""A code as it is written to be read aloud. Only a sign or "is" makes one of it: "code 200 404" is something else."""
_GROUPED: Final = re.compile(_GROUPS)
_CODE: Final = re.compile(
    r"(?i)(?<!\w)(?:pin|t?otp|code)\b(?:[ \t]+(?:number|for[ \t][^\n.!?:=\d]{1,30}?))?"
    rf"[ \t]{{0,3}}(?:(?P<is>is|was|hai|ist|[:=]){_BELOW})?[ \t]{{0,3}}[\"'`*]{{0,3}}"
    rf"(?P<v>(?(is){_GROUPS}|(?!))|\d{{4,8}}(?!\d))(?!(?:[^\W\d]|[.,/-])*+\d)"
)
_CODE_BEFORE: Final = re.compile(
    rf"(?i)(?<![\w.,/#-])(?P<v>\d{{4,8}}|{_GROUPS})"
    r"[ \t]{1,3}is[ \t]{1,3}(?:the|your|my|our)[ \t]{1,3}(?:[\w-]{1,40}[ \t]{1,3})?\Z"
)
_A_CODE: Final = re.compile(r"(?i)(?:pin|otp|code)\b")
# "exit code 1234", "error code 10060", "zip code 90210" and the like are not secrets.
_OTHER_CODE: Final = re.compile(
    r"(?i)(?<![\w-])(?:area|country|dial|error|exit|http|lines? of|postal|post|reason|response|result|return|source|status|zip)"
    r"[ \t]{1,8}\Z"
)


_BEFORE_DIGITS: Final = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-\Z")


def _codes(text: str, low: str) -> Iterator[Found]:
    for at in _places(low, "pin", "otp", "totp", "code"):
        if (
            (m := _CODE.match(text, at))
            and not _OTHER_CODE.search(text, max(0, at - 24), at)
            # "the code for ABC-1234" names a ticket.
            and not _BEFORE_DIGITS.search(text, max(0, m.start("v") - 24), m.start("v"))
            and ("\n" not in m[0] or _alone(text, *m.span("v")))
        ):
            yield Found(*m.span("v"), "code", True)
        if _A_CODE.match(text, at) and (
            m := _CODE_BEFORE.search(text, max(0, at - 80), at)
        ):
            yield Found(*m.span("v"), "code", True)


# --- a credential named beside its value -------------------------------------------------------------------------------

# The names of credentials, each beside the letters to look for. Some count only where a word begins.
_ALONE: Final = "(?<![A-Za-z0-9])"
_NAMES: Final = (
    ("secret", "secrets?"),
    ("token", "tokens?"),
    ("credential", "credentials?"),
    ("pass", rf"(?:passw\w{{0,20}}+|passphrases?|passcodes?|{_ALONE}pass)"),
    ("kennwort", "kennwort"),
    ("contrase", "contrase[nñ]a"),
    ("mot de passe", "mot de passe"),
    ("pwd", _ALONE + "pwd"),
    ("pw", _ALONE + "pw"),
    ("key", rf"(?:{_ALONE}|(?<=api)|(?<=private))keys?"),
    ("auth", _ALONE + "auth"),
)
_CLOSED: Final = rf"[\\\"'`*_“”‘’)\]]{{0,8}}{_ASIDE}[ \t]{{0,40}}"
_OPEN: Final = r"[\\\"'`*_“”‘’(\[ \t]{0,40}(?=(?P<v>\S{4}))"
_SIGN: Final = r"(?::=|=>|->|[:=→])"
_BESIDE: Final = {
    stem: re.compile(
        rf"(?i){name}\b{_CLOSED}"
        + (
            _SIGN
            if stem == "auth"
            else rf"(?:{_SIGN}|\b(?:is|was|are)\b(?:[ \t]{{0,2}}[:=])?)"
        )
        + _BELOW
        + _OPEN
    )
    for stem, name in _NAMES
} | {
    "bearer": re.compile(rf"(?i)\bbearer(?=[ \t]){_OPEN}"),
    "authorization": re.compile(
        rf"(?i)authorization{_CLOSED}{_SIGN}[\\\"' \t]{{0,8}}(?:token|api-?key|key)(?=[ \t]){_OPEN}"
    ),
    "cookie": re.compile(
        rf"(?i)cookie{_CLOSED}{_SIGN}[^\n]{{0,200}}?(?:sess|sid|token|auth)[\w.-]{{0,30}}={_OPEN}"
    ),
}
"""``password is …``, ``token: …``, ``API_KEY=…``, ``pwd: …``, ``auth: …``, ``bearer …``. A name with no value beside it
is none: "the key point", "token budget", "the tests pass", "the auth flow"."""
_SEGMENT: Final = re.compile(r"[A-Za-z0-9]{8,}")


def _dense(value: str) -> bool:
    """Letters and digits mixed in one piece of eight or more, as no name of a thing or a version is."""
    return any(
        not s.isalpha() and not s.isdigit() for s in _SEGMENT.findall(value)
    ) and _looks_random(value)


def _varied(value: str) -> bool:
    """Dense, with capitals and small letters. An ID or a commit is not: "pass: 3f9a…" is a test result, and a UUID after
    ``idempotency_key`` is a name."""
    return _dense(value) and not value.islower() and not value.isupper()


def _digits(value: str) -> bool:
    return value.isdecimal() and 4 <= len(value) <= 8


def _password(value: str) -> bool:
    return (
        len(value) >= 6
        and _looks_random(value)
        and any(c.isdigit() or c in "!@#$%^&*" for c in value)
    )


def _value(
    text: str, at: int, secret: Callable[[str], bool], *, command: bool = False
) -> int:
    """Where the value that begins at ``at`` ends, or 0 if it is not clearly a ``secret``. It can be read in up to three
    ways, and the one that goes furthest counts. So a wider way only adds to what a narrower one hides."""
    end = 0
    narrow = _TOKEN.match(text, at)
    wide = _ARGUMENT.match(text, at) if secret is _password else None
    for m in filter(None, (narrow, wide)):
        # A comma or a bracket can belong to a password: the longest beginning that is one.
        word = m[0] if command or m is narrow else _NEXT.split(m[0])[0]
        cuts = [one.start() for one in _BREAK.finditer(word)][:16]
        for cut in (len(word), *reversed(cuts)):
            if secret(value := _clip(word[:cut])):
                whole = m is narrow and cut == len(word)
                here = _end(text, at, value, m.end()) if whole else at + len(value)
                end = max(end, here)
                break
    opened = _OPENED.search(text, max(0, at - 66), at) if command else None
    quoted = _quoted(text, at, opened[1] if opened else "")
    # Only in a command a quote before several words is certain to be one.
    if (command or " " not in text[at:quoted]) and (end or secret(text[at:quoted])):
        end = max(end, quoted)
    return end


def _beside(text: str, low: str) -> Iterator[Found]:
    for stem, shape in _BESIDE.items():
        done = 0
        for at in _places(low, stem):
            if at < done or (m := shape.match(text, at)) is None:
                continue
            # "DB_PASS=…" is a setting, "pass: …" a test result.
            setting = low.startswith(("_pass", "_pw"), max(0, at - 1))
            short = not setting and _short(low, stem, at)
            secret = _varied if short else _password if stem in _PASSWORDS else _dense
            start = m.start("v")
            end = 0 if _described(text, start) else _value(text, start, secret)
            if "\n" in text[at:start] and not _alone(text, start, end):
                continue
            if end:
                end = max(end, _phrase(text, start))
                # Another name can stand in it, with a value that goes on behind it. Only a very long one is passed over.
                done = end if end - start > 2 * _LIMIT else at
                yield Found(start, end, "possible secret", True)
            elif not (low.endswith("_", 0, at) and (short or stem == "pwd")):
                # "cache_key: …" says little. "the token is expired" could be one.
                yield Found(start, start + 4, "possible secret", False)


_OWN_KEY: Final = re.compile(
    r"(?:api|private|secret|encryption|signing|master)[ _-]?\Z"
)


def _short(low: str, stem: str, at: int) -> bool:
    """``key`` and ``pass`` by themselves, or at the end of a longer name, mostly stand for something else."""
    if stem == "pass":
        return not low.startswith(("passw", "passphrase"), at)
    return stem == "key" and _OWN_KEY.search(low, max(0, at - 12), at) is None


_LABEL: Final = re.compile(
    r"(?i)\n[\W_]{0,12}+(?P<name>(?:[\w'’-]{1,20}[ \t]{1,3}){0,3}?)(?:"
    r"(?P<pass>pass(?:word|phrase|code)|pwd|pw)|(?:pin|t?otp|(?P<any>code))(?P<code>)"
    r"|(?:api|secret|private|access|encryption)[ _-]?key|(?:client|app|api)[ _-]?secret|(?:access|auth|api)[ _-]?token|secret|token)"
    rf"{_ASIDE}[*_`\"' \t]{{0,8}}(?=\r?\n(?:[ \t]*\r?\n)?[ \t>*`\"'-]{{0,12}}(?P<v>\S))"
)


_FOUR_TO_EIGHT: Final = re.compile(r"\d{4,8}(?!\w)")
# "Error code", "source code" and "checking the code" are no names of one.
_SIGN_IN_CODE: Final = re.compile(
    r"(?i)(?:(?:the|my|new)[ \t]+)?(?:(?:your|log-?in|sign-?in|verification|security|auth\w*|access|backup|recovery|confirmation"
    r"|2fa|mfa|two-factor|one-time|one[ \t]+time|sms|e?-?mail|\d-digit)[ \t]+)+"
)


def _labels(text: str, low: str) -> Iterator[Found]:
    """A name that is all of its line, with its value as all of the next one, as somebody copies it from a screen."""
    if "\n" not in low:
        return
    # Each line is looked at from the line end before it. The first one gets one too.
    for m in _LABEL.finditer("\n" + text):
        start = m.start("v") - 1
        code = m["code"] is not None
        if _described(text, start) or (
            m["any"] and m["name"] and not _SIGN_IN_CODE.fullmatch(m["name"])
        ):
            continue
        if code:
            number = _GROUPED.match(text, start) or _FOUR_TO_EIGHT.match(text, start)
            end = number.end() if number else 0
        else:
            end = _value(text, start, _password if m["pass"] else _dense)
        if end and _alone(text, start, end):
            yield Found(start, end, "code" if code else "possible secret", True)


# --- tables ------------------------------------------------------------------------------------------------------------

_NAME: Final = re.compile(
    r"(?i)(?:secrets?|tokens?|passw\w{0,20}+|passphrases?|credentials?|api[_-]?keys?|private[_-]?keys?"
    r"|kennwort|contrase[nñ]a|mot de passe|(?P<key>(?<!\w)keys?)|(?P<pin>(?<!\w)(?:pin|otp)))\b"
)
"""What makes a cell or a heading a credential's. The short forms are left out: a column headed "Pass" is a test result
far more often than a password."""
_PIPE: Final = re.compile(r"(?<!\\)\|")
_RULE_CELL: Final = re.compile(r"\s*:?-+:?\s*")
_FOUR: Final = re.compile(r"\S{4}")
type _Cells = list[tuple[int, int]]
type _Named = tuple[int, Callable[[str], bool]]


def _cells(text: str, start: int, end: int) -> _Cells:
    """Where the cells of a line are, without the empty piece before a leading pipe or after a trailing one. Empty for a
    line with no pipe."""
    cuts = [m.start() for m in _PIPE.finditer(text, start, end)]
    if not cuts:
        return []
    cells = list(zip([start, *(c + 1 for c in cuts)], [*cuts, end], strict=True))
    if not text[slice(*cells[0])].strip():
        cells.pop(0)
    if cells and not text[slice(*cells[-1])].strip():
        cells.pop()
    return cells


def _cell(
    text: str, cell: tuple[int, int], secret: Callable[[str], bool]
) -> Iterator[Found]:
    """The secret that is all a cell holds."""
    first, last = cell
    while first < last and text[first] in " \t\"'`*":
        first += 1
    end = _value(text, first, secret)
    if secret is _digits and (m := _GROUPED.match(text, first, last)):
        end = m.end()
    if end and not text[end:last].strip(" \t\"'`*"):
        yield Found(first, end, "possible secret", True)


def _tables(text: str, low: str) -> Iterator[Found]:
    """A row with a credential's name in one cell and a value in a later one, and every row under a heading that names a
    credential. A heading is a line with a pipe above the line of dashes. Its rows end at the first line without one."""
    if "|" not in text or not any(name in low for name in (*_BESIDE, "pin", "otp")):
        return
    columns: list[_Named] = []
    above: _Cells = []
    start = 0
    for line in text.split("\n"):
        end = start + len(line)
        cells = _cells(text, start, end) if "|" in line else []
        ruled = bool(cells) and all(_RULE_CELL.fullmatch(text, *c) for c in cells)
        if not cells:
            columns = []
        elif columns:
            if any(secret is not _digits for _, secret in columns):
                yield Found(start, end, "possible secret", False)
            for at, secret in columns:
                if at < len(cells):
                    yield from _cell(text, cells[at], secret)
            # A table with the headings "key" and "value" names each credential in its row.
            for at, secret in _named(text, cells):
                if at + 1 < len(cells):
                    yield from _cell(text, cells[at + 1], secret)
        elif ruled:
            columns = _named(text, above)
        elif names := _named(text, cells):
            stripped = line.strip()
            if (stripped.startswith("|") or stripped.count("|") >= 2) and any(
                _FOUR.search(text, *c) and not _RULE_CELL.fullmatch(text, *c)
                for c in cells[names[0][0] + 1 :]
            ):
                if any(secret is not _digits for _, secret in names):
                    yield Found(start, end, "possible secret", False)
                for at, secret in names:
                    if at + 1 < len(cells):
                        yield from _cell(text, cells[at + 1], secret)
        above = [] if ruled else cells
        start = end + 1


def _named(text: str, cells: _Cells) -> list[_Named]:
    """The cells with a credential's name, and what a value of that name must look like."""
    return [
        (n, _varied if m["key"] else _digits if m["pin"] else _dense)
        for n, cell in enumerate(cells)
        if (m := _NAME.search(text, *cell))
    ]


SHAPES: Final[Mapping[str, Callable[[str, str], Iterator[Found]]]] = {
    "stated": _stated,
    "before": _before,
    "flags": _flags,
    "addresses": _addresses,
    "near": _near,
    "codes": _codes,
    "beside": _beside,
    "labels": _labels,
    "tables": _tables,
}
"""What `find` looks for beside private keys and the shared leak rules. Each gets the text and the text in small letters."""


# --- what a reader may look for elsewhere ------------------------------------------------------------------------------

_BEHIND: Final = (
    rf"{_QUOTE}[ \t]{{0,3}}(?::=|:|(?<![=!<>~])=(?![=>~])|(?i:\b(?:is|was|hai|ist|es|est)\b)[ \t]?[:=]?)"
    rf"[*_]{{0,3}}[ \t]{{0,4}}{_QUOTE}"
)
_NAMED: Final = re.compile(
    rf"(?:(?P<password>(?<!\d)(?i:{_PASSWORD})|(?<=_)(?i:PASS|PW))|(?i:(?<!public)(?<!public[ _-])(?:key|token|secret))){_BEHIND}"
    r"|(?i:authorization[\"'`]{0,2}[ \t]{0,3}[:=][ \t]{0,3}[\"'`]{0,2}(?:basic|bearer|token|api-?key|key)|\bbearer)[ \t]{1,3}"
)
"""A name with its value directly behind it, on the same line: ``password: …``, ``DB_PASSWORD=…``, ``the key is …``."""
_GIVEN: Final = re.compile(
    rf"\bsshpass[ \t]{{1,3}}-p[ \t]?{_QUOTE}|\bcurl\b{_LINE}(?:-u|--user)[ \t=]{{0,2}}[\"']?[^\s:\"']{{1,64}}:"
    rf"|\bredis-cli\b{_LINE}-a[ \t]?{_QUOTE}|\bdocker[ \t]{{1,3}}login\b{_LINE}-p[ \t]?{_QUOTE}"
    rf"|\b(?:mysql|mariadb)[\w-]{{0,10}}{_LINE}-p{_QUOTE}(?=\S)"
)
"""A command up to the password it gets. ``mysql -p seeds`` asks for one, and ``seeds`` is the database."""
_WHOLE: Final = re.compile(r"[^\s\"`“”<>]{4,400}")
_CUT: Final = re.compile(r"[,;|\\]")
# A sign of a program in the place of a value: a flag, a reference, a check sum or a bracket at the beginning, a path of
# names, a variable or a template anywhere, "?.", "!." and "??", a range of letters.
_PROGRAM: Final = re.compile(
    r"\A(?:--|#/|[&*]\w+\Z|(?i:sha\d{1,3}[:-])|[(\[{<]|!\w*_\w*\Z|(?:[A-Za-z_]+\d{0,2}\.)+[A-Za-z_]+\d{0,2}\Z)"
    r"|\$[{(]|\{\{|\$[A-Z][A-Z0-9_]{2,}\Z|%[A-Z][A-Z0-9_]{2,}%|[?!]\.|\?\?|a-z|A-Z|0-9"
)
_CALL: Final = re.compile(r"\w[(\[]")
_PORT: Final = re.compile(r"(?i)(?:\d{1,5}|port)(?:[?#,;&|*()\[\]{}]|\Z)")
_ENDS_THERE: Final = re.compile(r":\d{1,5}[,;|]")
_A_WORD: Final = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_NOT_ASCII: Final = re.compile(r"[^\W\d_a-zA-Z]")
_SUGGESTED: Final = re.compile(
    r"(?=\D*\d\D*\Z)(?=[^A-Z]*[A-Z][^A-Z]*\Z)[A-Za-z0-9]{6}(?:-[A-Za-z0-9]{6}){2}"
)
"""A password as Apple suggests it. Its three groups can look like words."""


def _like_a_name(value: str) -> bool:
    """Whether a value is made of words and numbers with no other sign, as "OAuth2Client" and "Garden2026" are: its words
    have three and a half letters or more on average. Of random letters and digits two or three in a hundred look so. A "!"
    behind a word belongs to the sentence."""
    if re.search(r"\d", value) is None:
        value = value.rstrip("!")
    value = _NOT_ASCII.sub(lambda m: "A" if m[0].isupper() else "a", value)
    words = _A_WORD.findall(value)
    return (
        re.fullmatch(r"[\w./:-]+", value) is not None
        and 2 * len("".join(words)) >= 7 * len(words) > 0
    )


def taught(
    text: str, hidden: Sequence[tuple[int, int, str]]
) -> Iterator[tuple[str, str]]:
    """The values that a reader may look for in other texts, each with its kind. ``hidden`` are the places that this
    reader replaces in ``text``, in their order and apart. The places that teach are a closed list, and nothing is on it
    because of its form:

    - a password directly behind its name, with ``:``, ``=`` or "is", and in the same way a key, token or secret of 16
      characters or more, also in an ``Authorization`` line;
    - a password in a command, where that program takes nothing else;
    - the password in an address with a host that is certain.

    What is not hidden there teaches nothing. Nor does a placeholder, a shortened value, a piece of code, or what reads
    like a name. In doubt a value is not remembered: it is hidden where it is named all the same."""
    text = _without_notes(text)
    starts = [first for first, _, _ in hidden]
    for start, end, kind in _taught(text):
        value, at = text[start:end], bisect_right(starts, start) - 1
        if (
            at >= 0
            and end <= hidden[at][1]
            and (kind == "password" or len(value) >= 16)
            and "…" not in value
            and not _NOT_A_VALUE.fullmatch(value)
            and not _PROGRAM.search(value)
            and (_SUGGESTED.fullmatch(value) or not _like_a_name(value))
        ):
            yield kind, value


def _taught(text: str) -> Iterator[tuple[int, int, str]]:
    for _, m in _logins(text):
        # Another "@" behind the first host is a part of the password or something else. A port and a sign decide it.
        if (
            (first := _TO_A_HOST.match(text, m.start()))
            and (first.end("v") == m.end("v") or _ENDS_THERE.match(text, first.end()))
            and not _PORT.match(first["v"])
        ):
            yield *first.span("v"), "password"
    for shape in (_NAMED, _GIVEN):
        for m in shape.finditer(text):
            password = shape is _GIVEN or m["password"] is not None
            if end := _named_value(text, m.end(), shape is _GIVEN):
                yield m.end(), end, "password" if password else "secret"


def _named_value(text: str, start: int, given: bool) -> int:
    """Where the value ends that stands behind a name or in a command (``given``), or 0. Between quotes that is plain.
    Otherwise it is what stands before a comma, and one with a bracket in it is code or cannot be told. In an address only
    a password can have one."""
    opened = _OPENED.search(text, max(0, start - 66), start) if given else None
    if end := _quoted(text, start, opened[1] if opened else ""):
        return 0 if _CALL.search(text, start, end) else end
    if (m := _WHOLE.match(text, start)) is None:
        return 0
    value = _clip(_CUT.split(_NEXT.split(m[0])[0])[0])
    return 0 if re.search(r"[()\[\]{}]", value) else start + len(value)
