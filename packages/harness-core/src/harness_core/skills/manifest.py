"""One canonical release inventory. Only the caller supplies the approved digest."""

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, cast

from harness_core import fs
from harness_core.errors import HarnessError
from harness_core.paths import safe_name

from . import tree

SCHEMA = "agent-harness/skills/1"
DIGEST = re.compile("[0-9a-f]{64}")


class Entry(NamedTuple):
    path: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    harness_version: str
    skills: Mapping[str, tuple[Entry, ...]]
    release_id: str
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def encode(version: str, skills: Mapping[str, tuple[Entry, ...]]) -> bytes:
    data = {
        "schema": SCHEMA,
        "harness_version": version,
        "skills": {
            name: [row._asdict() for row in rows] for name, rows in skills.items()
        },
    }
    return (
        json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    ).encode()


def decode(raw: bytes, pin: str | None = None) -> Manifest:
    release_id = hashlib.sha256(raw).hexdigest()
    if pin is not None and release_id != pin:
        raise HarnessError("skill_manifest_pin")
    try:
        doc = json.loads(raw.decode("utf-8"))
        version = safe_name(doc["harness_version"], what="version")
        items = cast(dict[str, list[dict[str, object]]], doc["skills"])
        if not items:
            raise ValueError
        skills: dict[str, tuple[Entry, ...]] = {}
        for name, rows in items.items():
            safe_name(name, what="skill")
            entries: list[Entry] = []
            seen: set[str] = set()
            for row in rows:
                path, size, digest = row["path"], row["bytes"], row["sha256"]
                if (
                    not isinstance(path, str)
                    or not tree.valid_path(path)
                    or path.casefold() in seen
                    or type(size) is not int
                    or size < 0
                    or not isinstance(digest, str)
                    or not DIGEST.fullmatch(digest)
                ):
                    raise ValueError
                seen.add(path.casefold())
                entries.append(Entry(path, size, digest))
            if not any(row.path == "SKILL.md" and row.bytes for row in entries):
                raise ValueError
            skills[name] = tuple(sorted(entries))
        if len(set(map(str.casefold, skills))) != len(skills) or raw != encode(
            version, skills
        ):
            raise ValueError
        return Manifest(version, MappingProxyType(skills), release_id)
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        HarnessError,
    ):
        raise HarnessError("skill_manifest_invalid") from None


def load(root: Path, pin: str) -> Manifest:
    if not DIGEST.fullmatch(pin):
        raise HarnessError("skill_manifest_pin")
    try:
        return decode(tree.read(root / "skills/manifest.json"), pin)
    except OSError:
        raise HarnessError("skill_manifest_missing") from None


class Seal:
    """Which file the manifest of a tree is that was proven in full.

    Each transaction checks its own skill's files by digest against that proof.
    This adds only that the manifest was not replaced meanwhile: one look at the
    file before an exchange, whatever the number of skills in the release.
    """

    def __init__(self, root: Path) -> None:
        self.skills = root / "skills"
        self.first = self._look()

    def _look(self) -> tuple[int, ...]:
        """In a folder reached without a link."""
        with tree.directory(self.skills, owned=True) as fd:
            return tree.key(os.stat("manifest.json", dir_fd=fd, follow_symlinks=False))

    def still(self) -> None:
        try:
            same = self._look() == self.first
        except OSError, HarnessError:
            same = False
        if not same:
            raise HarnessError("skill_source_changed")


def _manifest_temp(name: str, info: os.stat_result) -> bool:
    return bool(
        re.fullmatch(r"\.manifest\.json\.[0-9a-f]{16}\.tmp", name)
        and stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
    )


@contextmanager
def updating(root: Path) -> Generator[None]:
    """Alone with every other writer. The folder itself is the lock, so no file comes into `skills/`."""
    with tree.directory(root / "skills") as parent:
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HarnessError("skill_tree_changed") from None
        for name, info in tree.children(parent, checkout=True):
            if _manifest_temp(name, info):
                fs.SafeDir(root / "skills", parent).remove_file(name, info)
        yield


def skill_name(name: str) -> str:
    if (
        name == "synced"
        or len(name) > 64
        or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
    ):
        raise HarnessError("skill_name_invalid")
    return name


def contents(root: Path, *, checkout: bool) -> dict[str, int]:
    with tree.directory(root / "skills") as parent:
        return dict(
            sorted(
                (name, info.st_mode)
                for name, info in tree.children(parent, checkout=checkout)
                if name != "manifest.json"
                and not (checkout and _manifest_temp(name, info))
            )
        )


def folder_name(name: str, mode: int) -> str:
    if name.casefold() == ".git":
        raise HarnessError("skill_nested_git")
    if stat.S_ISREG(mode):
        raise HarnessError("skill_loose_file")
    return skill_name(name)


def folders(root: Path, *, checkout: bool = False) -> tuple[str, ...]:
    return tuple(
        folder_name(name, mode)
        for name, mode in contents(root, checkout=checkout).items()
    )


def entries(
    folder: Path,
    *,
    nested_git: list[str] | None = None,
    folders: set[str] | None = None,
) -> tuple[Entry, ...]:
    return tuple(
        Entry(rel, info.st_size, tree.read(folder / rel, info, digest=True).hex())
        for rel, info in tree.inventory(
            folder, checkout=True, nested_git=nested_git, folders=folders
        ).items()
    )


def build_manifest(release_root: Path, *, harness_version: str) -> bytes:
    """Return canonical bytes. This operation never updates an approved manifest."""
    try:
        skills = {
            name: entries(release_root / "skills" / name)
            for name in folders(release_root, checkout=True)
        }
        raw = encode(harness_version, skills)
        decode(raw)
        return raw
    except OSError:
        raise HarnessError("skill_tree_unreadable") from None
