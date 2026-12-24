"""Git objects: blobs, commits, tags and ref names, read through one ``git cat-file --batch`` process (G.2, G.3).

Blobs: every blob's path is checked (path rules, binary rule) on every run; its content only when the scan cache has
not already recorded it clean under this ruleset (one lookup statement, one record statement, whatever the count).

Commit and tag metadata: message, author and committer (or tagger) name and email, tag name; ref names are given by
the caller. **The configured identity**: an author, committer or tagger name or email that
equals the matching part of ``identity`` (NFC; the name case-sensitive, the email case-insensitive) skips the
deny-list only, since a dev's own name and handle are usually on their own deny-list. Every active built-in class still
applies to it (in ``strict``, a real email is still refused; the vendor noreply addresses pass). Every other field is
checked in full.
"""

import os
import re
import subprocess
import unicodedata
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from types import TracebackType
from typing import Final, Self, final

from . import media
from .archive import ArchiveLimits, read_upto
from .builtins import PRODUCT
from .cache import ScanCache
from .model import BlobRef, Evidence, LeakError, ScanResult
from .rules import Ruleset
from .scan import Scanner, Sink
from .text import SEGMENT_BYTES, Reader, decode

_OBJECT_ID: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PERSON: Final = re.compile(
    rb"(?P<name>.*) <(?P<email>[^<>]*)> (?P<when>-?\d+ [+-]\d{4})"
)
_SKIP_HEADERS: Final = frozenset(
    (b"tree", b"parent", b"object", b"type", b"gpgsig", b"gpgsig-sha256", b"encoding")
)
_WAIT_S: Final = 30.0

type Identity = tuple[str, str]


def _check_ids(ids: Sequence[str]) -> None:
    for oid in ids:
        if not _OBJECT_ID.fullmatch(oid):
            raise LeakError("leak_bad_object_id", rule="G.2")


@final
class _CatFile:
    """One ``git cat-file --batch`` process. Requests go one at a time (write a name, read the whole answer), so the
    pipes can never deadlock. The process is killed if anything goes wrong mid-object."""

    def __init__(self, repo: Path, *, originals: bool = False) -> None:
        try:
            self._proc = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=repo,
                env=(
                    os.environ.copy()
                    | {
                        "GIT_NO_REPLACE_OBJECTS": "1",
                        "GIT_NO_LAZY_FETCH": "1",
                        "GIT_TERMINAL_PROMPT": "0",
                    }
                )
                if originals
                else None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise LeakError(
                "leak_git_failed", rule="G.2", detail={"reason": "spawn"}
            ) from None
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._in = self._proc.stdin
        self._out = self._proc.stdout

    def request(self, oid: str) -> tuple[str, int] | None:
        """Ask for an object: (type, size), or None when the repository does not have it."""
        try:
            self._in.write(os.fsencode(oid) + b"\n")
            self._in.flush()
            header = self._out.readline()
        except OSError:
            raise LeakError(
                "leak_git_failed", rule="G.2", detail={"reason": "pipe"}
            ) from None
        # What was asked for comes back, and a path can have spaces.
        if header.endswith(b" missing\n"):
            return None
        parts = header.split()
        if len(parts) != 3 or not parts[2].isdigit():
            raise LeakError(
                "leak_git_failed", rule="G.2", detail={"reason": "protocol"}
            )
        return parts[1].decode("ascii", "replace"), int(parts[2])

    def body(self, size: int) -> tuple[Reader, Reader]:
        """A reader over the next ``size`` bytes, and a finisher that drains what is left and the closing newline."""
        left = size

        def read(n: int) -> bytes:
            nonlocal left
            if left <= 0:
                return b""
            chunk = self._out.read(min(n, left))
            if not chunk:
                raise LeakError("leak_git_failed", rule="G.2", detail={"reason": "eof"})
            left -= len(chunk)
            return chunk

        def finish(_: int = 0) -> bytes:
            while read(SEGMENT_BYTES):
                pass
            if self._out.read(1) != b"\n":
                raise LeakError(
                    "leak_git_failed", rule="G.2", detail={"reason": "protocol"}
                )
            return b""

        return read, finish

    def whole(self, size: int) -> bytes:
        read, finish = self.body(size)
        data = read_upto(read, size)
        finish(0)
        return data

    def close(self, *, kill: bool) -> None:
        if kill and self._proc.poll() is None:
            self._proc.kill()
        try:
            self._in.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=_WAIT_S)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._out.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close(kill=exc is not None)


def object_batch(repo: Path) -> _CatFile:
    """Share one batch across the new sides and any required old sides."""
    return _CatFile(repo, originals=True)


def _same_name(a: str, b: str) -> bool:
    return unicodedata.normalize("NFC", a) == unicodedata.normalize("NFC", b)


def _same_email(a: str, b: str) -> bool:
    return (
        unicodedata.normalize("NFC", a).casefold()
        == unicodedata.normalize("NFC", b).casefold()
    )


def _person(
    sc: Scanner, sink: Sink, role: str, raw: bytes, identity: Identity | None
) -> None:
    m = _PERSON.fullmatch(raw)
    if m is None:
        sc.field(sink, f"{role}", decode(raw), substring=True)
        return
    name = decode(m.group("name"))
    email = decode(m.group("email"))
    own_name = identity is not None and _same_name(name, identity[0])
    own_email = identity is not None and _same_email(email, identity[1])
    sc.field(sink, f"{role}-name", name, substring=True, denylist=not own_name)
    sc.field(sink, f"{role}-email", email, substring=True, denylist=not own_email)


def scan_identity(
    rs: Ruleset,
    name: str,
    email: str,
    *,
    identity: Identity | None,
    path: str = "identity",
    evidence: Evidence | None = None,
) -> ScanResult:
    """Check an author identity before a commit exists (from a commit hook), with the same identity rule as commit metadata."""
    sc = Scanner(rs, evidence=evidence)
    sink = Sink()
    own_name = identity is not None and _same_name(name, identity[0])
    own_email = identity is not None and _same_email(email, identity[1])
    sc.field(sink, ":name", name, substring=True, denylist=not own_name)
    sc.field(sink, ":email", email, substring=True, denylist=not own_email)
    sc.emit(path, sink)
    return sc.result()


def _metadata(
    sc: Scanner, sink: Sink, raw: bytes, identity: Identity | None, *, tag: bool
) -> None:
    head, _, message = raw.partition(b"\n\n")
    headers: list[tuple[bytes, bytes]] = []
    for line in head.split(b"\n"):
        if line.startswith(b" ") and headers:
            key, value = headers[-1]
            headers[-1] = (key, value + b"\n" + line[1:])
        elif line:
            key, _, value = line.partition(b" ")
            headers.append((key, value))
    for key, value in headers:
        if key in (b"author", b"committer", b"tagger"):
            _person(sc, sink, key.decode("ascii"), value, identity)
        elif tag and key == b"tag":
            sc.field(sink, "name", decode(value), substring=True)
        elif key not in _SKIP_HEADERS:
            sc.field(
                sink, "header", decode(value), substring=True
            )  # mergetag and any other header
    if message:
        sc.field(sink, "message", decode(message), substring=True)


def scan_git(
    rs: Ruleset,
    repo: Path,
    *,
    blobs: Sequence[BlobRef] = (),
    commits: Sequence[str] = (),
    tags: Sequence[str] = (),
    refs: Sequence[str] = (),
    cache: ScanCache | None = None,
    identity: Identity | None = None,
    limits: ArchiveLimits | None = None,
    evidence: Evidence | None = None,
    batch: _CatFile | None = None,
    paths_only: Sequence[str] = (),
) -> ScanResult:
    """Scan git objects in ``repo`` through one ``git cat-file --batch`` process: blob paths and contents, commit and tag
    metadata, and ref names. With a cache: 1 lookup and 1 record statement for any number of blobs."""
    _check_ids([b.sha for b in blobs])
    _check_ids(commits)
    _check_ids(tags)
    sc = Scanner(rs, limits, evidence=evidence)
    for path in paths_only:
        sink = Sink()
        sc.path_name(sink, "", path, substring=True)
        sc.emit(path, sink)
    by_sha: dict[str, list[BlobRef]] = {}
    for ref in blobs:
        sink = Sink()
        sc.path_name(sink, "", ref.path, substring=True)
        sc.emit(ref.path, sink, source=ref.sha)
        by_sha.setdefault(ref.sha, []).append(ref)
    shas = list(by_sha)
    namespace = rs.hash if evidence is None else rs.hash + ".objects3"
    product = evidence is not None and rs.classes == PRODUCT

    def cache_key(ref: BlobRef) -> str:
        # The same bytes saved as a different kind of file need a fresh
        # signature check. Ordinary text still shares one entry per blob.
        if product and media.binary_path(ref.path):
            return ref.sha + ":" + media.suffix(ref.path)
        return ref.sha

    todo = shas
    if cache is not None:
        try:
            keys = [cache_key(ref) for ref in blobs] if product else shas
            missing = cache.unseen(keys, namespace)
            todo = (
                list(dict.fromkeys(k.partition(":")[0] for k in missing))
                if product
                else missing
            )
        except LeakError as exc:
            if evidence is None or exc.code != "leak_cache_unavailable":
                raise
            cache = None
    clean: list[str] = []
    if todo or commits or tags:
        with (
            nullcontext(batch)
            if batch is not None
            else _CatFile(repo, originals=evidence is not None) as cat
        ):
            for sha in todo:
                refs_here = by_sha[sha]
                full = rs.mode == "local" or any(r.changed for r in refs_here)
                content = Sink()
                found = cat.request(sha)
                if found is None:
                    kind = "missing"
                    content.add("", 0, 0, "scan.object_missing")
                elif found[0] != "blob":
                    kind = "not_blob"
                    cat.whole(found[1])
                    content.add("", 0, 0, "scan.unreadable")
                else:
                    read, finish = cat.body(found[1])
                    first = read_upto(read, SEGMENT_BYTES)
                    kind = sc.object_content(content, first, read, substring=full)
                    finish(0)
                for ref in refs_here:
                    sink = Sink()
                    for item in content.items:
                        sink.add(*item)
                    sink.values = content.values
                    sink.whole = content.whole
                    refused = sc.binary_refusal(ref.path, kind, content)
                    if refused:
                        sink.add("", 0, 0, "binary.not_allowed")
                    sc.emit(
                        ref.path,
                        sink,
                        source=sha,
                        binary=kind in ("binary", "archive") or refused,
                    )
                    if cache is not None and full and not content.items and not refused:
                        if kind == "text" or (product and content.media):
                            clean.append(cache_key(ref))
            for oid, is_tag in [(c, False) for c in commits] + [
                (t, True) for t in tags
            ]:
                sink = Sink()
                found = cat.request(oid)
                if found is None:
                    sink.add("", 0, 0, "scan.object_missing")
                else:
                    _metadata(sc, sink, cat.whole(found[1]), identity, tag=is_tag)
                sc.emit(
                    f"{'tag' if is_tag else 'commit'}:{oid[:12]}:",
                    sink,
                    source=oid,
                    commit="" if is_tag else oid[:12],
                )
    for name in refs:
        sink = Sink()
        sc.field(sink, name, name, substring=True)
        sc.emit("ref:", sink)
    if cache is not None and clean:
        try:
            cache.record(list(dict.fromkeys(clean)), namespace)
        except LeakError as exc:
            if evidence is None or exc.code != "leak_cache_unavailable":
                raise
    return sc.result()
