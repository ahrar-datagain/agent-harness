"""Sealed comparisons, content identity and private path primitives."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness_core import files

from .model import (
    Count,
    Fact,
    Family,
    canonical,
    require,
)

ZERO = "0" * 64


def digest(data: object) -> str:
    return hashlib.sha256(canonical(data).encode()).hexdigest()


@dataclass(frozen=True)
class Compare(Fact):
    family: Family
    revision: Count


@dataclass(frozen=True)
class Unchanged(Compare):
    """Compare only the head revision. Keep existing two-field encodings intact."""

    mode: Literal["unchanged"] = "unchanged"


def sync(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0))
    try:
        info = os.fstat(fd)
        require(
            (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            and info.st_uid == os.geteuid(),
            "decision_gap",
        )
        files._sync(fd)  # pyright: ignore[reportPrivateUsage]  # U5 also handles macOS full sync.
    finally:
        os.close(fd)


def safe_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid(), "decision_gap")
    return True
