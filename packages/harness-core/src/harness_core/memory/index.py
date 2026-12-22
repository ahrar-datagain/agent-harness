"""A rebuildable cache over one store's notes: what changed in the folder, and which notes answer a question.

The Markdown files are the record. This file can be deleted at any time and the next question rebuilds it. Its
format number is in its name, so two builds with different formats never open each other's file. A credential line
(`notes.credential_lines`) is never in it. It records the rule it was built under and reads every note again when that
rule is another one, so no cache outlives its rule.

Cost. An unchanged folder costs one ``stat`` per directory and no file read: Claude's own tools replace a file by
rename, which changes its directory's time. A writer that appends in place is caught once ``refresh_seconds`` has
passed, or with ``force``, and every returned note can be checked against its file with `Index.stale`. A changed
folder costs one directory pass and one read per changed file. Statements never grow with the number of notes,
only with the number of changed notes (one set per `CHUNK_NOTES`). A word found in more than one note in
`COMMON_SHARE` is left out of the match, because ranking visits every note that holds it.
"""

import dataclasses
import json
import os
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Self, cast

from harness_core import files
from harness_core.clock import SYSTEM, Clock
from harness_core.errors import HarnessError
from harness_core.memory import notes

FORMAT: Final = 1
_RULE_FILES: Final = tuple(
    Path(__file__).resolve().parent.parent / name
    for name in ("credential_text.py", "leak/builtins.py")
)
MIN_SQLITE: Final = (3, 43, 0)
"""The first SQLite whose FTS5 can delete from a contentless table, which is how a changed note is replaced."""
FILENAME: Final = f"index-v{FORMAT}.sqlite3"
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

_DDL: Final = f"""
PRAGMA journal_mode=WAL;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS note(
  id INTEGER PRIMARY KEY,
  rel TEXT NOT NULL,
  state TEXT NOT NULL,
  run TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  written INTEGER NOT NULL,
  type TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  heading TEXT NOT NULL,
  body_indexed INTEGER NOT NULL,
  links INTEGER NOT NULL,
  cites_total INTEGER NOT NULL,
  hidden INTEGER NOT NULL,
  UNIQUE(state, run, rel)
) STRICT;
CREATE INDEX IF NOT EXISTS note_recent ON note(state, written DESC);
CREATE TABLE IF NOT EXISTS cite(
  path TEXT NOT NULL, base TEXT NOT NULL, note_id INTEGER NOT NULL, PRIMARY KEY(path, note_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS cite_base ON cite(base, note_id);
CREATE INDEX IF NOT EXISTS cite_note ON cite(note_id);
CREATE TABLE IF NOT EXISTS link(
  target TEXT NOT NULL, note_id INTEGER NOT NULL, PRIMARY KEY(target, note_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS link_note ON link(note_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  name, description, heading, body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS vocab USING fts5vocab(fts, 'row');
PRAGMA user_version={FORMAT};
COMMIT;
"""

_NOTE: Final = (
    "n.id, n.rel, n.state, n.run, n.type, n.name, n.description, n.written, n.size, n.mtime_ns, "
    "n.body_indexed, n.cites_total, n.hidden"
)
_FILTER: Final = "n.state IN (SELECT value FROM json_each(:states)) AND (:type = '' OR n.type = :type)"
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
_NEWEST: Final = f"""
SELECT {_NOTE} FROM note n
WHERE n.state = 'live' AND (:type = '' OR n.type = :type) ORDER BY n.written DESC LIMIT :limit"""
_FIELDS: Final = " UNION ALL ".join(
    f"SELECT rowid, '{column}' FROM fts WHERE fts MATCH :{column} AND rowid IN (SELECT value FROM json_each(:ids))"
    for column in _COLUMNS
)
_CITES: Final = "SELECT note_id, path FROM cite WHERE note_id IN (SELECT value FROM json_each(:ids)) ORDER BY note_id, path"
_COMMON: Final = (
    "SELECT term, doc FROM vocab WHERE term IN (SELECT value FROM json_each(:terms))"
)


@dataclass(frozen=True)
class Freshness:
    swept: bool
    """A full look at the folder happened in this call."""
    checked_at: int
    live: int
    changed: int
    removed: int
    unopened: int
    """Credential-looking names: never opened."""
    linked: int
    """Links inside the folder: never followed."""
    in_flight: int
    """Changed while being read: picked up at the next look."""
    oversize: int
    """Body over the size limit: found by name and description only."""
    other: int
    """Files that are not Markdown."""
    unreadable: int = 0
    """Could not be opened (no permission): reported, and tried again at the next look."""
    busy: bool = False
    """Another process was updating the cache, so this answer comes from its last finished look."""

    @property
    def never_looked(self) -> bool:
        """That other process is reading the notes for the first time, so there is no answer yet."""
        return self.busy and not self.checked_at


@dataclass(frozen=True)
class Hit:
    id: int
    rel: str
    state: str
    run: str
    type: str
    name: str
    description: str
    written: int
    size: int
    mtime_ns: int
    body_indexed: bool
    cites_total: int
    hidden: int
    """Lines of the note left out of the cache because they match a credential pattern."""
    why: tuple[str, ...]


@dataclass(frozen=True)
class Answer:
    hits: tuple[Hit, ...]
    more: bool
    used: tuple[str, ...]
    """Words the match ran on."""
    common: tuple[str, ...]
    """Left out: in too many notes to tell them apart."""
    extra: tuple[str, ...]
    """Left out: beyond the `RARE_TERMS` rarest."""
    absent: tuple[str, ...]
    """In no note at all."""
    newest: bool
    """Every word was common, so these are simply the newest notes."""


class Busy(HarnessError):
    """Another process holds the cache, and what its last look saw is not enough here. Ask again in a few seconds."""

    def __init__(self) -> None:
        super().__init__("memory_cache_busy")


def _rule_stamp() -> str:
    """The size and time of the files that hold the credential rule: two ``stat`` that say whether it may have changed
    since a cache was built, without loading it. Empty when one cannot be looked at. The rule is then asked for its
    version at every look."""
    try:
        seen = [os.stat(file) for file in _RULE_FILES]
    except OSError:
        return ""
    return " ".join(f"{info.st_size}:{info.st_mtime_ns}" for info in seen)


def read_upto(fd: int, size: int) -> bytes:
    parts: list[bytes] = []
    left = size
    while left > 0 and (chunk := os.read(fd, min(left, 1 << 20))):
        parts.append(chunk)
        left -= len(chunk)
    return b"".join(parts)


def _quoted(terms: Sequence[str]) -> str:
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


class Index:
    """One store's cache. Use as a context manager; call `refresh` before `search`."""

    def __init__(
        self,
        folder: Path,
        state: Path,
        *,
        max_note_bytes: int,
        clock: Clock = SYSTEM,
        wanted: Callable[[str, bool], bool] | None = None,
    ) -> None:
        self.folder = folder
        self._wanted = wanted
        """Which subfolders to look in and which files are notes, by path inside the folder (the flag says
        whether it is a folder). ``None``: every subfolder that is not hidden, every Markdown file."""
        self.path = state / FILENAME
        self.statements = 0
        """Statements this object has run: what the cost tests count."""
        self.rebuilt = False
        """The cache file could not be read and was started again from the notes."""
        self._max = max_note_bytes
        self._clock = clock
        self._live = 0
        self._db: sqlite3.Connection

    def __enter__(self) -> Self:
        try:
            self._db = self._open()
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                raise  # busy or unwritable is not damage: never discard a cache another process is using
            for suffix in ("", "-wal", "-shm"):
                # harness: allow-private-unlink Unreadable cache in the private memory state. The notes rebuild it.
                Path(str(self.path) + suffix).unlink(missing_ok=True)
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
            version = cast(int, db.execute("PRAGMA user_version").fetchone()[0])
            if version == 0:
                try:
                    db.executescript(_DDL)
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY:
                        raise
                    # Another process makes it at this moment. Once it has, there is nothing left to do here.
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version != FORMAT:
                        raise Busy from None
            elif version != FORMAT:
                raise HarnessError(
                    "memory_index_format", detail={"found": version, "expected": FORMAT}
                )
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

    def refresh(self, *, refresh_seconds: int, force: bool = False) -> Freshness:
        """Bring the cache up to the folder. Unchanged and recently checked: one statement and no listing."""
        meta = dict(
            cast(list[tuple[str, str]], self._run("SELECT key, value FROM meta"))
        )
        now = self._clock.now_ns()
        stamp = _rule_stamp()
        if (
            not force
            and meta.get("rule_files") == stamp
            and self._unchanged(meta, now, refresh_seconds)
        ):
            self._live = int(meta["live"])
            return self._freshness(meta, swept=False)
        try:
            self._run("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            # Another process is in the middle of a look (a first build can take a while). Its last
            # finished look is still a consistent answer, and saying so beats failing the question.
            self._live = int(meta.get("live", "0"))
            return dataclasses.replace(self._freshness(meta, swept=False), busy=True)
        try:
            result = self._sweep(now, meta, stamp)
            self._run("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._run("ROLLBACK")
            raise
        return result

    def look(self) -> Freshness:
        """A full look, for a command that acts on what is there now. Refused while another process holds the cache:
        what its last look saw is good enough for an answer and not for a change."""
        fresh = self.refresh(refresh_seconds=0, force=True)
        if fresh.busy:
            raise Busy
        return fresh

    def _unchanged(self, meta: dict[str, str], now: int, refresh_seconds: int) -> bool:
        seen = cast(dict[str, int], json.loads(meta.get("dirs", "{}")))
        if not seen or now // _NS - int(meta.get("checked_at", "0")) >= refresh_seconds:
            return False
        try:
            return all(
                at != 0 and os.stat(self.folder / rel).st_mtime_ns == at
                for rel, at in seen.items()
            )
        except OSError:
            return False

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

        return Freshness(
            swept=swept,
            checked_at=count("checked_at"),
            live=count("live"),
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
        self, now: int
    ) -> tuple[dict[str, tuple[int, int]], dict[str, int], Counter[str]]:
        """One pass over the folder: each note's size and time, each directory's time, and what was passed over."""
        seen: dict[str, tuple[int, int]] = {}
        dirs: dict[str, int] = {}
        skipped: Counter[str] = Counter()
        pending = [""]
        while pending:
            inside = pending.pop()
            where = self.folder / inside
            try:
                at = os.stat(where).st_mtime_ns
                with os.scandir(where) as listing:
                    entries = list(listing)
            except FileNotFoundError:
                if not inside:
                    raise HarnessError("memory_folder_gone") from None
                # A subfolder removed while it was being looked at: counted, and looked at again next time.
                skipped["in_flight"] += 1
                continue
            dirs[inside] = at if now - at > RACY_NS else 0
            for entry in entries:
                rel = f"{inside}/{entry.name}" if inside else entry.name
                if entry.is_symlink():
                    skipped["linked"] += 1
                elif entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith(".") and (
                        self._wanted is None or self._wanted(rel, True)
                    ):
                        pending.append(rel)
                elif self._wanted is not None and not self._wanted(rel, False):
                    continue  # not a note of this cache: another store's, or a run's own records
                elif not entry.is_file(
                    follow_symlinks=False
                ) or not entry.name.endswith(".md"):
                    skipped["other"] += 1
                elif notes.credential_named(rel):
                    skipped["unopened"] += 1
                elif entry.name != notes.INDEX_NAME:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        # Removed between the listing and the reading of its size.
                        skipped["in_flight"] += 1
                        continue
                    seen[rel] = (info.st_size, info.st_mtime_ns)
        return seen, dirs, skipped

    def _read(self, rel: str) -> dict[str, Any] | None:
        """One note as a row, or ``None`` when it vanished or changed while it was being read. A file that
        cannot be opened at all raises ``PermissionError``."""
        try:
            fd = os.open(
                self.folder / rel,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            )
        except PermissionError:
            raise
        except OSError:
            return None
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None
            whole = before.st_size <= self._max
            data = read_upto(fd, before.st_size if whole else notes.HEAD_BYTES)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            return None
        if whole and len(data) != before.st_size:
            return None
        text = data.decode("utf-8", errors="replace")
        text = text.removeprefix("\ufeff").replace("\r\n", "\n")
        # A line that is never printed is never indexed: it is blanked before anything is taken from the note.
        hidden = notes.credential_lines(text)
        description_line = notes.source_lines(text)[1] if hidden else 0
        if hidden:
            kept = enumerate(text.split("\n"), 1)
            text = "\n".join("" if n in hidden else line for n, line in kept)
        note = notes.parse(text, stem=Path(rel).stem)
        description = note.description
        if description_line in hidden:
            description = notes.NOT_SHOWN.format(
                line=description_line, file=Path(rel).name
            )
        return {
            "rel": rel,
            "size": before.st_size,
            "mtime_ns": before.st_mtime_ns,
            "written": max(before.st_mtime_ns // _NS, note.modified or 0),
            "type": note.type,
            "name": note.name,
            "description": description,
            "heading": note.heading,
            "body": note.body if whole else "",
            "body_indexed": int(whole),
            "links": note.link_count,
            "cites_total": note.cites_total,
            "hidden": len(hidden),
            "cites": list(note.cites),
            "targets": list(note.targets),
        }

    def _read_batches(
        self, rels: Sequence[str], skipped: Counter[str]
    ) -> Iterator[list[dict[str, Any]]]:
        """Changed notes, read a bounded batch at a time: memory follows the batch, not the folder."""
        batch: list[dict[str, Any]] = []
        size = 0
        for rel in rels:
            try:
                row = self._read(rel)
            except PermissionError:
                skipped["unreadable"] += 1
                continue
            if row is None:
                skipped["in_flight"] += 1
                continue
            batch.append(row)
            size += len(cast(str, row["body"]))
            if len(batch) >= CHUNK_NOTES or size >= CHUNK_BYTES:
                yield batch
                batch, size = [], 0
        if batch:
            yield batch

    def _sweep(self, now: int, was: Mapping[str, str], stamp: str) -> Freshness:
        # The rule is loaded to ask for its version only when its files are not the ones this cache was built beside.
        # Under another version a line may now be a credential line: read all again.
        rule = was.get("rule", "")
        if not stamp or was.get("rule_files") != stamp:
            rule = notes.rule_id()
        again = rule != was.get("rule")
        seen, dirs, skipped = self._scan(now)
        known = {
            rel: (note_id, size, mtime_ns)
            for note_id, rel, size, mtime_ns in cast(
                list[tuple[int, str, int, int]],
                self._run(
                    "SELECT id, rel, size, mtime_ns FROM note WHERE state = 'live'"
                ),
            )
        }
        gone = [known[rel][0] for rel in known.keys() - seen.keys()]
        todo = sorted(
            r
            for r, sig in seen.items()
            if again or r not in known or known[r][1:] != sig
        )
        if gone:
            ids = json.dumps(gone)
            self._forget_children(ids)
            self._run(
                "DELETE FROM note WHERE id IN (SELECT value FROM json_each(?))", (ids,)
            )
        changed = 0
        for batch in self._read_batches(todo, skipped):
            self._store(batch)
            changed += len(batch)
        live, oversize = cast(
            list[tuple[int, int]],
            self._run(
                "SELECT count(*), coalesce(sum(body_indexed = 0), 0) FROM note WHERE state = 'live'"
            ),
        )[0]
        if skipped["in_flight"]:
            # An unfinished look is never trusted: every directory is looked at again next time.
            dirs = dict.fromkeys(dirs, 0)
        meta = {
            "dirs": json.dumps(dirs),
            "checked_at": str(now // _NS),
            "live": str(live),
            "oversize": str(oversize),
            "rule_files": stamp,
            "rule": rule,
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
        self._live = live
        return self._freshness(meta, swept=True, changed=changed, removed=len(gone))

    # --- what retirement and replacement ask ----------------------------------------------------------------

    def census(self) -> tuple[list[tuple[Any, ...]], list[tuple[int, str]]]:
        """Every live note as retirement sees it (id, path, type, name, description, first heading, file time,
        size, links) and every link between notes (linking note, target). Two statements, whatever the size."""
        rows = self._run(
            "SELECT id, rel, type, name, description, heading, mtime_ns, size, links FROM note "
            "WHERE state = 'live'"
        )
        edges = cast(
            list[tuple[int, str]],
            self._run(
                "SELECT l.note_id, l.target FROM link l JOIN note n ON n.id = l.note_id "
                "WHERE n.state = 'live'"
            ),
        )
        return rows, edges

    def start(
        self, *, limit: int
    ) -> tuple[dict[str, int], int, list[tuple[str, str, str]]]:
        """What the start map shows: how many live notes there are of each type, when the newest was written,
        and up to ``limit`` notes (path, name, description) in the map's order: notes about the person, then
        lists by how many notes they lead to, then the newest standing notes. Three statements at any size."""
        counts = dict(
            cast(
                list[tuple[str, int]],
                self._run(
                    "SELECT type, count(*) FROM note WHERE state = 'live' GROUP BY type"
                ),
            )
        )
        newest = cast(
            int,
            self._run(
                "SELECT coalesce(max(written), 0) FROM note WHERE state = 'live'"
            )[0][0],
        )
        rows = cast(
            list[tuple[str, str, str]],
            self._run(
                "SELECT rel, name, description FROM ("
                " SELECT rel, name, description, 0 AS place, written AS weight FROM note"
                "  WHERE state = 'live' AND type = 'user'"
                " UNION ALL SELECT rel, name, description, 1, links FROM note"
                "  WHERE state = 'live' AND type != 'user' AND links >= :list"
                " UNION ALL SELECT rel, name, description, 2, written FROM note"
                "  WHERE state = 'live' AND type IN ('feedback', 'reference') AND links < :list"
                ") ORDER BY place, weight DESC, rel LIMIT :limit",
                {"list": notes.HUB_LINKS, "limit": limit},
            ),
        )
        return counts, newest, rows

    def linkers(self, targets: Sequence[str]) -> list[str]:
        """The live notes that link to any of ``targets`` (file names or ``[[names]]``), by path. One statement."""
        found = self._run(
            "SELECT DISTINCT n.rel FROM link l JOIN note n ON n.id = l.note_id "
            "WHERE n.state = 'live' AND l.target IN (SELECT value FROM json_each(?)) ORDER BY n.rel",
            (json.dumps(list(targets)),),
        )
        return [cast(str, rel) for (rel,) in found]

    def _forget_children(self, ids: str) -> None:
        self._run(
            "DELETE FROM fts WHERE rowid IN (SELECT value FROM json_each(?))", (ids,)
        )
        self._run(
            "DELETE FROM cite WHERE note_id IN (SELECT value FROM json_each(?))", (ids,)
        )
        self._run(
            "DELETE FROM link WHERE note_id IN (SELECT value FROM json_each(?))", (ids,)
        )

    def _store(self, batch: Sequence[dict[str, Any]]) -> None:
        """Write one bounded batch of read notes: a fixed set of statements whatever the batch holds."""
        columns = (
            "rel", "size", "mtime_ns", "written", "type", "name", "description", "heading",
            "body_indexed", "links", "cites_total", "hidden",
        )  # fmt: skip
        self._run(
            f"INSERT INTO note({', '.join(columns)}, state, run) "
            f"SELECT {', '.join(f"value ->> '{c}'" for c in columns)}, 'live', '' FROM json_each(?) WHERE true "
            "ON CONFLICT(state, run, rel) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in columns[1:]),
            (json.dumps([{c: row[c] for c in columns} for row in batch]),),
        )
        found = cast(
            list[tuple[str, int]],
            self._run(
                "SELECT rel, id FROM note WHERE state = 'live' AND run = '' "
                "AND rel IN (SELECT value FROM json_each(?))",
                (json.dumps([row["rel"] for row in batch]),),
            ),
        )
        ids = dict(found)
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
        links = [
            {"id": ids[row["rel"]], "target": target}
            for row in batch
            for target in cast(list[str], row["targets"])
        ]
        self._run(
            "INSERT OR IGNORE INTO link(target, note_id) "
            "SELECT value ->> 'target', value ->> 'id' FROM json_each(?)",
            (json.dumps(links),),
        )

    # --- what answers ---------------------------------------------------------------------------------------------

    def search(
        self,
        *,
        words: Sequence[str] = (),
        path: str = "",
        topic: Sequence[str] = (),
        type_: str = "",
        limit: int = 5,
    ) -> Answer:
        """Notes citing ``path`` first, then notes matching the words. ``topic`` words match only a note's name,
        description and heading."""
        states = json.dumps(["live"])
        found: dict[int, Hit] = {}
        base = {"states": states, "type": type_, "limit": limit + 1}
        if path:
            wanted = os.path.normpath(path)
            for row in self._run(
                _PATH, {**base, "path": wanted, "base": os.path.basename(wanted)}
            ):
                found.setdefault(row[0], self._hit(row, (f"cites {row[-1]}",)))
        plain, about = notes.tokens(" ".join(words)), notes.tokens(" ".join(topic))
        chosen, common, extra, absent = self._choose(
            list(dict.fromkeys([*plain, *about]))
        )
        used_plain = [t for t in plain if t in chosen]
        used_about = [t for t in about if t in chosen]
        parts = [f"({_quoted(used_plain)})"] if used_plain else []
        if used_about:
            parts.append(f"{_TOPIC} : ({_quoted(used_about)})")
        newest = False
        if parts:
            rows = self._run(_MATCH, {**base, "match": " OR ".join(parts)})
            reasons = self._fields([row[0] for row in rows], used_plain, used_about)
            for row in rows:
                found.setdefault(row[0], self._hit(row, reasons.get(row[0], ())))
        elif common and not found:
            newest = True
            for row in self._run(_NEWEST, {"type": type_, "limit": limit + 1}):
                found.setdefault(row[0], self._hit(row, ("newest",)))
        hits = tuple(found.values())
        return Answer(
            hits=hits[:limit],
            more=len(hits) > limit,
            used=tuple(chosen),
            common=tuple(common),
            extra=tuple(extra),
            absent=tuple(absent),
            newest=newest,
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

    @staticmethod
    def _hit(row: tuple[Any, ...], why: tuple[str, ...]) -> Hit:
        return Hit(
            *row[:10],
            body_indexed=bool(row[10]),
            cites_total=row[11],
            hidden=row[12],
            why=why,
        )

    def cites_for(self, ids: Sequence[int]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        rows = self._run(_CITES, {"ids": json.dumps(list(ids))}) if ids else []
        for note_id, path in cast(list[tuple[int, str]], rows):
            out.setdefault(note_id, []).append(path)
        return out

    def stale(self, hits: Sequence[Hit]) -> bool:
        """Whether any returned note's file is no longer the one that was read: one ``lstat`` per hit."""
        for hit in hits:
            try:
                info = os.lstat(self.folder / hit.rel)
            except OSError:
                return True
            if (info.st_size, info.st_mtime_ns) != (hit.size, hit.mtime_ns):
                return True
        return False

    def summary(self) -> dict[str, Any]:
        """Counts for ``status``. Reads every row once, so it is not part of answering a question."""
        rows = cast(
            list[tuple[str, int, int, int, int]],
            self._run(
                "SELECT type, count(*), max(size), sum(size), sum(hidden) FROM note "
                "WHERE state = 'live' GROUP BY type"
            ),
        )
        return {
            "types": {kind: count for kind, count, _, _, _ in rows},
            "largest": max((largest for _, _, largest, _, _ in rows), default=0),
            "bytes": sum(total for _, _, _, total, _ in rows),
            "lines_left_out": sum(hidden for _, _, _, _, hidden in rows),
        }

    def plans(self) -> dict[str, str]:
        """The query plan of every statement a question runs on an unchanged folder."""
        states = json.dumps(["live"])
        cases: dict[str, tuple[str, dict[str, object]]] = {
            "match": (
                _MATCH,
                {"states": states, "type": "", "limit": 6, "match": '"x"'},
            ),
            "path": (
                _PATH,
                {
                    "states": states,
                    "type": "",
                    "limit": 6,
                    "path": "a/b.py",
                    "base": "b.py",
                },
            ),
            "newest": (_NEWEST, {"type": "", "limit": 6}),
            "fields": (_FIELDS, {"ids": "[1]", **{c: '"x"' for c in _COLUMNS}}),
            "cites": (_CITES, {"ids": "[1]"}),
            "common": (_COMMON, {"terms": '["x"]'}),
        }
        plans: dict[str, str] = {}
        for name, (sql, params) in cases.items():
            # harness: allow-loop-io six fixed EXPLAIN statements, used by the cost tests only
            rows = self._db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            plans[name] = " | ".join(str(row[-1]) for row in rows)
        return plans
