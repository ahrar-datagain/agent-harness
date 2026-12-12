"""Pin committed inputs and compare actual files without running a checkout."""

import hashlib
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from harness_core.errors import HarnessError
from harness_core.leak.builtins import path_classes
from harness_core.leak.repository import Repository, export, oid
from harness_core.skills import tree

type Entry = tuple[str, str]  # Git mode and object ID


@dataclass(frozen=True)
class Snapshot:
    commit: str
    tree: str
    manifest: str
    files: dict[str, Entry]
    working: str | None
    dirty: bool | None


def _rev(repo: Repository, value: str) -> str:
    return oid(repo.run("rev-parse", "--verify", value).decode("ascii").strip())


def _path(raw: bytes) -> str:
    name = os.fsdecode(raw)
    if not tree.valid_path(name) or ".git" in name.casefold().split("/"):
        raise HarnessError("check_path")
    # Check names before opening anything, including a new, untracked file.
    if path_classes(name):
        raise HarnessError("project_private")
    return name


def manifest(repo: Repository, commit: str) -> tuple[str, dict[str, Entry]]:
    data = repo.run("ls-tree", "-rz", "--full-tree", oid(commit))
    files: dict[str, Entry] = {}
    seen: set[str] = set()
    for row in data.split(b"\0"):
        if not row:
            continue
        header, raw = row.split(b"\t", 1)
        mode, kind, value = header.decode("ascii").split()
        name = _path(raw)
        if (
            kind != "blob"
            or mode not in {"100644", "100755"}
            or name.casefold() in seen
        ):
            raise HarnessError("check_export")
        seen.add(name.casefold())
        files[name] = (mode, oid(value))
    if not data.endswith(b"\0") or not files:
        raise HarnessError("check_export")
    return hashlib.sha256(data).hexdigest(), files


def _blob(
    path: Path, algorithm: str, *, exported: bool
) -> tuple[Entry, tuple[int, ...]]:
    with tree.directory(path.parent) as parent:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or exported and info.st_nlink != 1:
                raise HarnessError("check_file")
            before = tree.key(info)
            h = hashlib.new(algorithm, f"blob {info.st_size}\0".encode())
            first = stream.read(1024)
            if exported and first.startswith(
                b"version https://git-lfs.github.com/spec/v1"
            ):
                raise HarnessError("check_pointer")
            h.update(first)
            while chunk := stream.read(1024 * 1024):
                h.update(chunk)
            if before != tree.key(os.fstat(fd)) or before != tree.key(
                os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            ):
                raise HarnessError("check_race")
    return (
        "100755" if info.st_mode & stat.S_IXUSR else "100644",
        h.hexdigest(),
    ), before


def _algorithm(commit: str) -> str:
    return "sha1" if len(commit) == 40 else "sha256"


def _index(repo: Repository) -> tuple[bytes, bytes]:
    args = ("--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "-z")
    return repo.run(*args, "--stage"), repo.run(*args, "--others", "--exclude-standard")


def _working(
    repo: Repository, commit: str, files: dict[str, Entry]
) -> tuple[str, bool]:
    index, others = _index(repo)
    staged: dict[str, Entry] = {}
    for row in index.split(b"\0"):
        if not row:
            continue
        header, raw = row.split(b"\t", 1)
        mode, value, stage = header.decode("ascii").split()
        if stage != "0":
            raise HarnessError("check_unmerged")
        staged[_path(raw)] = (mode, oid(value))
    names = (
        set(files) | set(staged) | {_path(raw) for raw in others.split(b"\0") if raw}
    )
    changed = staged != files or bool(others)
    h = hashlib.sha256(index + b"\0" + others)
    generations: dict[Path, tuple[int, ...] | None] = {}
    for name in sorted(names):
        path = repo.root / name
        try:
            actual, key = _blob(path, _algorithm(commit), exported=False)
            generations[path] = key
            changed |= files.get(name) != actual
            h.update((" ".join(actual) + "\0").encode())
        except FileNotFoundError:
            changed = True
            generations[path] = None
            h.update(b"absent\0")
    for path, generation in generations.items():
        try:
            with tree.directory(path.parent) as parent:
                latest = tree.key(
                    os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                )
        except FileNotFoundError:
            latest = None
        if latest != generation:
            raise HarnessError("check_race")
    if _index(repo) != (index, others) or _rev(repo, "HEAD^{commit}") != commit:
        raise HarnessError("check_race")
    return h.hexdigest(), changed


def snapshot(repo: Repository) -> Snapshot:
    commit = _rev(repo, "HEAD^{commit}")
    root = _rev(repo, commit + "^{tree}")
    digest, files = manifest(repo, commit)
    try:
        working, dirty = _working(repo, commit, files)
    except OSError, ValueError, HarnessError:
        # A concurrent workspace can be unknown even for a verifiable commit.
        working, dirty = None, None
    return Snapshot(commit, root, digest, files, working, dirty)


def compare(root: Path, pinned: Snapshot) -> dict[str, tuple[int, ...]]:
    try:
        entries = tree.inventory(root)
        if entries.keys() != pinned.files.keys():
            raise HarnessError("check_changed")
        for name, expected in pinned.files.items():
            value, stamp = _blob(root / name, _algorithm(pinned.commit), exported=True)
            if expected != value or stamp != tree.key(entries[name]):
                raise HarnessError("check_changed")
        after = tree.inventory(root)
        if entries.keys() != after.keys() or any(
            tree.key(after[k]) != tree.key(v) for k, v in entries.items()
        ):
            raise HarnessError("check_changed")
        return {k: tree.key(v) for k, v in after.items()}
    except (OSError, HarnessError) as exc:
        if isinstance(exc, HarnessError) and exc.code.startswith("check_"):
            raise
        raise HarnessError("check_changed") from None


@contextmanager
def export_verified(repo: Repository, root: Path, pinned: Snapshot) -> Generator[None]:
    export(repo, pinned.commit, root)
    before = compare(root, pinned)
    yield
    if before != compare(root, pinned):
        raise HarnessError("check_changed")


def checked_files(repo: Repository, commit: str, expected: str) -> tuple[str, ...]:
    digest, files = manifest(repo, commit)
    if digest != expected:
        raise HarnessError("check_changed")
    return tuple(files)
