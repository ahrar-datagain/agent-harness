"""Filesystem and index operations shared by the standalone memory tools."""

import ctypes
import fcntl
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote

INDEX = "merged-index.md"
PRIMARY = "MEMORY.md"
POINTER = "- [More notes merged from other machines](merged-index.md)\n"
LINK = re.compile(r"\]\(<?([^)>\n]+?\.md)>?\)")
LIMIT_LINES, LIMIT_BYTES = 200, 25_000


def component(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise ValueError("use a simple project key or machine name")
    return value


def directory(path: Path, *, create: bool = False) -> Path:
    path = path.expanduser().absolute()
    if path.resolve() != path or path.is_symlink():
        raise ValueError(
            "expected a direct directory without links or parent traversal"
        )
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError(f"missing directory {path}")
    return path


def regular(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError(f"expected a regular file at {path}")
    return True


@contextmanager
def lock(folder: Path):
    # The lock is machine-local. Syncthing resolves simultaneous remote edits.
    directory(folder, create=True)
    with os.fdopen(
        os.open(folder / ".memory.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600),
        "r+",
    ) as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def notes(root: Path):
    # Do not silently skip inaccessible directories or follow a link outside memory.
    def fail(error: OSError) -> None:
        raise error

    for folder, dirs, names in os.walk(directory(root), onerror=fail):
        for name in dirs:
            if (Path(folder) / name).is_symlink():
                raise ValueError("linked directories cannot be synchronized")
        for name in names:
            if (
                name == ".DS_Store"
                or name.startswith("._")
                or name.endswith((".swp", ".tmp"))
            ):
                continue
            path = Path(folder) / name
            if regular(path):
                yield path.relative_to(root).as_posix(), path


def revision(path: Path):
    return digest(path) if regular(path) else None


def exchange(a: Path, b: Path) -> None:
    # Same exchange operation as harness_core.skills.swap. These standalone
    # scripts also run on hosts without the Harness package.
    name = "renameat2" if sys.platform == "linux" else "renameatx_np"
    rename = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if rename is None:
        raise OSError("atomic exchange unavailable on this host")
    fd = os.open(a.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if rename(fd, os.fsencode(a.name), fd, os.fsencode(b.name), 2):
            raise OSError(ctypes.get_errno(), "cannot exchange files")
    finally:
        os.close(fd)


def publish(temp: Path, path: Path, expected: str | None) -> None:
    """Never discard a concurrent save, even one racing the last comparison."""
    if revision(path) != expected:
        raise ValueError(f"{path} changed, retry")
    if expected is None:
        os.link(temp, path, follow_symlinks=False)
        return
    candidate = temp.lstat()
    exchange(temp, path)
    # The displaced file is authoritative. Detect a save after the last check.
    try:
        if revision(temp) == expected:
            return
        exchange(temp, path)
        if not os.path.samestat(candidate, temp.lstat()):
            raise ValueError("the destination changed again")
    except BaseException:
        # Keep both versions even if a second concurrent edit prevented rollback.
        raise RuntimeError(f"review {path} and the preserved copy {temp}") from None
    raise ValueError(
        f"{path} changed during publication, review the newer copy and retry"
    )


_AUTO = object()


def write(path: Path, source: str | bytes | Path, *, expected=_AUTO) -> None:
    """Publish a complete file and keep the time of a copied note."""
    directory(path.parent, create=True)
    if expected is _AUTO:
        expected = revision(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as target:
            if isinstance(source, Path):
                with os.fdopen(
                    os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb"
                ) as src:
                    before = os.fstat(src.fileno())
                    shutil.copyfileobj(src, target)
                    after = os.fstat(src.fileno())
                    if (before.st_mtime_ns, before.st_size) != (
                        after.st_mtime_ns,
                        after.st_size,
                    ):
                        raise ValueError("a note changed during the copy, retry")
                target.flush()
                os.utime(temp, ns=(before.st_atime_ns, before.st_mtime_ns))
            else:
                target.write(source.encode() if isinstance(source, str) else source)
        publish(Path(temp), path, expected)
    except RuntimeError:
        raise
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    Path(temp).unlink(missing_ok=True)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def preserve(path: Path, source: Path) -> None:
    """Keep earlier backups even after another setup or name collision."""
    if regular(path):
        value = digest(source)
        if digest(path) == value:
            return
        path = path.parent / (path.name + "." + value)
        if regular(path):
            if digest(path) != value:
                raise ValueError("backup destination contains different content")
            return
    write(path, source)


def links(text: str) -> set[str]:
    return {unquote(name) for name in LINK.findall(text)}


def description(path: Path, rel: str) -> str:
    with path.open(errors="replace") as stream:
        text = stream.read(1500)
    name = re.search(r"^name:[ \t]*(.+)$", text, re.M)
    desc = re.search(r"^description:[ \t]*(.+)$", text, re.M)
    title = name.group(1).strip().strip('"') if name else path.stem
    title = title.replace("[", r"\[").replace("]", r"\]").replace("\n", " ")
    details = " — " + desc.group(1).strip().strip('"') if desc else ""
    return f"- [{title}]({quote(rel)}){details}"


def index_notes(
    root: Path, candidates: set[str], hints: dict[str, str] | None = None
) -> int:
    index, memory = root / INDEX, root / PRIMARY
    before_index, before_memory = revision(index), revision(memory)
    prior = index.read_text() if before_index else ""
    text = memory.read_text() if before_memory else ""
    missing = candidates - links(prior) - links(text) - {INDEX, PRIMARY}
    rows = []
    for rel in sorted(missing):
        if not rel.endswith(".md") or not regular(root / rel):
            continue
        hint = hints.get(rel) if hints else None
        rows.append(
            hint if hint and hint.startswith("- ") else description(root / rel, rel)
        )
    if rows:
        prior = (prior or "# Notes merged from other machines").rstrip("\n")
        write(index, prior + "\n\n" + "\n".join(rows) + "\n", expected=before_index)
    # Also repair a previous interruption between publishing the index and its pointer.
    if rows or prior:
        lines = text.splitlines(keepends=True)
        if INDEX not in links(
            "".join(lines[:LIMIT_LINES]).encode()[:LIMIT_BYTES].decode(errors="ignore")
        ):
            first = (lines[0].rstrip("\r\n") + "\n") if lines else ""
            if len((first + POINTER).encode()) > LIMIT_BYTES:
                first = ""
            write(
                memory,
                first + POINTER + "".join(lines[1:] if first else lines),
                expected=before_memory,
            )
    return len(rows)
