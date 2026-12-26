"""The built-in patterns (G.1): value rules, path rules, their class ids and the two profiles.

Every value rule is linear in the text: it either starts with a literal (so ``re`` uses its fast literal search) or is
found by a literal anchor and checked in a bounded window around it. No rule backtracks over a long alphanumeric run.
Every rule's widest match is at most `text.MAX_BUILTIN_WIDTH` characters (tested), which keeps window seams safe.

Prefixes that the repository's own privacy check greps for are written in escaped form here (a one-character class),
so this file never holds the literal prefix it detects. No rule names a particular product or service of ours: a
vendor-prefixed live key is caught by its shape (`token.prefixed`), and a dev's own product, tool and host names belong
on their deny-list.

Every class has a fix hint; none of them ever repeats a matched value.
"""

import base64
import hashlib
import ipaddress
import json
import math
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Final, cast
from urllib.parse import unquote

from .text import MAX_BUILTIN_WIDTH

type Span = tuple[int, int, str]
"""(start, end, class id) of one match, as offsets into the text given."""

type Finder = Callable[[str], Iterable[Span]]

# --- class ids -------------------------------------------------------------------------------------------------------

TOKEN_CLASSES: Final = (
    "token.prefixed",
    "token.anthropic",
    "token.openai",
    "token.github",
    "token.aws",
    "token.slack",
    "token.stripe",
    "token.google",
    "token.brave",
    "token.pem",
    "token.generic",
    "token.jwt",
    "token.dsn",
)
VALUE_CLASSES: Final = (
    *TOKEN_CLASSES,
    "addr.ipv4_private",
    "addr.ipv4_tailnet",
    "addr.ipv6_private",
    "addr.ipv4_target",
    "addr.tailnet_host",
    "path.home",
    "path.uid_runtime",
    "person.email",
    "ref.t3",
)
PATH_CLASSES: Final = (
    "file.env",
    "file.credential_location",
    "file.generic_name",
    "file.browser_profile",
    "file.local_state",
    "file.db_dump",
    "file.export",
)
BINARY_CLASSES: Final = ("binary.not_allowed", "binary.store")
DENYLIST_CLASS: Final = "denylist"
SCAN_IDS: Final = (
    "scan.unreadable",
    "scan.unsupported",
    "scan.encrypted",
    "scan.archive_cycle",
    "scan.archive_bomb",
    "scan.object_missing",
    "scan.not_regular",
)
"""Findings about input the engine could not scan. They are not a class a profile can turn off: an input that cannot
be read is always refused."""

ALL_CLASSES: Final = frozenset(
    (*VALUE_CLASSES, *PATH_CLASSES, *BINARY_CLASSES, DENYLIST_CLASS)
)

STRICT: Final = ALL_CLASSES
"""Every class: the harness repository and outbound agent text (ticket fields, checkpoints, PR bodies)."""

PRODUCT: Final = frozenset(
    (
        *TOKEN_CLASSES,
        "path.home",
        "path.uid_runtime",
        "addr.ipv4_tailnet",
        "addr.tailnet_host",
        "ref.t3",
        "file.env",
        "file.credential_location",
        "file.local_state",
        "file.db_dump",
        *BINARY_CLASSES,
        DENYLIST_CLASS,
    )
)
"""A dev's own product repositories: secrets, the dev's login and home, tailnet addresses, T3 references, credential
files in their known locations, local stores, binaries and the deny-list. Not: email addresses, RFC 1918 or public
addresses, or generic file names, which product code holds for ordinary reasons."""

AGENTS: Final = frozenset(
    (*TOKEN_CLASSES, "file.env", "file.credential_location", DENYLIST_CLASS)
)
"""What only our own agents read, on machines of ours, such as the call of a reader: secrets, the files that hold them and the
deny-list. A home path, a thread or an address of ours is what they work with."""

PROFILES: Final = {"strict": STRICT, "product": PRODUCT}

FIX_HINTS: Final = {
    "token": "remove the secret and rotate it; read it from the environment or a secret store at run time",
    "addr": "replace the address with a placeholder (<server>, <tailnet-host>) or an RFC 5737 address",
    "path": "replace the home or runtime path with $HOME, ~ or <user>",
    "person": "replace the address with one at example.com, or a GitHub noreply address",
    "ref": "remove the T3 thread or environment reference",
    "file": "do not commit or publish this file; keep it local (and list it in .gitignore)",
    "binary": "list the file in leak-allow-binary with a reason, or do not commit it; never commit a real store",
    "denylist": "remove the private name from the file or message",
    "scan": "the engine could not read this input, so it cannot vouch for it: remove it or make it readable",
}


def fix_hint(pattern_id: str) -> str:
    """The fix for a pattern id, value-free."""
    family = pattern_id.split(":", 1)[0].split(".", 1)[0]
    return FIX_HINTS.get(family, FIX_HINTS["scan"])


# --- shared checks ---------------------------------------------------------------------------------------------------

_PLACEHOLDER_WORDS: Final = frozenset(
    (
        "password",
        "pass",
        "passwd",
        "pwd",
        "secret",
        "changeme",
        "example",
        "redacted",
        "none",
        "null",
        "xxx",
        "token",
    )
)


_VARIABLE: Final = r"[A-Za-z_][A-Za-z0-9_]*"
_REFERENCE: Final = re.compile(
    rf"\$(?:{_VARIABLE}|[0-9]+)|%{_VARIABLE}%|%\({_VARIABLE}\)s|%s"
)
_OPENER: Final = re.compile(r"(?:\${1,2}|#)?\{|\$\(")
_AFFIX: Final = re.compile(r"[a-zA-Z_.-]*")
_QUOTED: Final = (
    r"""'(?:[^'\\]|\\.)*+'|"(?:[^"\\]|\\.)*+"|\x60(?:[^\x60\\]|\\.)*+\x60"""
)
# A subscript or the first key argument selects a name. Consume its quotes
# with the lookup so that the next argument is still checked as a value.
_LOOKUP: Final = r"(?:\[|\b(?:getenv|get)\s*\(|\bindex\s+[\w.$-]+)\s*"
_LITERAL: Final = re.compile(
    rf"(?P<lookup>{_LOOKUP}(?:{_QUOTED}))|(?P<quoted>{_QUOTED})"
    r"|(?::?[-+=]|\|\||\?\?|\bor\b|\b(?:echo|default)\s++|(?P<call>\bcoalesce\([^(),]*,))"
    # Let the next match handle a nested lookup or expression after a fallback.
    rf"""[ \t]*+(?!{_OPENER.pattern}|[\w.]*?{_LOOKUP}['"\x60])"""
    r"""(?P<bare>[^\s'"\x60}]+)"""
)


def _expression_end(text: str, start: int, limit: int) -> int:
    """Skip one balanced template, keeping separators in code out of the login syntax."""
    opening = _OPENER.match(text, start, limit)
    if opening is None:
        return start
    pairs = {"{": "}", "(": ")"}
    stack = [pairs[text[opening.end() - 1]]]
    quote = ""
    pos = opening.end()
    while pos < limit:
        char = text[pos]
        pos += 1
        if char in "\r\n":
            break
        if char == "\\":
            pos += 1
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"\x60":
            quote = char
        elif char in pairs:
            stack.append(pairs[char])
        elif char == stack[-1]:
            stack.pop()
            if not stack:
                return pos
    return start


def _expressions(text: str, start: int, stop: int) -> Iterator[tuple[int, int]]:
    """Each outer expression once. Stop on malformed input without rescanning its suffix."""
    for opening in _OPENER.finditer(text, start, stop):
        if opening.start() < start:
            continue
        start = _expression_end(text, opening.start(), stop)
        if start == opening.start():
            break
        yield opening.start(), start


def _reference(value: str) -> bool:
    if _REFERENCE.fullmatch(value):
        return True
    pos = 0
    for start, stop in _expressions(value, 0, len(value)):
        if not _AFFIX.fullmatch(value, pos, start):
            return False
        pos = stop
    return pos > 0 and pos == len(value)


def _separator(text: str, start: int, stop: int, pattern: re.Pattern[str]) -> int:
    """Find a field separator outside templates, including compound usernames."""
    for opening, end in _expressions(text, start, stop):
        if match := pattern.search(text, start, opening):
            return match.start()
        start = end
    match = pattern.search(text, start, stop)
    return match.start() if match else -1


_COLON: Final = re.compile(":")


def _split_pair(value: str) -> tuple[str, str, str]:
    colon = _separator(value, 0, len(value), _COLON)
    if colon < 0:
        return value, "", ""
    return value[:colon], ":", value[colon + 1 :]


def _placeholder(value: str) -> bool:
    v = value.strip()
    if not v or _reference(v) or (v.startswith("<") and v.endswith(">")):
        return True
    low = v.lower()
    return low in _PLACEHOLDER_WORDS or set(low) <= set("x*.-_")


def _entropy(value: str) -> float:
    n = len(value)
    counts: dict[str, int] = {}
    for c in value:
        counts[c] = counts.get(c, 0) + 1
    return -sum((k / n) * math.log2(k / n) for k in counts.values())


def _word_char(c: str) -> bool:
    return c.isalnum() or c == "_"


def _regex(
    rx: re.Pattern[str],
    cls: str,
    check: Callable[[str, re.Match[str]], bool] | None = None,
    *,
    word_start: bool = False,
) -> Finder:
    """A finder for one regex. ``word_start`` asks for a word boundary before the match:
    checked here rather than as a leading ``\\b``, which would stop ``re`` from using its
    fast literal-prefix search (measured: 30x slower on 10 MB)."""

    def find(text: str) -> Iterator[Span]:
        for m in rx.finditer(text):
            s = m.start()
            if word_start and s > 0 and _word_char(text[s - 1]):
                continue
            if check is None or check(text, m):
                yield (s, m.end(), cls)

    return find


# --- tokens ----------------------------------------------------------------------------

_PREFIXED: Final = re.compile(
    r"_(?:live|test|sess|verify|mcp|mcr)[_-]?(?P<tail>[A-Za-z0-9_-]{12,128})"
)
_PREFIX_REVERSED: Final = re.compile(r"[a-z]{2,8}")
_HEX_KEY: Final = re.compile(r"[0-9a-fA-F]{24,128}")
_LONG_ALNUM: Final = re.compile(r"[A-Za-z0-9]{20,128}")
_CAMEL_WORDS: Final = re.compile(r"(?:[A-Z][a-z]++|[0-9]++)++")
_ANTHROPIC: Final = re.compile(r"s[k]-ant-[A-Za-z0-9_-]{20,255}")
_OPENAI: Final = re.compile(
    r"s[k]-(?:proj-[A-Za-z0-9_-]{20,255}|[A-Za-z0-9_-]{40,255})"
)
_GITHUB_CLASSIC: Final = re.compile(r"gh[pousr]_([A-Za-z0-9]{30,255})")
_GITHUB_FINE: Final = re.compile(r"github_pat_([A-Za-z0-9_]{40,255})")
_AWS: Final = re.compile(r"A[KS]IA([0-9A-Z]{16})(?![0-9A-Za-z])")
_SLACK: Final = re.compile(r"xox[baposr]-([A-Za-z0-9-]{10,255})")
_STRIPE_SECRET: Final = re.compile(r"s[k]_live_([A-Za-z0-9]{16,255})")
_STRIPE_RESTRICTED: Final = re.compile(r"r[k]_live_([A-Za-z0-9]{16,255})")
_GOOGLE: Final = re.compile(r"AIza([A-Za-z0-9_-]{35})(?![A-Za-z0-9_-])")
_BRAVE: Final = re.compile(r"BSA[A-Za-z0-9_-]{20,40}(?![A-Za-z0-9_-])")
_PEM: Final = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_GENERIC: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:api[_-]?key|access[_-]?key(?:[_-]?id)?|secret[_-]?key|client[_-]?secret"
    r"|auth[_-]?token|access[_-]?token|refresh[_-]?token|private[_-]?key"
    r"|token|secret|password|passwd|pwd)"
    r"[\"']?[ \t]{0,8}(?::=|=>|:|=)[ \t]{0,8}"
    r"""(?:(?P<q>["'])(?P<quoted>(?:(?!(?P=q))[\x21-\x7e]){16,4096})(?P=q)"""
    r"|(?P<bare>[A-Za-z0-9/_+=.\-]{16,4096}))"
)
_AUTH_SCHEME: Final = re.compile(
    r"""(?ai)(?P<header>authorization["']?[ \t]{0,8}:[ \t]{0,8}["']?)?"""
    r"(?P<scheme>bearer|basic)[ \t]{1,8}"
)
_BEARER: Final = re.compile(r"[A-Za-z0-9._~+/\-=]{16,4096}")
# Stop before the first "=". _decode64 restores padding from the body length.
_BASIC: Final = re.compile(r"[A-Za-z0-9+/]{2,4096}")
_JWT_HEADER: Final = re.compile(
    rf"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{{3,{MAX_BUILTIN_WIDTH}}}+(?=\.)"
)
_JWT_TAIL: Final = re.compile(r"\.[A-Za-z0-9_-]++\.[A-Za-z0-9_-]++")
_SCHEME_SEP: Final = re.compile("://")
_SCHEME_REVERSED: Final = re.compile(
    r"(?:[a-z0-9._-]{1,64}\+)?"
    r"(?:lqsergtsop|sergtsop|lqsym|bdairam|ssider|sider|bdognom"
    r"|spqma|pqma|lqssm|revreslqs|sptth|ptth)",
    re.IGNORECASE,
)
_USER_END: Final = re.compile(r"[/\s:@]")
_PASSWORD_END: Final = re.compile(r"[/\s@]")


def _userinfo_end(text: str, start: int) -> int:
    # Preserve the existing field widths, including any templates.
    # A missing closing brace must not rescan all following addresses.
    boundary = text.find("://", start, start + 256 + 1 + 1024 + 1)
    stop = len(text) if boundary < 0 else boundary
    colon = _separator(text, start, min(stop, start + 257), _USER_END)
    if colon < 0 or text[colon] != ":":
        return start
    sep = colon + 1
    end = _separator(text, sep, min(stop, sep + 1025), _PASSWORD_END)
    return end + 1 if end > sep and text[end] == "@" else start


_ATTRIBUTE_PATH: Final = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
)


def _varied(tail: str) -> bool:
    """A single repeated character in the entire payload is a documentation sample."""
    return len(set(tail) - {"-", "_"}) > 1


def _token_ok(_text: str, m: re.Match[str]) -> bool:
    return _varied(m.group(1))


def _api_key_ok(_text: str, m: re.Match[str]) -> bool:
    # The generic key pattern also matches the longer service prefixes.
    payload = m.group()[3:]
    for marker in ("ant-api03-", "ant-", "proj-"):
        if payload.startswith(marker):
            return _varied(payload[len(marker) :])
    return _varied(payload)


def _aws_ok(_text: str, m: re.Match[str]) -> bool:
    return _token_ok(_text, m) and not m.group().endswith(
        "EXAMPLE"
    )  # AWS's documentation keys end so


def _brave_ok(_text: str, m: re.Match[str]) -> bool:
    tail = m.group()[3:]
    has_digit = any(c.isdigit() for c in tail)
    return (
        has_digit and any(c.islower() for c in tail) and any(c.isupper() for c in tail)
    )


def _generic_ok(text: str, m: re.Match[str]) -> bool:
    value = m.group("quoted") or m.group("bare")
    after = text[m.end() : m.end() + 1]
    if not m.group("q") and (after in ("(", "[") or _ATTRIBUTE_PATH.fullmatch(value)):
        return False  # a call, an index or an attribute path
    return _generic_value(value)


def _defaults(value: str) -> Iterator[str]:
    """Visit each expression once. A closing command parenthesis is syntax,
    while the same character inside a braced default belongs to the value."""
    for start, end in _expressions(value, 0, len(value)):
        body = value[start : end - 1].replace(r"\"", '"')
        for match in _LITERAL.finditer(body):
            if match["quoted"]:
                yield match["quoted"][1:-1]
            elif match["bare"]:
                bare = match["bare"]
                yield bare.removesuffix(")") if match["call"] else bare


def _generic_value(value: str) -> bool:
    if _reference(value):
        return any(not _example_password(v, default=True) for v in _defaults(value))
    if _placeholder(value):
        return False
    return _random_value(value)


def _random_value(value: str) -> bool:
    if len(value) < 16:
        return False
    low = value.lower()
    if any(word in low for word in ("example", "placeholder", "changeme", "your")):
        return False
    has_digit = any(c.isdigit() for c in value)
    has_alpha = any(c.isalpha() for c in value)
    return has_digit and has_alpha and _entropy(value) >= 3.0


def _decode64(value: str, *, url: bool = False) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.b64decode(padded, altchars=b"-_" if url else None, validate=True)


def _basic_pair(value: str, header: bool) -> tuple[str, str] | None:
    try:
        raw = _decode64(value).rstrip(b" \t\r\n")
    except ValueError:
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        if not header:
            return None
        decoded = raw.decode("latin-1")
    user, sep, password = _split_pair(decoded)
    if not sep or not decoded.strip(":") or re.search(r"[\x00-\x1f\x7f-\x9f]", decoded):
        return None
    return user, password


def _find_auth(text: str) -> Iterator[Span]:
    # Only advance past the scheme. An invalid value may itself start a new credential.
    for m in _AUTH_SCHEME.finditer(text):
        start = m.start()
        if start and _word_char(text[start - 1]):
            continue
        basic = m.group("scheme").lower() == "basic"
        token = (_BASIC if basic else _BEARER).match(text, m.end())
        if token is None:
            continue
        value = token.group()
        # A word after a bare scheme can be ordinary prose. Basic stops
        # before the padding, so check the following character too.
        header = m.group("header")
        if (
            not header
            and not (basic and text.startswith("=", token.end()))
            and value.rstrip(".").isalpha()
            and (value.islower() or value.isupper() or value.istitle())
        ):
            continue
        if basic:
            # Basic encodes user:password, unlike ordinary base64 text.
            if _basic_pair(value, bool(header)) is None:
                continue
        elif _placeholder(value) or _entropy(value) < 3.0:
            continue
        yield start, token.end(), "token.generic"


def _find_jwt(text: str) -> Iterator[Span]:
    """Visit each dotted segment once as a potential header, even after another dotted word."""
    if "." not in text:
        return
    for header in _JWT_HEADER.finditer(text):
        start = header.start()
        tail = _JWT_TAIL.match(text, header.end(), start + MAX_BUILTIN_WIDTH)
        if tail is None:
            continue
        try:
            raw = _decode64(header.group(), url=True)
            if not raw.lstrip().startswith(b"{"):
                continue
            obj = json.loads(raw.decode("utf-8"))
        except ValueError, RecursionError:
            continue
        if isinstance(obj, dict) and "alg" in obj:
            yield start, tail.end(), "token.jwt"


def _find_prefixed(text: str) -> Iterator[Span]:
    """A vendor-prefixed live or test key: ``<2-8 lowercase>_live_<random>`` (also ``_test``,
    ``_sess``, ``_verify``, ``_mcp``, ``_mcr``). Anchored on the literal kind; the prefix is
    read backwards. The tail must look random (mixed case with a digit, or 24 or more hex
    digits, which have a smaller alphabet and need a separate check), so a snake_case identifier is not a key.
    Vendor rules with a known prefix come first and win at the same place."""
    for m in _PREFIXED.finditer(text):
        i = m.start()
        prefix = _PREFIX_REVERSED.match(text[max(0, i - 8) : i][::-1])
        if prefix is None:
            continue
        start = i - prefix.end()
        if start > 0 and _word_char(text[start - 1]):
            continue
        tail = m.group("tail")
        if not _varied(tail) or tail.count("_") * 8 > len(tail):
            continue
        if _HEX_KEY.fullmatch(tail.replace("_", "").replace("-", "")):
            yield (start, m.end(), "token.prefixed")
            continue
        if _entropy(tail) < 3.5:
            # A random draw can repeat characters. Keep accepting longer
            # mixed alphanumerics unless the entire tail repeats a shorter
            # motif, which matches inside two copies with the ends removed.
            if not _LONG_ALNUM.fullmatch(tail) or tail in (tail + tail)[1:-1]:
                continue
        mixed_case = (
            any(c.isdigit() for c in tail)
            and any(c.islower() for c in tail)
            and any(c.isupper() for c in tail)
        )
        if _CAMEL_WORDS.fullmatch(tail):
            continue  # unit_test_HttpClient2Retry: an identifier, not a key
        if mixed_case:
            yield (start, m.end(), "token.prefixed")


def _find_dsn(text: str) -> Iterator[Span]:
    """``scheme://user:password@``, anchored on ``://``; the scheme is read backwards."""
    for m in _SCHEME_SEP.finditer(text):
        i = m.start()
        scheme = _SCHEME_REVERSED.match(text[max(0, i - 80) : i][::-1])
        if scheme is None:
            continue
        start = i - scheme.end()
        if start > 0 and _word_char(text[start - 1]):
            continue
        end = _userinfo_end(text, m.end())
        if end > m.end():
            yield (start, end, "token.dsn")


# --- addresses -------------------------------------------------------------------------

_IPV4_TAIL: Final = re.compile(r"\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})")
_VERSION_BEFORE: Final = re.compile(r"(?i)(?:\bv|\bversion)[ \t]*[:=]?[ \t]*$")
_SSH_BEFORE: Final = re.compile(r"\bssh\b")
_DOC_NETS: Final = ((192, 0, 2), (198, 51, 100), (203, 0, 113))


_CIDR: Final = re.compile(r"/(\d{1,3})(?!\d)")


def _network_literal(text: str, end: int, address: str) -> bool:
    """``address/prefix`` naming a whole network (host bits zero, e.g. ``10.0.0.0/8`` or
    ``fc00::/7``) describes a range, not a host, so it is not a private value. A host address
    written with its prefix (host bits set) still is."""
    m = _CIDR.match(text, end)
    if m is None:
        return False
    try:
        network = ipaddress.ip_network(f"{address}/{m.group(1)}", strict=True)
    except ValueError:
        return False
    return network.num_addresses > 1


def _ipv4_class(octets: tuple[int, int, int, int]) -> str | None:
    a, b, c, _ = octets
    if max(octets) > 255:
        return None
    if (a, b, c) in _DOC_NETS or a in (0, 127) or a >= 224 or (a, b) == (169, 254):
        return "green"
    if a == 10 or (a == 172 and 16 <= b <= 31) or (a, b) == (192, 168):
        return "addr.ipv4_private"
    if a == 100 and 64 <= b <= 127:
        return "addr.ipv4_tailnet"
    return "public"


def _find_ipv4(text: str) -> Iterator[Span]:
    """Dotted quads, anchored on the literal ``.b.c.d`` tail (fast); the first octet is
    read backwards. Never part of a longer dotted number or a word; never a version."""
    for m in _IPV4_TAIL.finditer(text):
        i = m.start()
        start = i
        while start > 0 and i - start < 3 and text[start - 1].isdigit():
            start -= 1
        if start == i:
            continue
        before = text[start - 1] if start > 0 else ""
        after = text[m.end() : m.end() + 2]
        if before == "." or (before and _word_char(before)):
            continue
        if after[:1] and (
            _word_char(after[0]) or (after[0] == "." and after[1:2].isdigit())
        ):
            continue
        if _VERSION_BEFORE.search(text[max(0, start - 24) : start]):
            continue  # "v10.1.2.3", "version 10.1.2.3": a version, never an address
        octets = (int(text[start:i]), int(m.group(1)), int(m.group(2)), int(m.group(3)))
        cls = _ipv4_class(octets)
        if cls in (None, "green") or _network_literal(
            text, m.end(), text[start : m.end()]
        ):
            continue
        if cls == "public":
            line_start = text.rfind("\n", max(0, start - 512), start) + 1
            prefix = text[max(line_start, start - 512) : start]
            if not (
                prefix.endswith("://")
                or prefix.endswith("@")
                or _SSH_BEFORE.search(prefix)
            ):
                continue
            cls = "addr.ipv4_target"
        yield (start, m.end(), cls)


_IPV6_ANCHOR: Final = re.compile(r"[fF][cCdDeE][0-9a-fA-F]{2}:|:[fF]{4}:")
_IPV6_CHARS: Final = frozenset("0123456789abcdefABCDEF:.")
_IPV6_ZONE: Final = re.compile(r"%[0-9A-Za-z._~-]{1,32}")
_IPV6_MAX: Final = 45
_IPV6_CAUGHT: Final = (
    ipaddress.IPv6Network("fc00::/7"),  # unique local, the tailnet range among them
    ipaddress.IPv6Network("fe80::/10"),  # link-local
)
_IPV4_PRIVATE_NETS: Final = tuple(
    ipaddress.IPv4Network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)


def _ipv6_address(candidate: str) -> ipaddress.IPv6Address | None:
    for form in (candidate, candidate.rstrip(".:")):
        try:
            return ipaddress.IPv6Address(form)
        except ValueError:
            continue
    return None


def _find_ipv6(text: str) -> Iterator[Span]:
    """Private IPv6: unique local (fc00::/7) and link-local (fe80::/10) addresses, zone ids
    included, and IPv4-mapped forms of private IPv4. Anchored on a first group ``fc..``-``fe..``
    or on ``:ffff:``; the whole address around the anchor is read and parsed, compressed or
    expanded. Documentation (2001:db8::/32) and loopback addresses never match."""
    if ":" not in text:
        return
    covered = -1
    for m in _IPV6_ANCHOR.finditer(text):
        if m.start() < covered:
            continue
        start = m.start()
        while (
            start > 0
            and m.start() - start < _IPV6_MAX
            and text[start - 1] in _IPV6_CHARS
        ):
            start -= 1
        # A label can end in hex letters. Preserve an actual preceding
        # address group, including documentation prefixes and mapped forms.
        if (
            not m[0].startswith(":")
            and start < m.start()
            and text[m.start() - 1] == ":"
            and (start == m.start() - 1 or (start > 0 and _word_char(text[start - 1])))
        ):
            start = m.start()
        end = m.end()
        while end < len(text) and end - start < _IPV6_MAX and text[end] in _IPV6_CHARS:
            end += 1
        covered = end
        if start > 0 and _word_char(text[start - 1]):
            continue
        address = _ipv6_address(text[start:end])
        zone = _IPV6_ZONE.match(text, end)
        stop = zone.end() if zone else end
        if address is None or (stop < len(text) and _word_char(text[stop])):
            continue
        if _network_literal(text, stop, str(address)):
            continue
        mapped = address.ipv4_mapped
        if any(address in net for net in _IPV6_CAUGHT) or (
            mapped is not None and any(mapped in net for net in _IPV4_PRIVATE_NETS)
        ):
            yield (start, stop, "addr.ipv6_private")


_TSNET: Final = re.compile(r"\.ts\.net(?![A-Za-z0-9-])", re.IGNORECASE)
_TAIL_REVERSED: Final = re.compile(
    r"[a-z0-9]{1,32}liat\.[a-z0-9-]{1,63}", re.IGNORECASE
)


def _find_tailnet_host(text: str) -> Iterator[Span]:
    for m in _TSNET.finditer(text):
        i = m.start()
        r = _TAIL_REVERSED.match(text[max(0, i - 100) : i][::-1])
        if r:
            yield (i - r.end(), m.end(), "addr.tailnet_host")


# --- home and runtime paths ------------------------------------------------------------
# The roots are written with a one-character class so this file never holds them.

_NAME: Final = r"(?P<name>[^/\s\"'`<>$:;,|(){}\[\]\\*?]{1,255})"
_HOME_LINUX: Final = re.compile(r"/hom[e]/" + _NAME)
_HOME_MAC: Final = re.compile(r"/(?i:User[s])/" + _NAME)
_WINDOWS_HOME: Final = re.compile(r"Users\\{1,2}(?P<name>[^\\/\s\"'<>$%:;,|*?]{1,255})")
_DRIVE_BEFORE: Final = re.compile(r"\\{1,2}:[A-Za-z](?![A-Za-z0-9_])")
_HOME_ALLOWED: Final = frozenset(
    (
        "example",
        "runner",
        "you",
        "yourname",
        "your-name",
        "user",
        "username",
        "me",
        "name",
        "ubuntu",
    )
)
_HOME_ALLOWED_LINUX: Final = frozenset(("linuxbrew",))
_HOME_ALLOWED_MAC: Final = frozenset(("shared",))
_WINDOWS_ALLOWED: Final = frozenset((*_HOME_ALLOWED, "public", "default", "all users"))
_UID_RUNTIME: Final = re.compile(r"/run/user/\d{1,10}(?!\w)")


_LOCAL_FILE_PREFIXES: Final = ("file://", "file://localhost")


def _path_start_ok(text: str, start: int) -> bool:
    """An absolute path starts the token: not inside a URL path or after ~, $ or a word."""
    for prefix in _LOCAL_FILE_PREFIXES:
        pos = start - len(prefix)
        if pos >= 0 and text[pos:start].lower() == prefix:
            return pos == 0 or not _word_char(text[pos - 1])
    return start == 0 or not (_word_char(text[start - 1]) or text[start - 1] in ".~$/")


def _home_checker(allowed: frozenset[str]) -> Callable[[str, re.Match[str]], bool]:
    def ok(text: str, m: re.Match[str]) -> bool:
        if not _path_start_ok(text, m.start()):
            return False
        name = m.group("name").casefold()
        if name.isdecimal() and m.group().startswith("/" + "users/"):
            return False  # Numeric web route.
        if name in _HOME_ALLOWED or name in allowed:
            return False
        return not (name[0] == "%" or set(name) <= {"."})

    return ok


def _find_windows_home(text: str) -> Iterator[Span]:
    """``C:\\Users\\<name>`` (or JSON-escaped): anchored on ``Users``, the drive read
    backwards; the span starts at the drive letter."""
    for m in _WINDOWS_HOME.finditer(text):
        drive = _DRIVE_BEFORE.match(text[max(0, m.start() - 4) : m.start()][::-1])
        if drive is None:
            continue
        name = m.group("name").casefold()
        if name in _WINDOWS_ALLOWED or set(name) <= {"."}:
            continue
        yield (m.start() - drive.end(), m.end(), "path.home")


def _uid_ok(text: str, m: re.Match[str]) -> bool:
    return _path_start_ok(text, m.start())


# --- people and threads ----------------------------------------------------------------

_AT: Final = re.compile("@")
_LOCAL_REVERSED: Final = re.compile(r"[A-Za-z0-9._%+\-]{1,64}")
_DOMAIN: Final = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.){1,8}[A-Za-z]{2,24}(?![A-Za-z0-9-])"
)
_EXACT_EXAMPLE_DOMAIN: Final = "acme.com"
_EXAMPLE_DOMAINS: Final = ("example.com", "example.org", "example.net")
_RESERVED_TLDS: Final = frozenset(("example", "invalid", "test", "localhost"))
_IMAGE_TLDS: Final = frozenset(
    ("png", "jpg", "jpeg", "gif", "svg", "webp", "ico", "avif", "bmp")
)
# One in two parts: a version that doesn't let it through yet would stop the push of the one that does.
NOREPLY_ROLE_ADDRESSES: Final = frozenset(
    ("noreply@anthropic.com", "noreply@" + "openai.com", "noreply@github.com")
)
"""Vendor role addresses that are not people: the default commit trailers of Claude Code and
Codex, and GitHub's. Every ``*@users.noreply.github.com`` address passes
too. Every other address is a hit (strict profile)."""
_NOREPLY_DOMAIN: Final = "users.noreply.github.com"


def _email_allowed(local: str, domain: str, after: str) -> bool:
    d = domain.lower()
    if f"{local.lower()}@{d}" in NOREPLY_ROLE_ADDRESSES:
        return True
    if d == _NOREPLY_DOMAIN or d.endswith("." + _NOREPLY_DOMAIN):
        return True
    if d == _EXACT_EXAMPLE_DOMAIN or any(
        d == e or d.endswith("." + e) for e in _EXAMPLE_DOMAINS
    ):
        return True
    tld = d.rsplit(".", 1)[-1]
    if tld in _RESERVED_TLDS or tld in _IMAGE_TLDS:
        return True
    return local == "git" and after == ":"  # an ssh remote, git@host:org/repo


def _find_email(text: str) -> Iterator[Span]:
    previous = 0
    reference_at = -1
    for at in _AT.finditer(text):
        i = at.start()
        lm = _LOCAL_REVERSED.match(text[max(0, i - 64) : i][::-1])
        dm = _DOMAIN.match(text, i + 1)
        if not lm or not dm:
            continue
        # A connection's variable and its host can resemble an address.
        # Only exempt a complete reference inside the userinfo field.
        sep = text.rfind("://", max(previous, i - MAX_BUILTIN_WIDTH), i)
        previous = i
        if sep >= 0:
            end = _userinfo_end(text, sep + 3)
            reference_at = (
                end - 1
                if end > sep + 3 and _reference(_split_pair(text[sep + 3 : end - 1])[2])
                else -1
            )
        if i == reference_at:
            continue
        local = lm.group()[::-1]
        domain = dm.group()
        if _email_allowed(local, domain, text[dm.end() : dm.end() + 1]):
            continue
        yield (i - len(local), dm.end(), "person.email")


_T3_LINK: Final = re.compile(r"t3-[a-z]{1,16}://v\d{1,4}/(?=[^\s<>\"'`])")
_T3_TASK: Final = re.compile(r"(?:thread|node):delegated-task:")
_T3_LAUNCH: Final = re.compile(r"mcp:launch:[0-9a-f]{8}")

# The product profile admits ordinary configuration and code. Run these
# exceptions only on a candidate of the indicated class. All other rules,
# including the private list and vendor key formats, still see the text.
_DEFAULT_PASSWORDS: Final = frozenset(("pw", "admin", "root", "postgres", "guest"))
_DSN_HOST: Final = re.compile(
    r"\[([^\]\s]{1,63})\]|([A-Za-z0-9._-]{1,254})(?![A-Za-z0-9._-])"
)
_PARAMETER: Final = re.compile(r"[a-z][a-z0-9_]*=")
_VERSION: Final = re.compile(r"[0-9]{1,2}(?=[._-]|$)")
_WORDS: Final = re.compile(r"[A-Za-z]++(?:[._-][A-Za-z]++)++[.]?")
# Slashes alone occur in base64. Look for a word component or route syntax.
_ROUTE_PART: Final = re.compile(r"/[a-z]{3,}(?:/|$)|[][()*?{}]")
_CAMEL_TEXT: Final = re.compile(r"[a-z]*+(?:[A-Z][a-z]{2,}+)++")


def _local_host(text: str, end: int) -> bool:
    match = _DSN_HOST.match(text, end)
    if match is None:
        return False
    host = (match[1] or match[2]).lower().rstrip(".")
    if host in {
        "localhost",
        "example.com",
        "example.org",
        "example.net",
    } or host.endswith(
        (
            ".localhost",
            ".example.com",
            ".example.org",
            ".example.net",
            ".test",
            ".example",
            ".invalid",
        )
    ):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _password_label(value: str) -> bool:
    if not re.fullmatch(r"[a-z]+(?:[-_][a-z]+)*", value, re.IGNORECASE | re.ASCII):
        return False
    words = re.split("[-_]", value.lower())
    return (
        "".join(words) == "changeme"
        or not _PLACEHOLDER_WORDS.isdisjoint(words)
        or words[-1].endswith(("password", "passwd"))
    )


def _dsn_field(value: str) -> str:
    # A variable starting with two hex digits is not percent-encoded.
    return value if _REFERENCE.fullmatch(value) else unquote(value)


def _example_password(
    password: str, *, user: str = "", strict: bool = False, default: bool = False
) -> bool:
    """Apply the same password policy to an extracted literal and a bare field."""
    if _placeholder(password):
        return True
    if strict:
        return False
    return (
        _password_label(password)
        or password == user
        or password.casefold() in _DEFAULT_PASSWORDS
        or (default and password == "app")
        or password == "…"
    )


def _example_pair(
    user: str, password: str, *, local: bool = False, strict: bool = False
) -> bool:
    # A service key may occupy either field, even with a dummy password
    # or a local host. Basic hides these formats from the outer scan.
    for field in (user, password):
        if any(any(rule.find(field)) for rule in _KEY_RULES):
            return False
    if local:
        return True
    for field in (user, password):
        if _generic_value(field):
            if field == user:
                name, _, domain = user.partition("@")
                if _LOCAL_REVERSED.fullmatch(name) and _DOMAIN.fullmatch(domain):
                    continue
            return False
    return _example_password(password, user=user, strict=strict)


def is_example(
    text: str, start: int, end: int, cls: str, logins: frozenset[str] | None
) -> bool:
    """Decide exceptions after extracting the candidate. Only product has logins."""
    if cls == "token.dsn":
        user, _, password = _split_pair(text[start : end - 1].split("://", 1)[1])
        return _example_pair(
            _dsn_field(user),
            _dsn_field(password),
            local=logins is not None and _local_host(text, end),
            strict=logins is None,
        )
    auth = _AUTH_SCHEME.match(text, start, end) if cls == "token.generic" else None
    if auth is not None and auth["scheme"].lower() == "basic":
        pair = _basic_pair(text[auth.end() : end], bool(auth["header"]))
        # An empty field may mean the other alone is a service key.
        if not pair or not all(pair):
            return False
        if logins is None and not _reference(pair[1]):
            return False
        return _example_pair(*pair)
    if logins is None:
        return False
    if cls == "path.home":
        return (
            text[start:end].replace("\\", "/").rsplit("/", 1)[-1].casefold()
            not in logins
        )
    if cls == "addr.ipv4_tailnet":
        prefix = _CIDR.match(text, end)
        return text[start:end] == "100." + "64.0.0" or (
            prefix is not None and int(prefix[1]) <= 32
        )
    if cls != "token.generic":
        return False
    if auth is not None:
        value = text[auth.end() : end]
        if _PARAMETER.fullmatch(value) and text.startswith(
            ('"', "'", '\\"', "\\'"), end
        ):
            return True
    else:
        generic = _GENERIC.fullmatch(text, start, end)
        if generic is None:
            return False
        value = generic["quoted"] or generic["bare"]
    if value.startswith(("https://", "http://", "../", "./", "~/")):
        return True
    if value.startswith("/") and _ROUTE_PART.search(value):
        return True
    if _CAMEL_TEXT.fullmatch(value):
        return True
    if not (value.islower() or value.isupper() or value.istitle()):
        return False
    # A trailing _12 is indistinguishable from a two-digit version.
    # Admit one short version suffix or numeric word in a label.
    words, versions = _VERSION.subn("a", value)
    return versions <= 1 and _WORDS.fullmatch(words) is not None


# --- the value rules, in priority order ------------------------------------------------


@dataclass(frozen=True, slots=True)
class ValueRule:
    """A value rule: the classes it can report, how it finds them, and the regexes it
    uses (for the width test)."""

    classes: tuple[str, ...]
    find: Finder
    regexes: tuple[re.Pattern[str], ...]
    helpers: tuple[re.Pattern[str], ...] = ()
    """Regexes run only on a bounded slice around a match (not width-limited)."""


def _rule(
    cls: str,
    rx: re.Pattern[str],
    check: Callable[[str, re.Match[str]], bool] | None = None,
    *,
    word_start: bool = True,
) -> ValueRule:
    return ValueRule((cls,), _regex(rx, cls, check, word_start=word_start), (rx,))


def _when_present(pattern: str, rule: ValueRule, flags: int = 0) -> ValueRule:
    """Skip a segment only if a required part of every match is absent."""
    candidate = re.compile(pattern, re.IGNORECASE | flags)
    ascii_candidate = re.compile(pattern)

    def find(text: str) -> Iterator[Span]:
        # A plain ASCII prefix scan can use the regex engine's fast search.
        # For Unicode use exactly the rule's case flags. Never translate
        # offsets between strings. Full matching always sees the original.
        found = (
            ascii_candidate.search(text.lower())
            if text.isascii()
            else candidate.search(text)
        )
        if found:
            yield from rule.find(text)

    return ValueRule(rule.classes, find, (*rule.regexes, candidate), rule.helpers)


# Every key name in _GENERIC ends in one of these before its separator.
# The separator matters for large JSON with names such as token_count.
_ASSIGNMENT = (
    r"""(?:key(?:[_-]?id)?|token|secret|passw(?:ord|d)|pwd)["']?[ \t]{0,8}[:=]"""
)
_SCHEME_WORD = r"b(?:asic|earer)[ \t]"


_KEY_RULES: Final = (
    _rule("token.anthropic", _ANTHROPIC, _api_key_ok),
    _rule("token.openai", _OPENAI, _api_key_ok),
    _rule("token.github", _GITHUB_CLASSIC, _token_ok),
    _rule("token.github", _GITHUB_FINE, _token_ok),
    _rule("token.aws", _AWS, _aws_ok),
    _rule("token.slack", _SLACK, _token_ok),
    _rule("token.stripe", _STRIPE_SECRET, _token_ok),
    _rule("token.stripe", _STRIPE_RESTRICTED, _token_ok),
    _rule("token.google", _GOOGLE, _token_ok),
    _rule("token.brave", _BRAVE, _brave_ok),
    _rule("token.pem", _PEM, word_start=False),
    ValueRule(
        ("token.prefixed",),
        _find_prefixed,
        (_PREFIXED, _PREFIX_REVERSED, _HEX_KEY),
        (_CAMEL_WORDS, _LONG_ALNUM),
    ),
    ValueRule(("token.jwt",), _find_jwt, (_JWT_HEADER,), (_JWT_TAIL,)),
)
VALUE_RULES: Final = (
    *_KEY_RULES,
    ValueRule(
        ("token.dsn",),
        _find_dsn,
        (_SCHEME_SEP, _SCHEME_REVERSED),
        (_USER_END, _PASSWORD_END),
    ),
    _when_present(
        _ASSIGNMENT, _rule("token.generic", _GENERIC, _generic_ok, word_start=False)
    ),
    _when_present(
        _SCHEME_WORD,
        ValueRule(("token.generic",), _find_auth, (_AUTH_SCHEME, _BASIC, _BEARER)),
        re.ASCII,
    ),
    ValueRule(
        ("addr.ipv4_private", "addr.ipv4_tailnet", "addr.ipv4_target"),
        _find_ipv4,
        (_IPV4_TAIL,),
        (_VERSION_BEFORE, _SSH_BEFORE),
    ),
    ValueRule(("addr.ipv6_private",), _find_ipv6, (_IPV6_ANCHOR, _IPV6_ZONE)),
    ValueRule(("addr.tailnet_host",), _find_tailnet_host, (_TSNET, _TAIL_REVERSED)),
    _rule(
        "path.home", _HOME_LINUX, _home_checker(_HOME_ALLOWED_LINUX), word_start=False
    ),
    _rule("path.home", _HOME_MAC, _home_checker(_HOME_ALLOWED_MAC), word_start=False),
    ValueRule(("path.home",), _find_windows_home, (_WINDOWS_HOME,), (_DRIVE_BEFORE,)),
    _rule("path.uid_runtime", _UID_RUNTIME, _uid_ok, word_start=False),
    ValueRule(("person.email",), _find_email, (_AT, _LOCAL_REVERSED, _DOMAIN)),
    _rule("ref.t3", _T3_LINK),
    _rule("ref.t3", _T3_TASK),
    _rule("ref.t3", _T3_LAUNCH),
)

# --- path rules ------------------------------------------------------------------------------------------------------

_ENV_EXAMPLES: Final = frozenset((".env.example", ".env.sample"))
_PRODUCT_EXAMPLES: Final = _ENV_EXAMPLES | {
    ".env.template",
    ".env.dist",
    ".env.defaults",
}
_CREDENTIAL_DIRS: Final = frozenset((".ssh", ".aws", ".kube"))
_CREDENTIAL_SEQUENCES: Final = (
    (".t3", "userdata", "secrets"),
    (".t3", "userdata", "relay-clients"),
    (".t3", "userdata", "device"),
)
_CREDENTIAL_FILES: Final = (
    (".codex", "auth.json"),
    (".codex", "config.toml"),
    (".claude", ".credentials.json"),
)
_CREDENTIAL_NAMES: Final = frozenset((".claude.json", "antigravity-oauth-token"))
_GENERIC_NAMES: Final = frozenset(
    (
        "auth.json",
        "credentials.json",
        "api-token",
        "caddyfile",
        "projects.toml",
        "settings.toml",
        "keep",
        "state.json",
        "fired.log",
    )
)
_AUTH_JSON: Final = re.compile(r"auth[._-][^/]*\.json")
_LOCAL_STATE_SUFFIXES: Final = tuple(
    f"{ext}{tail}"
    for ext in (".sqlite", ".sqlite3", ".db")
    for tail in ("", "-wal", "-shm", "-journal")
)


def _has_sequence(dirs: tuple[str, ...], seq: tuple[str, ...]) -> bool:
    n = len(seq)
    return any(dirs[i : i + n] == seq for i in range(len(dirs) - n + 1))


def path_classes(path: str, *, product: bool = False) -> list[str]:
    """The path classes a repository-relative or archive-member path falls in (case-insensitive names)."""
    parts = tuple(
        p for p in path.replace("\\", "/").lower().split("/") if p not in ("", ".")
    )
    if not parts:
        return []
    name = parts[-1]
    dirs = parts[:-1]
    found: list[str] = []
    examples = _PRODUCT_EXAMPLES if product else _ENV_EXAMPLES
    if (name.startswith(".env") and name not in examples) or name == "service.env":
        found.append("file.env")
    if (
        any(d in _CREDENTIAL_DIRS for d in dirs)
        or any(_has_sequence(dirs, s) for s in _CREDENTIAL_SEQUENCES)
        or any(parts[-len(s) :] == s for s in _CREDENTIAL_FILES)
        or name in _CREDENTIAL_NAMES
    ):
        found.append("file.credential_location")
    if (
        name in _GENERIC_NAMES
        or _AUTH_JSON.fullmatch(name)
        or (dirs[-1:] == ("compact",) and name.endswith(".md"))
    ):
        found.append("file.generic_name")
    if "profile" in dirs:
        found.append("file.browser_profile")
    if name.endswith(_LOCAL_STATE_SUFFIXES):
        found.append("file.local_state")
    if "db-dumps" in dirs or name.endswith(".dump"):
        found.append("file.db_dump")
    if any(
        dirs[i] == "lanes" and dirs[i + 2] == "exports" for i in range(len(dirs) - 2)
    ):
        found.append("file.export")
    return found


SQLITE_MAGIC: Final = b"SQLite format 3\x00"


def _canonical(value: object) -> str:
    """A text form that is the same in every process: sets and dicts are sorted, since
    their order follows the per-process string hash seed."""
    if isinstance(value, (set, frozenset)):
        members = cast(Iterable[object], value)
        return "{" + ",".join(sorted(_canonical(v) for v in members)) + "}"
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        items = sorted((_canonical(k), _canonical(v)) for k, v in mapping.items())
        return "{" + ",".join(f"{k}:{v}" for k, v in items) + "}"
    if isinstance(value, (tuple, list)):
        sequence = cast(Iterable[object], value)
        return "(" + ",".join(_canonical(v) for v in sequence) + ")"
    return repr(value)


def _digest() -> str:
    h = hashlib.sha256(b"agent-harness/leak/builtins/v1\0")
    for rule in VALUE_RULES:
        h.update(",".join(rule.classes).encode())
        for rx in (*rule.regexes, *rule.helpers):
            h.update(b"\0" + rx.pattern.encode() + b"\0" + str(rx.flags).encode())
    for part in (
        _ENV_EXAMPLES,
        _PRODUCT_EXAMPLES,
        _VERSION.pattern,
        _CREDENTIAL_DIRS,
        _CREDENTIAL_SEQUENCES,
        _CREDENTIAL_FILES,
        _CREDENTIAL_NAMES,
        _GENERIC_NAMES,
        _AUTH_JSON.pattern,
        _LOCAL_STATE_SUFFIXES,
        _LOCAL_FILE_PREFIXES,
        _HOME_ALLOWED,
        _HOME_ALLOWED_LINUX,
        _HOME_ALLOWED_MAC,
        _WINDOWS_ALLOWED,
        NOREPLY_ROLE_ADDRESSES,
        _EXACT_EXAMPLE_DOMAIN,
        _EXAMPLE_DOMAINS,
        _RESERVED_TLDS,
        _IMAGE_TLDS,
        _PLACEHOLDER_WORDS,
        _REFERENCE.pattern,
        _OPENER.pattern,
        _AFFIX.pattern,
        _LITERAL.pattern,
        _DEFAULT_PASSWORDS,
        _DSN_HOST.pattern,
        _PARAMETER.pattern,
        _WORDS.pattern,
        _CAMEL_TEXT.pattern,
        _ROUTE_PART.pattern,
        SQLITE_MAGIC,
        STRICT,
        PRODUCT,
        AGENTS,
    ):
        h.update(b"\0" + _canonical(part).encode())
    return h.hexdigest()


BUILTIN_DIGEST: Final = _digest()
"""sha256 over every built-in rule, list and profile: any edit changes the ruleset hash, with no manual version bump."""
