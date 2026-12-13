"""Pin committed inputs and compare actual files without running a checkout."""

import hashlib
import os
import stat
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from harness_core.errors import HarnessError
from harness_core.leak.builtins import path_classes
from harness_core.leak.repository import Repository, export, git, oid
from harness_core.project import checkout_crlf, local_git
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
    declared: tuple[str, ...] = ()
    distribution: str | None = None
    related: str | None = field(default=None, repr=False)


def _rev(repo: Repository, value: str) -> str:
    return oid(repo.run("rev-parse", "--verify", value).decode("ascii").strip())


def _path(raw: bytes) -> str:
    name = os.fsdecode(raw)
    if not tree.valid_path(name) or ".git" in name.casefold().split("/"):
        raise HarnessError("check_path")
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
        if mode == "120000":
            raise HarnessError("check_link")
        if mode == "160000":
            raise HarnessError("check_submodule")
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
    return local_git(repo, "ls-files", "-z", "--stage"), local_git(
        repo, "ls-files", "-z", "--others", "--exclude-standard"
    )


def _line_endings(
    repo: Repository,
    root: Path,
    commit: str,
    files: dict[str, Entry],
    different: set[str],
) -> bool:
    if not different:
        return True
    eligible = checkout_crlf(repo, commit, tuple(sorted(different)))
    if eligible != frozenset(different):
        return False
    for name in eligible:
        raw = tree.read(root / name)
        if b"\r\n" not in raw or b"\0" in raw:
            return False
        normalized = raw.replace(b"\r\n", b"\n")
        if b"\r" in normalized or normalized.count(b"\n") != raw.count(b"\r\n"):
            return False
        h = hashlib.new(_algorithm(commit), f"blob {len(normalized)}\0".encode())
        h.update(normalized)
        if h.hexdigest() != files[name][1]:
            return False
    return True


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
    different: set[str] = set()
    generations: dict[Path, tuple[int, ...] | None] = {}
    for name in sorted(names):
        if name not in files and path_classes(name):
            # The index and untracked path list already bind this name. Do not
            # open an untracked private file or skip the other comparisons.
            changed = True
            h.update(b"private-presence\0")
            continue
        path = repo.root / name
        try:
            actual, key = _blob(path, _algorithm(commit), exported=False)
            generations[path] = key
            if name not in files or files[name][0] != actual[0]:
                changed = True
            elif files[name] != actual:
                different.add(name)
            h.update((" ".join(actual) + "\0").encode())
        except FileNotFoundError:
            changed = True
            generations[path] = None
            h.update(b"absent\0")
    changed |= not _line_endings(repo, repo.root, commit, files, different)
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
    declared, distribution = _declared_roots(repo, files)
    related = repo.common.parent if repo.common.name == ".git" else repo.root
    return Snapshot(
        commit,
        root,
        digest,
        files,
        working,
        dirty,
        declared,
        distribution,
        str(related) if related != repo.root else None,
    )


@dataclass
class Changes:
    created: int = 0


def _declared_roots(
    repo: Repository, files: dict[str, Entry]
) -> tuple[tuple[str, ...], str | None]:
    """Only plain root declarations in the pinned project metadata."""
    if "pyproject.toml" not in files:
        return (), None
    raw = repo.run("cat-file", "blob", files["pyproject.toml"][1])
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
        tool: Any = doc.get("tool", {})
        name = doc.get("project", {}).get("name") or tool.get("poetry", {}).get("name")
        setup = tool.get("setuptools", {})
        locations: list[Any] = [
            setup.get("package-dir", {}).get(""),
            tool.get("uv", {}).get("build-backend", {}).get("module-root"),
        ]
        packages = setup.get("packages", {})
        if type(packages) is dict:
            locations.extend(
                cast(dict[str, Any], packages).get("find", {}).get("where", [])
            )
        for spec in tool.get("poetry", {}).get("packages", []):
            locations.append(spec.get("from"))
        for path in (
            tool.get("hatch", {})
            .get("build", {})
            .get("targets", {})
            .get("wheel", {})
            .get("packages", [])
        ):
            if isinstance(path, str):
                locations.append(str(Path(path).parent))
    except ValueError, TypeError, AttributeError:
        return (), None
    return tuple(
        sorted(
            {
                s.strip("/")
                for s in locations
                if type(s) is str
                and not s.startswith("/")
                and tree.valid_path(s.rstrip("/"))
            }
        )
    ), name if type(name) is str else None


@dataclass(frozen=True)
class SourceRoots:
    """Candidates are places to look for evidence, never automatic path additions."""

    candidates: tuple[str, ...] = ()
    explicit: tuple[str, ...] = ()
    distribution: str | None = None
    related: str | None = field(default=None, repr=False)


def source_roots(pinned: Snapshot, extra: tuple[str, ...] = ()) -> SourceRoots:
    """Find Python folders to inspect. The project interpreter decides what resolves."""
    roots: set[str] = set()
    supplied = set(extra)
    if len(supplied) != len(extra) or any(not tree.valid_path(s) for s in supplied):
        raise HarnessError("check_source")
    candidates = supplied.union(pinned.declared)
    for name in pinned.files:
        parts = name.split("/")
        if not name.endswith(".py"):
            continue
        if candidates:
            roots.update(str(p) for p in Path(name).parents if str(p) in candidates)
        if parts[0] in ("src", "lib") and len(parts) > 1:
            roots.add(parts[0])
        elif len(parts) > 3 and parts[0] == "packages" and parts[2] == "src":
            roots.add("/".join(parts[:3]))
    if not supplied <= roots:
        raise HarnessError("check_source")
    return SourceRoots(tuple(sorted(roots)), extra, pinned.distribution, pinned.related)


def _created(root: Path, pinned: Snapshot, names: set[str]) -> int:
    if not names:
        return 0
    ignores = [name for name in pinned.files if Path(name).name == ".gitignore"]
    if not ignores:
        return len(names)
    # Use Git's own matching on just the checked rules. The live excludes,
    # user settings and any newly generated ignore file have no vote.
    with TemporaryDirectory() as temp:
        rules = Path(temp).resolve()
        env = {
            "HOME": str(rules),
            "PATH": os.environ.get("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        git(rules, "init", "-q", "--template=", env=env)
        for name in ignores:
            dest = rules / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tree.read(root / name))
        data = b"".join(os.fsencode(name) + b"\0" for name in names)
        ignored = git(
            rules,
            "check-ignore",
            "--no-index",
            "-z",
            "--stdin",
            data=data,
            missing=True,
            env=env,
        )
        return len(names) - ignored.count(b"\0")


def _after(root: Path) -> dict[str, os.stat_result]:
    """Inventory newly made names without following a generated link."""
    entries: dict[str, os.stat_result] = {}

    def failed(error: OSError) -> None:
        raise error

    for directory, folders, names, fd in os.fwalk(
        root, onerror=failed, follow_symlinks=False
    ):
        for name in (*folders, *names):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                entries[(Path(directory) / name).relative_to(root).as_posix()] = info
    return entries


def compare(
    repo: Repository, root: Path, pinned: Snapshot, changes: Changes | None = None
) -> dict[str, tuple[int, ...]]:
    try:
        scan = tree.inventory if changes is None else _after
        entries = scan(root)
        if not pinned.files.keys() <= entries.keys() or (
            changes is None and entries.keys() != pinned.files.keys()
        ):
            raise HarnessError("check_changed")
        different: set[str] = set()
        for name, expected in pinned.files.items():
            value, stamp = _blob(root / name, _algorithm(pinned.commit), exported=True)
            if expected[0] != value[0] or stamp != tree.key(entries[name]):
                raise HarnessError("check_changed")
            if expected != value:
                different.add(name)
        if not _line_endings(repo, root, pinned.commit, pinned.files, different):
            raise HarnessError("check_changed")
        after = scan(root)
        if entries.keys() != after.keys() or any(
            tree.key(after[k]) != tree.key(v) for k, v in entries.items()
        ):
            raise HarnessError("check_changed")
        if changes is not None:
            changes.created = _created(
                root, pinned, set(entries).difference(pinned.files)
            )
        return {k: tree.key(after[k]) for k in pinned.files}
    except (OSError, HarnessError) as exc:
        if isinstance(exc, HarnessError) and exc.code.startswith("check_"):
            raise
        raise HarnessError("check_changed") from None


@contextmanager
def export_verified(
    repo: Repository, root: Path, pinned: Snapshot
) -> Generator[Changes]:
    export(repo, pinned.commit, root)
    try:
        before = compare(repo, root, pinned)
    except HarnessError as exc:
        if exc.code == "check_changed":
            raise HarnessError("check_attributes") from None
        raise
    changes = Changes()
    yield changes
    if before != compare(repo, root, pinned, changes):
        raise HarnessError("check_changed")


def checked_files(repo: Repository, commit: str, expected: str) -> tuple[str, ...]:
    digest, files = manifest(repo, commit)
    if digest != expected:
        raise HarnessError("check_changed")
    return tuple(name for name in files if not path_classes(name))
