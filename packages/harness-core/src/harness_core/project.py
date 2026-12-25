"""Read a file only if it is a plain one that nobody else owns or links to, and ask Git without changing the checkout."""

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from harness_core.errors import HarnessError
from harness_core.leak.repository import Repository
from harness_core.skills import tree


def require(condition: bool, code: str = "project_invalid") -> None:
    if not condition:
        raise HarnessError(code)


@dataclass(frozen=True, repr=False)
class Snapshot:
    info: os.stat_result = field(compare=False)
    raw: bytes
    key: tuple[int, ...]


def regular(path: Path, *, private: bool = False) -> Snapshot | None:
    """Check links, ownership and mode in addition to the stable handle read."""
    try:
        with tree.directory(path.parent, owned=private) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            if private:
                folder = os.fstat(parent)
                require(
                    info.st_uid == folder.st_uid == os.geteuid()
                    and not (info.st_mode | folder.st_mode) & 0o077
                )
    except FileNotFoundError:
        return None
    return Snapshot(info, tree.read(path, info), tree.key(info))


def local_git(
    repo: Repository, *args: str, missing: bool = False, data: bytes = b""
) -> bytes:
    return repo.run(
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        *args,
        missing=missing,
        data=data,
    )
