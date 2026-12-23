"""A rebuildable cache over one store's notes: what changed in the folder, and which notes answer a question.

The Markdown files are the record. This file can be deleted at any time and the next question rebuilds it. A credential
line (`notes.read`) is never in it.

A cache belongs to the code that made it. Its name is made from the files that decide what is in it, the credential rule
among them, and from the size limit for a note. Where one of them is another one, there is another file, built from the
notes. So no answer ever comes from what an older rule let through, also while a new cache is being built.

An answer is what was read. A note is given only after its file was read once more and is byte for byte the one that the
cache read. What could not be looked at makes an answer incomplete, and it says so (`Freshness.complete`).

Cost. An unchanged folder costs one ``stat`` per directory, no listing, and one read for each note that is given.
Claude's own tools replace a file by rename, which changes its directory's time. A writer that appends in place is caught
once ``refresh_seconds`` has passed, or with ``force``. A changed folder costs one directory pass and one read per
changed file. Statements never grow with the number of notes, only with the number of changed notes (one set per
`CHUNK_NOTES`). A word found in more than one note in `COMMON_SHARE` is left out of the match, because ranking visits
every note that holds it.
"""

import functools
import json
import os
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Self, cast

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError
from harness_core.memory import folders, notes, stores

_CORE: Final = Path(__file__).resolve().parent.parent
_MADE_BY: Final = (
    _CORE / "memory/index.py",
    _CORE / "memory/notes.py",
    _CORE / "credential_text.py",
    *sorted((_CORE / "leak").glob("*.py")),
)
"""The files that decide what is in a cache. A change in one of them starts another cache."""
MIN_SQLITE: Final = (3, 43, 0)
"""The first SQLite whose FTS5 can delete from a contentless table, which is how a changed note is replaced."""
_NAME: Final = re.compile(r"(notes-[0-9a-f]{16}\.sqlite3)(-wal|-shm)?")
_OLD_S: Final = 86_400
"""A cache of another version of the code goes when nobody has written to it for this long."""
KEPT: Final = f"{folders.AREA}/kept"
"""Where the index files are that somebody kept by hand until a generated map took their place. They are searched too, and
an answer says so in a line of its own, never in the place of a note."""
RARE_TERMS: Final = 8
"""At most this many words are matched: the rarest ones. The rest are reported as left out."""
COMMON_SHARE: Final = 8
COMMON_FLOOR: Final = 50
"""A word is common when more than max(COMMON_FLOOR, notes / COMMON_SHARE) notes hold it."""
CHUNK_NOTES: Final = 400
CHUNK_BYTES: Final = 4 << 20
BUSY_SECONDS = 5.0
"""How long to wait for another process that is updating the cache before answering from its last look."""
RACY_NS: Final = 2_000_000_000
"""A directory changed this recently may change again without its time moving, so it is looked at again."""
_NS: Final = 1_000_000_000
_COLUMNS: Final = ("name", "description", "heading", "body")
_TOPIC: Final = "{name description heading}"

_DDL: Final = """
PRAGMA journal_mode=WAL;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS note(
  id INTEGER PRIMARY KEY,
  rel TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  sha TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  ctime_ns INTEGER NOT NULL,
  inode INTEGER NOT NULL,
  written INTEGER NOT NULL,
  type TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  heading TEXT NOT NULL,
  body_indexed INTEGER NOT NULL,
  links INTEGER NOT NULL,
  labelled INTEGER NOT NULL,
  standing INTEGER NOT NULL,
  cites_total INTEGER NOT NULL,
  hidden INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS note_recent ON note(kind, written DESC);
CREATE TABLE IF NOT EXISTS cite(
  path TEXT NOT NULL, base TEXT NOT NULL, note_id INTEGER NOT NULL, PRIMARY KEY(path, note_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS cite_base ON cite(base, note_id);
CREATE INDEX IF NOT EXISTS cite_note ON cite(note_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  name, description, heading, body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS vocab USING fts5vocab(fts, 'row');
PRAGMA user_version=1;
COMMIT;
"""
_STORED: Final = (
    "rel", "kind", "sha", "size", "mtime_ns", "ctime_ns", "inode", "written", "type", "name", "description", "heading",
    "body_indexed", "links", "labelled", "standing", "cites_total", "hidden",
)  # fmt: skip

_NOTE: Final = (
    "n.id, n.rel, n.sha, n.type, n.name, n.description, n.written, n.size, n.body_indexed, n.cites_total, "
    "n.hidden"
)
_FILTER: Final = (
    "n.kind = :kind AND (:type = '' OR n.type = :type) "
    "AND (n.id IN (SELECT id FROM temp.retired)) = :retired"
)
_MATCH: Final = f"""
SELECT {_NOTE} FROM fts JOIN note n ON n.id = fts.rowid
WHERE fts MATCH :match AND {_FILTER}
ORDER BY bm25(fts, 8.0, 4.0, 2.0, 1.0), n.written DESC LIMIT :limit"""
_PATH: Final = f"""
SELECT {_NOTE},
  max(CASE WHEN c.path = :path THEN 2
           WHEN substr(:path, -length(c.path) - 1) = '/' || c.path
             OR substr(c.path, -length(:path) - 1) = '/' || :path THEN 1 ELSE 0 END) AS closeness,
  min(c.path)
FROM cite c JOIN note n ON n.id = c.note_id
WHERE c.base = :base AND {_FILTER}
GROUP BY n.id ORDER BY closeness DESC, n.written DESC LIMIT :limit"""
_NEWEST: Final = (
    f"SELECT {_NOTE} FROM note n WHERE {_FILTER} ORDER BY n.written DESC LIMIT :limit"
)
_FIELDS: Final = " UNION ALL ".join(
    f"SELECT rowid, '{column}' FROM fts WHERE fts MATCH :{column} AND rowid IN (SELECT value FROM json_each(:ids))"
    for column in _COLUMNS
)
_CITES: Final = "SELECT note_id, path FROM cite WHERE note_id IN (SELECT value FROM json_each(:ids)) ORDER BY note_id, path"
_COMMON: Final = (
    "SELECT term, doc FROM vocab WHERE term IN (SELECT value FROM json_each(:terms))"
)
_MARK: Final = """
INSERT OR IGNORE INTO temp.retired
SELECT n.id FROM json_each(:retired) e CROSS JOIN note n ON n.rel = e.value ->> 0
WHERE n.sha = e.value ->> 1 AND n.kind = 'note'"""
"""CROSS JOIN keeps the order: one look at the index for each entry of the list, never every note against every entry."""
_LEFT: Final = "n.kind = 'note' AND n.id NOT IN (SELECT id FROM temp.retired)"


@dataclass(frozen=True)
class Freshness:
    swept: bool
    """A full look at the folder happened in this call."""
    checked_at: int
    live: int
    """Notes in the folder, the retired ones too."""
    changed: int
    removed: int
    unopened: int
    """Credential-looking names: never opened."""
    linked: int
    """Links inside the folder: never followed."""
    in_flight: int
    """Changed while being read. Left out, and read at the next look."""
    unreadable: int
    """Files and folders this user may not open. Left out, and tried again at the next look."""
    oversize: int
    """Body over the size limit: found by name and description only."""
    other: int
    """Files that are not Markdown."""
    busy: bool = False
    """Another process was updating the cache, so this comes from its last finished look."""

    @property
    def never_looked(self) -> bool:
        """That other process is reading the notes for the first time, so there is no answer yet."""
        return self.busy and not self.checked_at

    @property
    def complete(self) -> bool:
        """Every note was looked at. Without it nobody can say that something is in none of them."""
        return not (self.busy or self.in_flight or self.unreadable)


@dataclass(frozen=True)
class Question:
    words: tuple[str, ...] = ()
    path: str = ""
    topic: tuple[str, ...] = ()
    """Words that match only a note's name, description and heading."""
    type: str = ""
    limit: int = 5
    retired: bool = False
    """Ask the retired notes instead of the current ones."""


@dataclass(frozen=True)
class Hit:
    id: int
    rel: str
    sha: str
    """What was read of the file."""
    type: str
    name: str
    description: str
    written: int
    size: int
    body_indexed: bool
    cites_total: int
    hidden: int
    """Lines of the note left out of the cache because they match a credential pattern."""
    why: tuple[str, ...]
    cites: tuple[str, ...] = ()


@dataclass(frozen=True)
class Answer:
    hits: tuple[Hit, ...] = ()
    more: bool = False
    used: tuple[str, ...] = ()
    """Words the match ran on."""
    common: tuple[str, ...] = ()
    """Left out: in too many notes to tell them apart."""
    extra: tuple[str, ...] = ()
    """Left out: beyond the `RARE_TERMS` rarest."""
    absent: tuple[str, ...] = ()
    """In no note at all."""
    newest: bool = False
    """Every word was common, so these are simply the newest notes."""
    others: bool = False
    """Nothing was found, and it would have been among the notes that were not asked: the retired ones."""
    withheld: int = 0
    """Matching notes that were not given because the caller's test did not pass them."""
    unread: int = 0
    """Matching notes that were not given because their file is no longer what was read, also at a second look."""


class Busy(HarnessError):
    """Another process holds the cache, and what its last look saw is not enough here. Ask again in a few seconds."""

    def __init__(self) -> None:
        super().__init__("memory_cache_busy")


@functools.cache
def _made_by() -> bytes:
    """One digest of the code that decides what is in a cache."""
    return b"".join(
        bytes.fromhex(folders.sha256(file.read_bytes())) for file in _MADE_BY
    )


def filename(max_note_bytes: int) -> str:
    made = folders.sha256(_made_by() + str(max_note_bytes).encode())
    return f"notes-{made[:16]}.sqlite3"


def _quoted(terms: Sequence[str]) -> str:
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


class Index:
    """One store's cache. Use as a context manager. `ask` answers a question. `look` brings it up to the folder first."""

    def __init__(
        self,
        config: paths.HarnessPaths,
        store: stores.Store,
        *,
        retired: Collection[tuple[str, str]] = (),
        clock: Clock = SYSTEM,
    ) -> None:
        """``retired``: the notes that do not count as current, each by its path and the digest of what it said then."""
        self.store = store
        self._state = stores.state_dir(config, store)
        self.path = self._state / filename(store.rules.max_note_bytes)
        self.statements = 0
        """Statements this object has run: what the cost tests count."""
        self.rebuilt = False
        """The cache file could not be read and was started again from the notes."""
        self._retired = retired
        self._clock = clock
        self._live = 0
        self._db: sqlite3.Connection

    def __enter__(self) -> Self:
        try:
            self._db = self._open()
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                raise  # busy or unwritable is not damage: never discard a cache another process is using
            _forget(self.path)
            self.rebuilt = True
            self._db = self._open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def _open(self) -> sqlite3.Connection:
        try:
            os.close(
                os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    files.FILE_MODE,
                )
            )
        except FileExistsError:
            pass
        db = sqlite3.connect(self.path, isolation_level=None, timeout=BUSY_SECONDS)
        try:
            fts5 = db.execute(
                "SELECT sqlite_compileoption_used('ENABLE_FTS5')"
            ).fetchone()
            if sqlite3.sqlite_version_info < MIN_SQLITE or not fts5[0]:
                # Said by name, not left to fail later as a damaged cache.
                raise HarnessError(
                    "memory_search_unsupported",
                    detail={"sqlite": sqlite3.sqlite_version},
                )
            # A cache: the notes rebuild it, so it does not need a disk sync at every commit.
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA temp_store=MEMORY")
            if not db.execute("PRAGMA user_version").fetchone()[0]:
                try:
                    db.executescript(_DDL)
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                        raise
                    # Another process makes it at this moment. Once it has, there is nothing left to do here.
                    if not db.execute("PRAGMA user_version").fetchone()[0]:
                        raise Busy from None
            db.execute("CREATE TEMP TABLE retired(id INTEGER PRIMARY KEY)")
        except BaseException:
            db.close()
            raise
        return db

    def _run(
        self, sql: str, params: Sequence[object] | Mapping[str, object] = ()
    ) -> list[tuple[Any, ...]]:
        self.statements += 1
        return self._db.execute(sql, params).fetchall()

    # --- what changed ---------------------------------------------------------------------------------------------

    def refresh(self, *, force: bool = False, again: Collection[str] = ()) -> Freshness:
        """Bring the cache up to the folder. Unchanged and recently checked: one statement and no listing. ``again``
        names files to read whatever their times say."""
        now = self._clock.now_ns()
        meta = self._meta()
        if not (force or again) and self._unchanged(meta, now):
            return self._freshness(meta, swept=False)
        try:
            self._run("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            # Another process is in the middle of a look (a first build can take a while). Its last finished look is
            # still a consistent answer. It is said that it may not be the newest.
            return replace(self._freshness(meta, swept=False), busy=True)
        try:
            # What another process read while this one waited is in the cache by now, and is not read again.
            result = self._sweep(now, again)
            self._run("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._run("ROLLBACK")
            raise
        return result

    def look(self) -> Freshness:
        """A full look, for a command that acts on what is there now. Refused while another process holds the cache:
        what its last look saw is good enough for an answer and not for a change."""
        fresh = self.refresh(force=True)
        if fresh.busy:
            raise Busy
        self._mark()
        return fresh

    def _meta(self) -> dict[str, str]:
        return dict(
            cast(list[tuple[str, str]], self._run("SELECT key, value FROM meta"))
        )

    def _unchanged(self, meta: Mapping[str, str], now: int) -> bool:
        seen = cast(dict[str, list[int]], json.loads(meta.get("dirs", "{}")))
        age = now // _NS - int(meta.get("checked_at", "0"))
        # A clock that was set back makes no look last longer.
        if not seen or not 0 <= age < self.store.rules.refresh_seconds:
            return False
        try:
            for rel, (at, inode) in seen.items():
                info = os.lstat(self.store.folder / rel)
                if not at or (info.st_mtime_ns, info.st_ino) != (at, inode):
                    return False
        except OSError:
            return False
        return True

    def _freshness(
        self,
        meta: Mapping[str, str],
        *,
        swept: bool,
        changed: int = 0,
        removed: int = 0,
    ) -> Freshness:
        def count(key: str) -> int:
            return int(meta.get(key, "0"))

        self._live = count("live")
        return Freshness(
            swept=swept,
            checked_at=count("checked_at"),
            live=self._live,
            changed=changed,
            removed=removed,
            unopened=count("unopened"),
            linked=count("linked"),
            in_flight=count("in_flight"),
            unreadable=count("unreadable"),
            oversize=count("oversize"),
            other=count("other"),
        )

    def _scan(
        self, top: int, now: int, known: Collection[str], skipped: Counter[str]
    ) -> tuple[dict[str, folders.Signature], dict[str, list[int]]]:
        """One pass over the folder: each note's signature, and each directory's time and identity."""
        seen: dict[str, folders.Signature] = {}
        dirs: dict[str, list[int]] = {}
        pending = [""]
        while pending:
            inside = pending.pop()
            try:
                with folders.below(top, inside) as where:
                    if where is None:
                        # The corner for kept files is there only once something is kept. Any other was listed a moment
                        # ago.
                        skipped["in_flight"] += inside != KEPT
                        continue
                    own = os.fstat(where)
                    with os.scandir(where) as listing:
                        entries = list(listing)
                    for entry in entries:
                        rel = f"{inside}/{entry.name}" if inside else entry.name
                        self._sort(entry, rel, known, seen, pending, skipped)
            except PermissionError:
                skipped["unreadable"] += 1
                continue
            settled = now - own.st_mtime_ns > RACY_NS
            dirs[inside] = [own.st_mtime_ns if settled else 0, own.st_ino]
            if not inside:
                pending.append(KEPT)
        return seen, dirs

    def _sort(
        self,
        entry: os.DirEntry[str],
        rel: str,
        known: Collection[str],
        seen: dict[str, folders.Signature],
        pending: list[str],
        skipped: Counter[str],
    ) -> None:
        """What one entry of a folder is to this cache."""
        kept = rel.startswith(KEPT + "/")
        if entry.name.startswith("."):
            return
        if entry.is_symlink():
            skipped["linked"] += 1
        elif entry.is_dir(follow_symlinks=False):
            if not kept:
                pending.append(rel)
        elif not entry.is_file(follow_symlinks=False) or not (
            kept or entry.name.endswith(".md")
        ):
            skipped["other"] += 1
        elif entry.name == notes.INDEX_NAME:
            return
        # A name that is in the cache has passed the rule that belongs to it.
        elif not kept and rel not in known and notes.credential_named(rel):
            skipped["unopened"] += 1
        else:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                # Removed between the listing and the reading of its size.
                skipped["in_flight"] += 1
                return
            seen[rel] = folders.signature(info)

    def _read(self, top: int, rel: str) -> dict[str, Any] | None:
        """One note as a row, or ``None`` when it vanished or changed while it was being read."""
        limit = self.store.rules.max_note_bytes
        file = folders.read(top, rel, most=limit, head=notes.HEAD_BYTES)
        if file is None:
            return None
        text = file.data.decode("utf-8", errors="replace")
        found = notes.read(text, file=rel.rsplit("/", 1)[-1])
        note = found.note
        size, mtime_ns, ctime_ns, inode = folders.signature(file.info)
        kind = "note"
        if rel.startswith(KEPT + "/"):
            # A command that was stopped before the exchange leaves its map there. That is nothing to search.
            mapped = notes.is_generated(text) or notes.is_edited(text)
            kind = "map" if mapped else "index"
        return {
            "rel": rel,
            "kind": kind,
            "sha": file.sha,
            "size": size,
            "mtime_ns": mtime_ns,
            "ctime_ns": ctime_ns,
            "inode": inode,
            "written": max(mtime_ns // _NS, note.modified or 0),
            "type": note.type,
            "name": note.name,
            "description": note.description,
            "heading": note.heading,
            "body": note.body if file.whole else "",
            "body_indexed": int(file.whole),
            "links": found.links,
            "labelled": int(found.labelled),
            "standing": int(found.standing),
            "cites_total": note.cites_total,
            "hidden": len(found.hidden),
            "cites": list(note.cites),
        }

    def _read_batches(
        self, top: int, rels: Sequence[str], skipped: Counter[str], failed: set[str]
    ) -> Iterator[list[dict[str, Any]]]:
        """Changed notes, read a bounded batch at a time: memory follows the batch, not the folder."""
        batch: list[dict[str, Any]] = []
        size = 0
        for rel in rels:
            try:
                row = self._read(top, rel)
            except PermissionError:
                skipped["unreadable"] += 1
                failed.add(rel)
                continue
            if row is None:
                skipped["in_flight"] += 1
                failed.add(rel)
                continue
            batch.append(row)
            size += len(cast(str, row["body"]))
            if len(batch) >= CHUNK_NOTES or size >= CHUNK_BYTES:
                yield batch
                batch, size = [], 0
        if batch:
            yield batch

    def _sweep(self, now: int, again: Collection[str]) -> Freshness:
        known = {
            rel: (note_id, tuple(signature))
            for note_id, rel, *signature in self._run(
                "SELECT id, rel, size, mtime_ns, ctime_ns, inode FROM note"
            )
        }
        skipped: Counter[str] = Counter()
        failed: set[str] = set()
        changed = 0
        with folders.opened(self.store) as top:
            seen, dirs = self._scan(top, now, known, skipped)
            todo = sorted(
                rel
                for rel, signature in seen.items()
                if rel not in known or known[rel][1] != signature or rel in again
            )
            for batch in self._read_batches(top, todo, skipped, failed):
                self._store(batch)
                changed += len(batch)
        # A note whose present content could not be read is not in the cache with its former one.
        gone = [known[rel][0] for rel in known if rel not in seen or rel in failed]
        if gone:
            ids = json.dumps(gone)
            self._forget_children(ids)
            self._run(
                "DELETE FROM note WHERE id IN (SELECT value FROM json_each(?))", (ids,)
            )
        live, oversize = self._run(
            "SELECT count(*), coalesce(sum(body_indexed = 0), 0) FROM note WHERE kind = 'note'"
        )[0]
        if skipped["in_flight"] or skipped["unreadable"]:
            # An unfinished look is never trusted: every directory is looked at again next time.
            dirs = {rel: [0, inode] for rel, (_, inode) in dirs.items()}
        meta = {
            "dirs": json.dumps(dirs),
            "checked_at": str(now // _NS),
            "live": str(live),
            "oversize": str(oversize),
            **{
                key: str(skipped[key])
                for key in ("unopened", "linked", "in_flight", "other", "unreadable")
            },
        }
        self._run(
            "INSERT INTO meta(key, value) SELECT key, value FROM json_each(?) WHERE true "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(meta),),
        )
        _forget_others(self.path)
        return self._freshness(meta, swept=True, changed=changed, removed=len(gone))

    def _forget_children(self, ids: str) -> None:
        self._run(
            "DELETE FROM fts WHERE rowid IN (SELECT value FROM json_each(?))", (ids,)
        )
        self._run(
            "DELETE FROM cite WHERE note_id IN (SELECT value FROM json_each(?))", (ids,)
        )

    def _store(self, batch: Sequence[dict[str, Any]]) -> None:
        """Write one bounded batch of read notes: a fixed set of statements whatever the batch holds."""
        self._run(
            f"INSERT INTO note({', '.join(_STORED)}) "
            f"SELECT {', '.join(f"value ->> '{c}'" for c in _STORED)} FROM json_each(?) WHERE true "
            "ON CONFLICT(rel) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in _STORED[1:]),
            (json.dumps([{c: row[c] for c in _STORED} for row in batch]),),
        )
        ids = dict(
            cast(
                list[tuple[str, int]],
                self._run(
                    "SELECT rel, id FROM note WHERE rel IN (SELECT value FROM json_each(?))",
                    (json.dumps([row["rel"] for row in batch]),),
                ),
            )
        )
        self._forget_children(json.dumps(sorted(ids.values())))
        self._run(
            "INSERT INTO fts(rowid, name, description, heading, body) "
            "SELECT value ->> 'id', value ->> 'name', value ->> 'description', value ->> 'heading', "
            "value ->> 'body' FROM json_each(?)",
            (
                json.dumps(
                    [
                        {"id": ids[row["rel"]], **{c: row[c] for c in _COLUMNS}}
                        for row in batch
                    ]
                ),
            ),
        )
        cites = [
            {"id": ids[row["rel"]], "path": path, "base": path.rsplit("/", 1)[-1]}
            for row in batch
            for path in cast(list[str], row["cites"])
        ]
        self._run(
            "INSERT OR IGNORE INTO cite(path, base, note_id) "
            "SELECT value ->> 'path', value ->> 'base', value ->> 'id' FROM json_each(?)",
            (json.dumps(cites),),
        )

    # --- what answers ---------------------------------------------------------------------------------------------

    def _mark(self) -> None:
        """Which of the notes in the cache are retired, by what they say now."""
        self._run("DELETE FROM temp.retired")
        self._run(_MARK, {"retired": json.dumps(list(self._retired))})

    def ask(
        self,
        question: Question,
        *,
        fresh: bool = False,
        passes: Callable[[str, bytes], bool] | None = None,
    ) -> tuple[Answer, Freshness]:
        """The notes that answer, each read once more before it is given: only what the cache read is given, and with
        ``passes`` only a note whose path and content pass it. One that has changed is read again, once."""
        state = self.refresh(force=fresh)
        if state.never_looked:
            raise Busy
        answer = self.search(question)
        good, others, withheld = self._check(answer.hits, passes)
        if others and not state.busy:
            state = self.refresh(again=others)
            answer = self.search(question)
            good, others, withheld = self._check(answer.hits, passes)
        return replace(answer, hits=good, unread=len(others), withheld=withheld), state

    def _check(
        self, hits: Sequence[Hit], passes: Callable[[str, bytes], bool] | None
    ) -> tuple[tuple[Hit, ...], set[str], int]:
        """(what may be given, what is no longer what was read, how many did not pass)"""
        if not hits:
            return (), set(), 0
        good: list[Hit] = []
        others: set[str] = set()
        limit = self.store.rules.max_note_bytes
        with folders.opened(self.store) as top:
            for hit in hits:
                try:
                    file = folders.read(top, hit.rel, most=limit, head=notes.HEAD_BYTES)
                except PermissionError:
                    file = None
                if file is None or file.sha != hit.sha:
                    others.add(hit.rel)
                elif passes is None or passes(hit.rel, file.data):
                    good.append(hit)
        return tuple(good), others, len(hits) - len(good) - len(others)

    def search(self, question: Question, *, kind: str = "note") -> Answer:
        """Notes citing the path first, then notes matching the words. All of it is one look at the cache."""
        self._run("BEGIN")
        try:
            self._mark()
            return self._search(question, kind)
        finally:
            self._run("COMMIT")

    def _search(self, question: Question, kind: str) -> Answer:
        base: dict[str, object] = {
            "kind": kind,
            "type": question.type,
            "limit": question.limit + 1,
            "retired": int(question.retired),
        }
        plain = notes.tokens(" ".join(question.words))
        about = notes.tokens(" ".join(question.topic))
        chosen, common, extra, absent = self._choose(
            list(dict.fromkeys([*plain, *about]))
        )
        used_plain = [t for t in plain if t in chosen]
        used_about = [t for t in about if t in chosen]
        parts = [f"({_quoted(used_plain)})"] if used_plain else []
        if used_about:
            parts.append(f"{_TOPIC} : ({_quoted(used_about)})")
        match = " OR ".join(parts)
        found: dict[int, tuple[tuple[Any, ...], tuple[str, ...]]] = {}
        if question.path:
            for row in self._run(_PATH, {**base, **_wanted(question.path)}):
                found.setdefault(row[0], (row, (f"cites {row[-1]}",)))
        newest = False
        if match:
            rows = self._run(_MATCH, {**base, "match": match})
            reasons = self._fields([row[0] for row in rows], used_plain, used_about)
            for row in rows:
                found.setdefault(row[0], (row, reasons.get(row[0], ())))
        elif common and not found and kind == "note":
            newest = True
            for row in self._run(_NEWEST, base):
                found.setdefault(row[0], (row, ("newest",)))
        others = False
        if not found and self._retired and kind == "note":
            other = {**base, "retired": int(not question.retired), "limit": 1}
            others = bool(
                (match and self._run(_MATCH, {**other, "match": match}))
                or (
                    question.path
                    and self._run(_PATH, {**other, **_wanted(question.path)})
                )
            )
        given = list(found.values())[: question.limit]
        cites = self._cites([row[0] for row, _ in given])
        return Answer(
            hits=tuple(
                Hit(
                    *row[:8],
                    body_indexed=bool(row[8]),
                    cites_total=row[9],
                    hidden=row[10],
                    why=why,
                    cites=tuple(cites.get(row[0], ())),
                )
                for row, why in given
            ),
            more=len(found) > question.limit,
            used=tuple(chosen),
            common=tuple(common),
            extra=tuple(extra),
            absent=tuple(absent),
            newest=newest,
            others=others,
        )

    def _choose(
        self, terms: list[str]
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """(matched on, too common, beyond the rarest few, in no note). One statement whatever the question."""
        if not terms:
            return [], [], [], []
        held = dict(
            cast(
                list[tuple[str, int]], self._run(_COMMON, {"terms": json.dumps(terms)})
            )
        )
        limit = max(COMMON_FLOOR, self._live // COMMON_SHARE)
        common = [t for t in terms if held.get(t, 0) > limit]
        rare = [t for t in terms if held.get(t, 0) <= limit]
        rare.sort(
            key=lambda t: held.get(t, 0) or limit + 1
        )  # rarest first; words in no note last
        chosen = set(rare[:RARE_TERMS])
        return (
            [t for t in terms if t in chosen],
            common,
            [t for t in terms if t in rare[RARE_TERMS:]],
            [t for t in terms if t in chosen and held.get(t, 0) == 0],
        )

    def _fields(
        self, ids: Sequence[int], plain: Sequence[str], about: Sequence[str]
    ) -> dict[int, tuple[str, ...]]:
        """Which of a note's fields matched, for the notes about to be returned."""
        if not ids:
            return {}
        params: dict[str, object] = {"ids": json.dumps(list(ids))}
        for column in _COLUMNS:
            terms = [*plain, *(about if column != "body" else ())]
            params[column] = f"{{{column}}} : ({_quoted(terms)})" if terms else '""'
        matched: dict[int, list[str]] = {}
        for note_id, column in cast(list[tuple[int, str]], self._run(_FIELDS, params)):
            matched.setdefault(note_id, []).append(column)
        return {
            note_id: tuple(c for c in _COLUMNS if c in columns)
            for note_id, columns in matched.items()
        }

    def _cites(self, ids: Sequence[int]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        rows = self._run(_CITES, {"ids": json.dumps(list(ids))}) if ids else []
        for note_id, path in cast(list[tuple[int, str]], rows):
            out.setdefault(note_id, []).append(path)
        return out

    def kept_index(self, question: Question) -> tuple[Hit, tuple[str, ...]] | None:
        """The latest index file, of those somebody kept by hand until a map took their place, that has what was asked,
        and which of the words it has. Words that most notes hold do not count."""
        asked = replace(question, limit=RARE_TERMS, retired=False)
        answer = self.search(asked, kind="index")
        found, _, _ = self._check(answer.hits, None)
        if not found:
            return None
        latest = max(found, key=lambda hit: hit.rel)
        has = self._run(
            "SELECT value FROM json_each(?) WHERE EXISTS "
            "(SELECT 1 FROM fts WHERE fts MATCH '\"' || value || '\"' AND rowid = ?)",
            (json.dumps(answer.used), latest.id),
        )
        return latest, tuple(cast(str, word) for (word,) in has)

    # --- what retirement, the map and the counts ask --------------------------------------------------------------

    def census(self) -> list[tuple[Any, ...]]:
        """Every current note as retirement sees it: path, digest, type, file time, links, labelled, standing. One
        statement, whatever the size. Call `look` first."""
        return self._run(
            f"SELECT n.rel, n.sha, n.type, n.mtime_ns, n.links, n.labelled, n.standing FROM note n WHERE {_LEFT}"
        )

    def start(
        self, *, limit: int
    ) -> tuple[dict[str, int], int, list[tuple[str, str, str]]]:
        """What the start map shows: how many current notes there are of each type, when the newest was written,
        and up to ``limit`` notes (path, name, description) in the map's order: notes about the person, then
        lists by how many notes they lead to, then the newest standing notes. Three statements at any size. Call
        `look` first."""
        counts = dict(
            cast(
                list[tuple[str, int]],
                self._run(
                    f"SELECT n.type, count(*) FROM note n WHERE {_LEFT} GROUP BY n.type"
                ),
            )
        )
        newest = cast(
            int,
            self._run(f"SELECT coalesce(max(n.written), 0) FROM note n WHERE {_LEFT}")[
                0
            ][0],
        )
        rows = cast(
            list[tuple[str, str, str]],
            self._run(
                "SELECT rel, name, description FROM (SELECT n.rel, n.name, n.description, n.links, n.written, "
                " CASE WHEN n.type = 'user' THEN 0 WHEN n.links >= :list THEN 1 ELSE 2 END AS place "
                f" FROM note n WHERE {_LEFT} "
                " AND (n.links >= :list OR n.type IN ('user', 'feedback', 'reference'))) "
                "ORDER BY place, CASE place WHEN 1 THEN links ELSE written END DESC, rel LIMIT :limit",
                {"list": notes.HUB_LINKS, "limit": limit},
            ),
        )
        return counts, newest, rows

    def summary(self) -> dict[str, Any]:
        """Counts for ``status``. Reads every row once, so it is not part of answering a question."""
        self._mark()
        rows = cast(
            list[tuple[str, int, int, int, int]],
            self._run(
                "SELECT type, count(*), max(size), sum(size), sum(hidden) FROM note "
                "WHERE kind = 'note' GROUP BY type"
            ),
        )
        retired = self._run("SELECT count(*) FROM temp.retired")[0][0]
        return {
            "types": {kind: count for kind, count, _, _, _ in rows},
            "retired": retired,
            "largest": max((largest for _, _, largest, _, _ in rows), default=0),
            "bytes": sum(total for _, _, _, total, _ in rows),
            "lines_left_out": sum(hidden for _, _, _, _, hidden in rows),
        }

    def plans(self) -> dict[str, str]:
        """The query plan of every statement a question runs on an unchanged folder."""
        base: dict[str, object] = {"kind": "note", "type": "", "limit": 6, "retired": 0}
        cases: dict[str, tuple[str, dict[str, object]]] = {
            "match": (_MATCH, {**base, "match": '"x"'}),
            "path": (_PATH, {**base, "path": "a/b.py", "base": "b.py"}),
            "newest": (_NEWEST, base),
            "fields": (_FIELDS, {"ids": "[1]", **{c: '"x"' for c in _COLUMNS}}),
            "cites": (_CITES, {"ids": "[1]"}),
            "common": (_COMMON, {"terms": '["x"]'}),
            "mark": (_MARK, {"retired": '[["a.md", "0"]]'}),
        }
        plans: dict[str, str] = {}
        for name, (sql, params) in cases.items():
            # harness: allow-loop-io seven fixed EXPLAIN statements, used by the cost tests only
            rows = self._db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            plans[name] = " | ".join(str(row[-1]) for row in rows)
        return plans


def _wanted(path: str) -> dict[str, str]:
    normal = os.path.normpath(path)
    return {"path": normal, "base": os.path.basename(normal)}


def _forget(cache: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        # harness: allow-private-unlink A cache in the private memory state. The notes rebuild it.
        Path(str(cache) + suffix).unlink(missing_ok=True)


def _forget_others(cache: Path) -> None:
    """Drop the caches of other versions of the code that nobody has written to for a day. An older rule may have let
    something into them that this one leaves out."""
    last: dict[str, float] = {}
    with os.scandir(cache.parent) as listing:
        for entry in listing:
            match = _NAME.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False):
                at = entry.stat(follow_symlinks=False).st_mtime
                last[match[1]] = max(at, last.get(match[1], 0.0))
    for name, at in last.items():
        if name != cache.name and time.time() - at > _OLD_S:
            _forget(cache.with_name(name))
