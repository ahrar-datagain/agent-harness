"""``leak-allow-binary``: the committed list of binary files a repository may hold (G.1).

One entry per line, ``<path glob> <reason>``; ``#`` starts a comment line. The glob is a repository-relative POSIX
glob (``**`` spans folders); it names a path (its first segment has no wildcard) and a literal extension (its
last segment ends in ``.<letters or digits>`` with no wildcard after the dot). The reason is required. A bad line is
refused loudly with its line number. An allowed binary is still checked: a SQLite store is refused whatever the list
says, and its printable strings are scanned like text.
"""

import re
from pathlib import Path, PurePosixPath
from typing import Final, Self, final

from .model import LeakError

_EXTENSION: Final = re.compile(r".*\.[A-Za-z0-9]+")
_WILDCARDS: Final = frozenset("*?[]")


@final
class AllowBinary:
    __slots__ = ("_entries",)

    def __init__(self, entries: tuple[tuple[int, str, str], ...]) -> None:
        self._entries = entries

    @classmethod
    def empty(cls) -> Self:
        return cls(())

    @classmethod
    def parse(cls, text: str) -> Self:
        entries: list[tuple[int, str, str]] = []
        for number, raw in enumerate(text.removeprefix("﻿").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            glob = parts[0]
            reason = parts[1].strip() if len(parts) == 2 else ""
            segments = glob.split("/")
            last = segments[-1]
            ext = last.rsplit(".", 1)[-1] if "." in last else ""
            if (
                not reason
                or glob.startswith("/")
                or ".." in segments
                or not segments[0]
                or _WILDCARDS & set(segments[0])
                or not _EXTENSION.fullmatch(last)
                or _WILDCARDS & set(ext)
            ):
                raise LeakError(
                    "leak_allow_binary_bad_line", rule="G.1", detail={"line": number}
                )
            entries.append((number, glob, reason))
        return cls(tuple(entries))

    @classmethod
    def load(cls, path: Path) -> Self:
        """Load the file; a repository without one allows no binary."""
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return cls.empty()
        except OSError as exc:
            raise LeakError(
                "leak_list_unreadable", rule="G.1", detail={"errno": exc.errno or 0}
            ) from None
        try:
            return cls.parse(data.decode("utf-8"))
        except UnicodeDecodeError:
            raise LeakError("leak_list_not_utf8", rule="G.1") from None

    def allows(self, path: str) -> bool:
        p = PurePosixPath(path)
        return any(p.full_match(glob) for _, glob, _ in self._entries)

    def canonical(self) -> str:
        """The entries in a stable form, for the ruleset hash."""
        return "\n".join(
            sorted(f"{glob}\t{reason}" for _, glob, reason in self._entries)
        )

    def __repr__(self) -> str:
        return f"AllowBinary(entries={len(self._entries)})"
