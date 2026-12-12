"""The local deny-list (S10), its salt, and its sealed form for CI.

Plaintext, ``~/.config/agent-harness/leak-denylist.txt`` (never committed)::

    # one entry per line: a literal word or phrase, or re:<regex>. Case-insensitive.
    # A line whose first non-blank character is '#' is a comment; anywhere else '#' is part of the entry.

Sealed, ``leak-denylist.sealed`` (S10, with its header line)::

    # agent-harness leak-denylist.sealed v2 salt-id=<16 hex> q=<n> entries=<n> regex-local-only=<n>
    hmac-sha256:<64 hex>:<token count>:<char length>:<8 hex prefix fingerprint>

- Each entry line is ``HMAC-SHA256(salt, utf8(normal form))``, the normal form being `text.fold` of the entry.
- Lines are sorted by HMAC, so the file shows no order. CI names entry n (1-based, in file order) ``denylist:S<n>``.
- ``salt-id`` lets CI refuse a list sealed with another salt, which would otherwise silently match nothing.
- ``regex-local-only`` is how many ``re:`` entries the plaintext list has (they cannot be sealed).
- ``q`` and the prefix fingerprint are CI's prefilter: ``q`` is the shortest normal form's length; the fingerprint is
  ``BLAKE2b(first q characters, key=prefix key, digest_size=4)``, the prefix key being
  ``HMAC-SHA256(salt, "agent-harness/leak/prefix/v1")``. CI computes one keyed fingerprint per distinct q-gram of the
  text and an entry HMAC only where a fingerprint matches, instead of one HMAC per window length per byte (measured:
  about 85 s per MB of changed text without the prefilter at 30 entry lengths, a few seconds with it). Keyed BLAKE2b is
  a MAC and costs about a third of an HMAC-SHA256 here. Without the salt a fingerprint reveals nothing; with the salt
  the full HMAC can already be dictionary-checked, so it adds no exposure.
"""

import hashlib
import hmac
import re
from pathlib import Path
from typing import Final, Self, final

from .model import LeakError
from .text import MIN_ENTRY_CHARS, fold, token_count

SALT_MIN_BYTES: Final = 16
"""A shorter salt could be brute-forced, and then every sealed name dictionary-checked. 16 bytes is 128 bits."""

_PREFIX_LABEL: Final = b"agent-harness/leak/prefix/v1"
_SALT_ID_LABEL: Final = b"agent-harness/leak/salt-id/v1\0"
_HEADER_RE: Final = re.compile(
    r"# agent-harness leak-denylist\.sealed v2 salt-id=(?P<salt>[0-9a-f]{16}) q=(?P<q>\d{1,6})"
    r" entries=(?P<n>\d{1,9}) regex-local-only=(?P<m>\d{1,9})"
)
_LINE_RE: Final = re.compile(
    r"hmac-sha256:(?P<mac>[0-9a-f]{64}):(?P<tokens>[1-9]\d{0,5}):(?P<len>[1-9]\d{0,6}):(?P<fp>[0-9a-f]{8})"
)


def _read_text(path: Path, missing: str) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise LeakError(missing, rule="S10") from None
    except OSError as exc:
        raise LeakError(
            "leak_list_unreadable", rule="S10", detail={"errno": exc.errno or 0}
        ) from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise LeakError("leak_list_not_utf8", rule="S10") from None


@final
class Salt:
    """The team CI salt. Its ``id`` (a domain-separated hash prefix) is safe to print; the key never is."""

    __slots__ = ("_key", "_prefix_key", "id")

    def __init__(self, key: bytes) -> None:
        if len(key) < SALT_MIN_BYTES:
            raise LeakError(
                "leak_salt_too_short", rule="S10", detail={"min_bytes": SALT_MIN_BYTES}
            )
        self._key = key
        self._prefix_key = hmac.digest(key, _PREFIX_LABEL, "sha256")
        self.id = hashlib.sha256(_SALT_ID_LABEL + key).hexdigest()[:16]

    @classmethod
    def from_hex(cls, value: str) -> Self:
        try:
            key = bytes.fromhex(value.strip())
        except ValueError:
            raise LeakError("leak_salt_not_hex", rule="S10") from None
        return cls(key)

    def entry_mac(self, normal: str) -> str:
        return hmac.digest(
            self._key, normal.encode("utf-8", "surrogatepass"), "sha256"
        ).hex()

    def entry_hasher(self) -> hmac.HMAC:
        """A keyed HMAC object to `copy` per message (cheaper than keying each time)."""
        return hmac.new(self._key, digestmod="sha256")

    def prefix_fp(self, qgram: str) -> str:
        data = qgram.encode("utf-8", "surrogatepass")
        return hashlib.blake2b(data, key=self._prefix_key, digest_size=4).hexdigest()

    def prefix_hasher(self) -> hashlib.blake2b:
        """A keyed fingerprint object to `copy` per q-gram."""
        return hashlib.blake2b(key=self._prefix_key, digest_size=4)

    def __repr__(self) -> str:
        return f"Salt(id={self.id})"


@final
class Denylist:
    """The plaintext deny-list. Its ``repr`` shows only counts; its entries are never printed or raised."""

    __slots__ = ("_literals", "_regexes")

    def __init__(
        self,
        literals: tuple[tuple[int, str, int], ...],
        regexes: tuple[tuple[int, re.Pattern[str]], ...],
    ):
        self._literals = literals
        self._regexes = regexes

    @classmethod
    def empty(cls) -> Self:
        return cls((), ())

    @classmethod
    def parse(cls, text: str) -> Self:
        """Parse S10 text. A bad line is refused loudly with its line number only."""
        literals: list[tuple[int, str, int]] = []
        regexes: list[tuple[int, re.Pattern[str]]] = []
        seen: set[str] = set()
        for number, raw in enumerate(text.removeprefix("﻿").splitlines(), start=1):
            entry = raw.strip()
            if not entry or entry.startswith("#"):
                continue
            if entry.startswith("re:"):
                source = entry[3:]
                if not source:
                    raise LeakError(
                        "leak_denylist_bad_line", rule="S10", detail={"line": number}
                    )
                try:
                    rx = re.compile(source, re.IGNORECASE)
                except re.error:  # its message quotes the pattern: never shown
                    raise LeakError(
                        "leak_denylist_bad_regex", rule="S10", detail={"line": number}
                    ) from None
                if rx.search("") is not None:
                    raise LeakError(
                        "leak_denylist_regex_matches_empty",
                        rule="S10",
                        detail={"line": number},
                    )
                regexes.append((number, rx))
                continue
            normal = fold(entry)
            if len(normal) < MIN_ENTRY_CHARS:
                raise LeakError(
                    "leak_denylist_entry_too_short",
                    rule="S10",
                    detail={"line": number, "min_chars": MIN_ENTRY_CHARS},
                )
            if normal in seen:
                continue  # the same normal form as an earlier line: that line's id is kept
            seen.add(normal)
            literals.append((number, normal, token_count(entry)))
        return cls(tuple(literals), tuple(regexes))

    @classmethod
    def load(cls, path: Path) -> Self:
        """Load the plaintext list. A missing file is ``leak_denylist_missing``: the caller decides (the hooks fail closed)."""
        return cls.parse(_read_text(path, "leak_denylist_missing"))

    @property
    def literal_count(self) -> int:
        return len(self._literals)

    @property
    def regex_count(self) -> int:
        return len(self._regexes)

    def literals(self) -> tuple[tuple[int, str], ...]:
        """(line, normal form) per literal entry, for the matcher. Never print the result."""
        return tuple((line, normal) for line, normal, _ in self._literals)

    def regexes(self) -> tuple[tuple[int, re.Pattern[str]], ...]:
        return self._regexes

    def seal(self, salt: Salt) -> str:
        """The v2 sealed form for CI. Entries are normalized with NFKC."""
        q = min((len(normal) for _, normal, _ in self._literals), default=0)
        lines = sorted(
            f"hmac-sha256:{salt.entry_mac(normal)}:{tokens}:{len(normal)}:{salt.prefix_fp(normal[:q])}"
            for _, normal, tokens in self._literals
        )
        header = (
            f"# agent-harness leak-denylist.sealed v2 salt-id={salt.id} q={q} entries={len(lines)}"
            f" regex-local-only={len(self._regexes)}"
        )
        return "\n".join([header, *lines]) + "\n"

    def __repr__(self) -> str:
        return f"Denylist(literals={len(self._literals)}, regexes={len(self._regexes)})"


@final
class SealedDenylist:
    """The sealed deny-list. Holds only HMACs; ``repr`` shows counts and the salt id."""

    __slots__ = ("_entries", "lines", "q", "regex_local_only", "salt_id")

    def __init__(
        self,
        salt_id: str,
        q: int,
        entries: tuple[tuple[str, int, str], ...],
        regex_local_only: int,
        lines: str,
    ) -> None:
        self.salt_id = salt_id
        self.q = q
        self._entries = entries
        self.regex_local_only = regex_local_only
        self.lines = lines

    @classmethod
    def parse(cls, text: str) -> Self:
        rows = [
            (n, line.strip())
            for n, line in enumerate(text.splitlines(), start=1)
            if line.strip()
        ]
        if not rows:
            raise LeakError("leak_sealed_bad_line", rule="S10", detail={"line": 1})
        if rows[0][1].startswith("# agent-harness leak-denylist.sealed v1 "):
            # An opaque v1 MAC cannot be upgraded from NFC to NFKC.
            raise LeakError("leak_sealed_reseal_from_plaintext", rule="S10")
        header = _HEADER_RE.fullmatch(rows[0][1])
        if header is None:
            raise LeakError(
                "leak_sealed_bad_line", rule="S10", detail={"line": rows[0][0]}
            )
        q = int(header.group("q"))
        entries: list[tuple[str, int, str]] = []
        macs: set[str] = set()
        for number, line in rows[1:]:
            m = _LINE_RE.fullmatch(line)
            if m is None or int(m.group("len")) < max(q, 1) or m.group("mac") in macs:
                raise LeakError(
                    "leak_sealed_bad_line", rule="S10", detail={"line": number}
                )
            macs.add(m.group("mac"))
            entries.append((m.group("mac"), int(m.group("len")), m.group("fp")))
        if len(entries) != int(header.group("n")) or (entries and q < MIN_ENTRY_CHARS):
            raise LeakError(
                "leak_sealed_bad_header", rule="S10", detail={"entries": len(entries)}
            )
        body = "\n".join(line for _, line in rows[1:])
        return cls(
            header.group("salt"), q, tuple(entries), int(header.group("m")), body
        )

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.parse(_read_text(path, "leak_sealed_missing"))

    def entries(self) -> tuple[tuple[str, int, str], ...]:
        """(HMAC hex, normal-form length, prefix fingerprint) per entry, in file order (entry n is ``denylist:S<n>``)."""
        return self._entries

    def __repr__(self) -> str:
        return f"SealedDenylist(entries={len(self._entries)}, salt_id={self.salt_id})"
