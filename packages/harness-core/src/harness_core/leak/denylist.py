import hashlib
import hmac
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Final, Self, final

from .model import LeakError
from .text import MIN_ENTRY_CHARS, OVERLAP_BYTES, GluedLine, Profile

WORD_HINT: Final = (
    r"If this is part of a longer word, replace the local entry with re:\bname\b "
    "using your word in place of name. Regular expressions run locally only."
)

SALT_MIN_BYTES: Final = 16

OPEN_LEFT: Final = "edge:left"
OPEN_RIGHT: Final = "edge:right"

_JOIN_LABEL: Final = b"agent-harness/leak/join/v3"
_PREFIX_LABEL: Final = b"agent-harness/leak/prefix/v1"
_SALT_ID_LABEL: Final = b"agent-harness/leak/salt-id/v1\0"
_HEADER_RE: Final = re.compile(
    r"# agent-harness leak-denylist\.sealed v3 salt-id=(?P<salt>[0-9a-f]{16}) q=(?P<q>\d{1,6})"
    r" entries=(?P<n>\d{1,9}) regex-local-only=(?P<m>\d{1,9})"
)
_LINE_RE: Final = re.compile(
    r"hmac-sha256:(?P<mac>[0-9a-f]{64}):(?P<tokens>[1-9]\d{0,5}):(?P<len>[1-9]\d{0,6}):(?P<fp>[0-9a-f]{8})"
    r":(?P<joins>-|[0-9a-f]{64}(?:\.[0-9a-f]{64})*)"
)


PREFIX_CHARS: Final = hashlib.blake2b().block_size // 4


def _prefix_length(lengths: Iterable[int]) -> int:
    return min(PREFIX_CHARS, min(lengths, default=0))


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
    except UnicodeDecodeError as error:
        number = len((data[: error.start].decode("utf-8") + "?").splitlines())
        raise LeakError(
            "leak_list_not_utf8", rule="S10", detail={"line": number}
        ) from None


@final
class Salt:
    __slots__ = ("_key", "_prefix_key", "_join_key", "id")

    def __init__(self, key: bytes) -> None:
        if len(key) < SALT_MIN_BYTES:
            raise LeakError(
                "leak_salt_too_short", rule="S10", detail={"min_bytes": SALT_MIN_BYTES}
            )
        self._key = key
        self._join_key = hmac.digest(key, _JOIN_LABEL, "sha256")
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

    def join_mac(self, mac: str, join: str) -> str:
        data = bytes.fromhex(mac) + join.encode("utf-8", "surrogatepass")
        return hmac.digest(self._join_key, data, "sha256").hex()

    def entry_hasher(self) -> hmac.HMAC:
        return hmac.new(self._key, digestmod="sha256")

    def prefix_fp(self, qgram: str) -> str:
        data = qgram.encode("utf-8", "surrogatepass")
        return hashlib.blake2b(data, key=self._prefix_key, digest_size=4).hexdigest()

    def prefix_hasher(self) -> hashlib.blake2b:
        return hashlib.blake2b(key=self._prefix_key, digest_size=4)

    def __repr__(self) -> str:
        return f"Salt(id={self.id})"


@final
class Denylist:
    __slots__ = ("_literals", "_regexes")

    def __init__(
        self,
        literals: tuple[tuple[int, str, int, Profile], ...],
        regexes: tuple[tuple[int, re.Pattern[str]], ...],
    ):
        self._literals = literals
        self._regexes = regexes

    @classmethod
    def empty(cls) -> Self:
        return cls((), ())

    @classmethod
    def parse(cls, text: str) -> Self:
        literals: list[tuple[int, str, int, Profile]] = []
        regexes: list[tuple[int, re.Pattern[str]]] = []
        seen: set[tuple[str, Profile]] = set()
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
                except (
                    re.error,
                    OverflowError,
                    RecursionError,
                    ValueError,
                ):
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
            capture: set[str] = set()
            if entry.startswith("*"):
                capture.add(OPEN_LEFT)
                entry = entry[1:]
            if entry.endswith("*"):
                capture.add(OPEN_RIGHT)
                entry = entry[:-1]
            if not entry or entry != entry.strip() or "*" in entry:
                raise LeakError(
                    "leak_denylist_bad_star", rule="S10", detail={"line": number}
                )
            if len(entry.encode("utf-8", "surrogatepass")) > OVERLAP_BYTES:
                raise LeakError(
                    "leak_denylist_entry_too_long",
                    rule="S10",
                    detail={"line": number, "max_bytes": OVERLAP_BYTES},
                )
            glued = GluedLine.build(entry, capture=capture)
            normal = glued.text
            profile = frozenset(capture)
            if len(normal) < MIN_ENTRY_CHARS:
                raise LeakError(
                    "leak_denylist_entry_too_short",
                    rule="S10",
                    detail={"line": number, "min_chars": MIN_ENTRY_CHARS},
                )
            if (normal, profile) in seen:
                continue
            seen.add((normal, profile))
            literals.append((number, normal, len(glued.starts), profile))
        return cls(tuple(literals), tuple(regexes))

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.parse(_read_text(path, "leak_denylist_missing"))

    @classmethod
    def load_optional(cls, path: Path) -> Self | None:
        try:
            return cls.load(path)
        except LeakError as exc:
            if exc.code != "leak_denylist_missing" or path.is_symlink():
                raise
            return None

    @property
    def literal_count(self) -> int:
        return len(self._literals)

    @property
    def regex_count(self) -> int:
        return len(self._regexes)

    def literals(self) -> tuple[tuple[int, str], ...]:
        return tuple((line, normal) for line, normal, _, _ in self._literals)

    def profiles(self) -> tuple[Profile, ...]:
        return tuple(joins for _, _, _, joins in self._literals)

    def regexes(self) -> tuple[tuple[int, re.Pattern[str]], ...]:
        return self._regexes

    def seal(self, salt: Salt) -> str:
        q = _prefix_length(len(normal) for _, normal, _, _ in self._literals)
        lines: list[str] = []
        for _, normal, tokens, profile in self._literals:
            mac = salt.entry_mac(normal)
            tags = ".".join(sorted(salt.join_mac(mac, join) for join in profile)) or "-"
            lines.append(
                f"hmac-sha256:{mac}:{tokens}:{len(normal)}:{salt.prefix_fp(normal[:q])}:{tags}"
            )
        lines.sort()
        header = (
            f"# agent-harness leak-denylist.sealed v3 salt-id={salt.id} q={q} entries={len(lines)}"
            f" regex-local-only={len(self._regexes)}"
        )
        return "\n".join([header, *lines]) + "\n"

    def __repr__(self) -> str:
        return f"Denylist(literals={len(self._literals)}, regexes={len(self._regexes)})"


@final
class SealedDenylist:
    __slots__ = ("_entries", "_profiles", "lines", "q", "regex_local_only", "salt_id")

    def __init__(
        self,
        salt_id: str,
        q: int,
        entries: tuple[tuple[str, int, str], ...],
        profiles: tuple[Profile, ...],
        regex_local_only: int,
        lines: str,
    ) -> None:
        self.salt_id = salt_id
        self.q = q
        self._entries = entries
        self._profiles = profiles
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
        if re.match(r"# agent-harness leak-denylist\.sealed v[12] ", rows[0][1]):
            raise LeakError(
                "leak_sealed_reseal_from_plaintext",
                rule="S10",
                detail={"line": rows[0][0], "action": "reseal_from_plaintext"},
            )
        header = _HEADER_RE.fullmatch(rows[0][1])
        if header is None:
            raise LeakError(
                "leak_sealed_bad_line", rule="S10", detail={"line": rows[0][0]}
            )
        q = int(header.group("q"))
        entries: list[tuple[str, int, str]] = []
        profiles: list[Profile] = []
        seen: set[tuple[str, str]] = set()
        lengths: dict[str, tuple[int, str]] = {}
        for number, line in rows[1:]:
            m = _LINE_RE.fullmatch(line)
            if m is None or int(m.group("len")) < max(q, 1):
                raise LeakError(
                    "leak_sealed_bad_line", rule="S10", detail={"line": number}
                )
            mac, tags = m.group("mac", "joins")
            info = int(m.group("len")), m.group("fp")
            profile = frozenset(tags.split(".")) if tags != "-" else frozenset[str]()
            if (
                (mac, tags) in seen
                or lengths.setdefault(mac, info) != info
                or (profile and ".".join(sorted(profile)) != tags)
            ):
                raise LeakError(
                    "leak_sealed_bad_line", rule="S10", detail={"line": number}
                )
            seen.add((mac, tags))
            profiles.append(profile)
            entries.append((mac, *info))
        if (
            len(entries) != int(header.group("n"))
            or q != _prefix_length(size for _, size, _ in entries)
            or (entries and q < MIN_ENTRY_CHARS)
        ):
            raise LeakError(
                "leak_sealed_bad_header",
                rule="S10",
                detail={"entries": len(entries), "line": rows[0][0]},
            )
        body = "\n".join(line for _, line in rows[1:])
        return cls(
            header.group("salt"),
            q,
            tuple(entries),
            tuple(profiles),
            int(header.group("m")),
            body,
        )

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.parse(_read_text(path, "leak_sealed_missing"))

    def profiles(self) -> tuple[Profile, ...]:
        return self._profiles

    def entries(self) -> tuple[tuple[str, int, str], ...]:
        return self._entries

    def __repr__(self) -> str:
        return f"SealedDenylist(entries={len(self._entries)}, salt_id={self.salt_id})"
