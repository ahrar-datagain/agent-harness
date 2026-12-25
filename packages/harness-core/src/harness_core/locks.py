"""Atomic singleton resource locks and monotonic Alembic migration slot allocator.

Shared across all linked git worktrees of the same repository via `radar.workspace_id`
(which resolves worktrees and multi-repo T3 Task Folders to their canonical repo root).
Uses SQLite WAL + `BEGIN IMMEDIATE` for race-free atomic CAS allocation.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Collection, Generator, Iterable, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from itertools import islice
from pathlib import Path
from typing import Any, Final

from harness_core import files, inbox, parity, paths, radar, sensors
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch
from harness_core.leak.repository import offline

DEFAULT_LOCK_TTL_SECONDS: Final = 1200  # 20 minutes
_LOCK_NAME_RE: Final = re.compile(r"^[a-zA-Z0-9._:/-]{1,80}$")
_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")
_REPAIR: Final = "Repair that, or name a commit to follow with --base"
_GIVEN: Final = r"(\d{1,8})(?:\s*-\s*(\d{1,8}))?\s*[=:]\s*(?!.*\d\s*=)(\S.*)"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS resource_locks(
  name TEXT PRIMARY KEY,
  owner_thread TEXT NOT NULL,
  provider TEXT NOT NULL,
  checkout TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  acquired_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS resource_locks_owner ON resource_locks(owner_thread);
CREATE TABLE IF NOT EXISTS migration_slots(
  repo TEXT NOT NULL,
  revision TEXT NOT NULL,
  parent_revision TEXT NOT NULL,
  owner_thread TEXT NOT NULL,
  provider TEXT NOT NULL,
  checkout TEXT NOT NULL DEFAULT '',
  slug TEXT NOT NULL DEFAULT '',
  base_ref TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'reserved',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(repo, revision)
) STRICT;
CREATE INDEX IF NOT EXISTS migration_slots_status ON migration_slots(repo, status, created_at);
CREATE INDEX IF NOT EXISTS migration_slots_owner ON migration_slots(owner_thread, status);
CREATE TABLE IF NOT EXISTS numbers(
  folder TEXT NOT NULL, number TEXT NOT NULL, PRIMARY KEY(folder, number)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS asked(
  id TEXT PRIMARY KEY, who TEXT NOT NULL, what TEXT NOT NULL, pid INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
"""


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return _db_at(config, radar.canonical_workspace(workspace))


def _db_at(config: paths.HarnessPaths, root: Path) -> Path:
    return config.state / "locks" / (inbox.identity(root) + ".sqlite3")


def _stores(config: paths.HarnessPaths, workspace: Path) -> list[Path]:
    """The stores with the locks that count here: that of the workspace, and after it that of the folder around it.

    The name of a lock does not say what it is about. So one of the folder around counts only where that has been the
    workspace: a project with several repositories never waited for it.
    """
    there = radar.around(workspace)
    around = there.store(config, "locks") if there and there.shared else None
    own = db_path(config, workspace)
    return [own, around] if around and around.is_file() else [own]


def open_db(
    config: paths.HarnessPaths, workspace: Path, *, write: bool = False
) -> AbstractContextManager[Any]:
    return _open_store(config, db_path(config, workspace), write=write)


@contextmanager
def _open_store(
    config: paths.HarnessPaths, path: Path, *, write: bool = False
) -> Generator[Any]:
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if write:
            files.share_sqlite(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_DDL)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            conn.execute("BEGIN IMMEDIATE")
            columns = conn.execute("PRAGMA table_info(migration_slots)").fetchall()
            new = {"folder", "given_by", "asked"}
            for name in new - {column["name"] for column in columns}:
                # harness: allow-loop-io the few columns that an older list lacks
                conn.execute(
                    f"ALTER TABLE migration_slots ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                )
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def parse_ttl_seconds(raw: str | int) -> int:
    """Parse a TTL string like '20m', '1h', '90s', or raw integer seconds (30s..24h)."""
    if isinstance(raw, int):
        return max(30, min(86_400, raw))
    text = raw.strip().lower()
    if text.isdigit():
        return max(30, min(86_400, int(text)))
    m = re.match(r"^(\d+)([smhd])$", text)
    if not m:
        raise HarnessError(
            "invalid_ttl",
            detail={"ttl": raw, "hint": "Use e.g. 20m, 1h, 300s."},
        )
    val = int(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86_400}[unit]
    return max(30, min(86_400, val * mult))


def _lock_row(row: sqlite3.Row, ts: int) -> dict[str, Any]:
    return {
        "name": str(row["name"]),
        "owner_thread": str(row["owner_thread"]),
        "provider": str(row["provider"]),
        "checkout": str(row["checkout"]),
        "note": str(row["note"]),
        "acquired_at": int(row["acquired_at"]),
        "expires_at": int(row["expires_at"]),
        "remaining_s": max(0, int(row["expires_at"]) - ts),
    }


def acquire_lock(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    name: str,
    *,
    ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    note: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically acquire or renew a named singleton resource lock (e.g. 'qa-deploy')."""
    clean_name = name.strip()
    if not _LOCK_NAME_RE.match(clean_name):
        raise HarnessError(
            "invalid_lock_name",
            detail={"reason": "Lock name must be 1-80 characters of [a-zA-Z0-9._:/-]."},
        )
    ts = int(time.time()) if now is None else now
    ttl = max(30, min(86_400, int(ttl_seconds)))
    expires = ts + ttl
    clean_note = " ".join(note.split())[:200]
    checkout = radar.checkout_label(workspace)

    def refused(holder: dict[str, Any]) -> dict[str, Any]:
        said = {"ok": False, "name": clean_name, "holder": holder}
        return {**said, "remaining_s": holder["remaining_s"]}

    def take(path: Path, *, new: bool) -> dict[str, Any]:
        """Take, renew or refuse it in one store. An empty answer: nobody has it there, and it shall not be a new one."""
        with _open_store(config, path, write=True) as conn:
            conn.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (ts,))
            existing = conn.execute(
                "SELECT * FROM resource_locks WHERE name = ?", (clean_name,)
            ).fetchone()
            if existing is None and not new:
                return {}
            if existing is not None and not radar.owns_thread(
                actor, str(existing["owner_thread"])
            ):
                return refused(_lock_row(existing, ts))
            renewed = existing is not None
            conn.execute(
                """INSERT INTO resource_locks(name, owner_thread, provider, checkout, note, acquired_at, expires_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                     provider=excluded.provider,
                     checkout=excluded.checkout,
                     note=CASE WHEN excluded.note != '' THEN excluded.note ELSE resource_locks.note END,
                     expires_at=excluded.expires_at""",
                (
                    clean_name,
                    actor.thread_id,
                    actor.provider,
                    checkout,
                    clean_note,
                    ts,
                    expires,
                ),
            )
            row = conn.execute(
                "SELECT * FROM resource_locks WHERE name = ?", (clean_name,)
            ).fetchone()
            assert row is not None
            return {
                "ok": True,
                "renewed": renewed,
                "lock": _lock_row(row, ts),
            }

    own, *around = _stores(config, workspace)
    # Two can have it, one here and one for the folder around. Then each that asks here has to hear of the other.
    if around:
        mine = radar.actor_ids(actor)
        for lock in list_locks(config, workspace, now=ts, strict=True):
            if lock["name"] == clean_name and lock["owner_thread"] not in mine:
                return refused(lock)
    # One that is held for the folder around is renewed there. A new one is for this workspace.
    for path in around:
        if answer := take(path, new=False):
            return answer
    return take(own, new=True)


def release_lock(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    name: str,
    *,
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Release a held resource lock if owned by actor (or with force=True)."""
    clean_name = name.strip()
    ts = int(time.time()) if now is None else now

    def give(path: Path) -> dict[str, Any]:
        """Give it back in one store, or say who has it there. An empty answer: nobody."""
        with _open_store(config, path, write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM resource_locks WHERE name = ? AND expires_at > ?",
                (clean_name, ts),
            ).fetchone()
            if existing is None:
                return {}
            if not force and not radar.owns_thread(
                actor, str(existing["owner_thread"])
            ):
                return {
                    "ok": False,
                    "released": False,
                    "name": clean_name,
                    "holder": _lock_row(existing, ts),
                }
            conn.execute("DELETE FROM resource_locks WHERE name = ?", (clean_name,))
            return {"ok": True, "released": True, "name": clean_name}

    # Whoever has it in both gives both back. By force only the first one goes.
    found = filter(None, map(give, filter(Path.is_file, _stores(config, workspace))))
    answers = [*islice(found, 1)] if force else [*found]
    nobody: dict[str, Any] = {"ok": True, "released": False, "name": clean_name}
    return max(answers, key=lambda answer: answer["released"], default=nobody)


def list_locks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Return all active (unexpired) resource locks for the canonical workspace."""
    ts = int(time.time()) if now is None else now
    rows: list[sqlite3.Row] = []
    query = "SELECT * FROM resource_locks WHERE expires_at > ?"
    for path in _stores(config, workspace):
        try:
            with _open_store(config, path) as conn:
                # harness: allow-loop-io at most two stores, whatever is in them
                rows += conn.execute(query, (ts,)) if conn else ()
        except sqlite3.Error, OSError, HarnessError:
            if strict:
                raise
    return [
        _lock_row(row, ts) for row in sorted(rows, key=lambda row: row["acquired_at"])
    ]


def prune_expired_locks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
) -> int:
    """Remove expired resource locks (safe background maintenance)."""
    if not db_path(config, workspace).is_file():
        return 0
    ts = int(time.time()) if now is None else now
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        cur = conn.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (ts,))
        return cur.rowcount


def git_alembic_sources(
    repo: Path, rel_dirs: Sequence[str], ref: str
) -> dict[str, str]:
    """One tree listing and one batch reader for all selected versions directories."""
    if not rel_dirs:
        return {}
    raw = parity.read(
        repo, "--literal-pathspecs", "ls-tree", "-r", "-z", ref, "--", *rel_dirs
    )
    dirs = set(rel_dirs)
    blobs: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        path = Path(os.fsdecode(name))
        if (
            path.suffix != ".py"
            or path.name == "__init__.py"
            or path.parent.as_posix() not in dirs
        ):
            continue
        mode, kind, oid = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise HarnessError("invalid_migration_source", paths=[path])
        blobs[path.as_posix()] = oid.decode("ascii")
    sources: dict[str, str] = {}
    if blobs:
        with object_batch(repo) as batch:
            for path_name, ident in blobs.items():
                answer = batch.request(ident)
                if answer is None or answer[0] != "blob":
                    raise HarnessError(
                        "missing_migration_source", paths=[Path(path_name)]
                    )
                try:
                    sources[path_name] = batch.whole(answer[1]).decode("utf-8")
                except UnicodeDecodeError:
                    raise HarnessError(
                        "invalid_migration_source",
                        paths=[Path(path_name)],
                        detail={"reason": "invalid_utf8"},
                    ) from None
    return sources


def git_alembic_graphs(
    repo: Path, rel_dirs: Sequence[str], ref: str
) -> dict[str, tuple[dict[str, tuple[str, ...]], tuple[str, ...]]]:
    revisions: dict[str, dict[str, tuple[str, ...]]] = {name: {} for name in rel_dirs}
    for path, text in git_alembic_sources(repo, rel_dirs, ref).items():
        revision, downs = sensors.parse_alembic_source(text, filename=Path(path).name)
        if revision:
            graph = revisions[str(Path(path).parent)]
            if revision in graph:
                raise HarnessError("duplicate_migration_revision", paths=[Path(path)])
            graph[revision] = downs
    return {
        name: (graph, tuple(sorted(set(graph).difference(*graph.values()))))
        for name, graph in revisions.items()
    }


def _repositories(ws: Path) -> list[tuple[Path, list[Path]]]:
    """Every repository here once, with its checkouts here: its own place before a worktree beside it."""
    found: dict[Path, list[Path]] = {}
    for repo in radar.discover_repos(ws):
        found.setdefault(radar.canonical_workspace(repo), []).append(repo)
    return [(m, sorted(at, key=lambda repo: repo != m)) for m, at in found.items()]


def _resolve_migration_repo(
    workspace: Path, repo_rel: str, versions_dir: str
) -> tuple[Path, str, str]:
    """The checkout that a folder of migrations lies in, what its repository is called here, and what the folder is
    called in the repository: nothing if it is not in there. All that is kept about it is kept under that one name."""
    from harness_core.migration_map import one_name

    ws = workspace.resolve()
    repos = [repo for _, here in _repositories(ws) for repo in here]
    if repo_rel:
        named = [
            r
            for r in repos
            if repo_rel
            in (r.name, radar.canonical_workspace(r).name, radar.repo_key(r, ws))
        ]
        repos = named[:1] or [(ws / repo_rel).resolve()]
    for repo in repos:
        # A path in full can lie in another checkout of the same repository.
        at = (repo / versions_dir).resolve()
        top = next((up for up in at.parents if (up / ".git").exists()), repo)
        folder = one_name(top, str(at))
        if folder and radar.canonical_workspace(top) == radar.canonical_workspace(repo):
            # Whoever stands in a checkout means the one that they stand in.
            own = repo if repo == ws and (repo / folder).is_dir() else top
            return own, radar.repo_key(repo, ws), folder
    return ws, repo_rel or ws.name, ""


def resolve_default_base_ref(repo: Path, explicit: str = "") -> str:
    if explicit:
        return explicit
    for cand in ("origin/qa", "origin/main", "origin/master", "HEAD"):
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", cand],
            capture_output=True,
            text=True,
            timeout=2,
            env=offline(),
            check=False,
        )
        if proc.returncode == 0:
            return cand
    return "HEAD"


def remember_numbers(
    config: paths.HarnessPaths, repo: Path, folder: str, numbers: Collection[str]
) -> set[str]:
    """Add to the list of every number that was ever seen in a folder of migrations, and give back all of it.

    It lies beside the reservations of the repository and only grows. No number on it is given out again."""
    from harness_core import migration_view

    # So a folder that is known and empty is told from one that nobody has read.
    numbers = {"0", *numbers}
    with suppress(OSError, sqlite3.Error):
        # Mostly there is nothing new, and a session that may not write reads it as well.
        known = {*migration_view.numbers(db_path(config, repo)).get(folder, ())}
        if known >= numbers:
            return known
    with open_db(config, repo, write=True) as conn:
        ask = "INSERT OR IGNORE INTO numbers SELECT ?, value FROM json_each(?)"
        conn.execute(ask, (folder, json.dumps([*numbers])))
        ask = "SELECT number FROM numbers WHERE folder = ?"
        return {row["number"] for row in conn.execute(ask, (folder,))}


def allocate_migration(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    repo_rel: str = "",
    versions_dir: str = "alembic/versions",
    base_ref: str = "",
    slug: str = "",
    chain_reserved: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Reserve the next free number, the one that `migration status` names, and its parent. Where one of them is not
    certain, reserve nothing and say why.

    What it follows is found here. The number comes from the list of the machine that gives them, mostly this one."""
    from harness_core import migration_giver, migration_map, migration_view

    repo, repo_key, folder = _resolve_migration_repo(workspace, repo_rel, versions_dir)
    about = {"repo": repo_key, "versions_dir": folder or versions_dir}

    def refuse(why: str) -> dict[str, Any]:
        return {"ok": False, **about, "reason": "no_number", "next": why}

    if not folder:
        return refuse(f"{versions_dir} is no folder in there, or nobody can enter it")
    # It decides by the settings, so where nobody knows which ones hold it is refused.
    migration_map.settings_of(workspace)
    main = radar.canonical_workspace(repo)
    ws = radar.canonical_workspace(workspace)
    try:
        maps = migration_map.read(config, ws, main, also=folder)
    except HarnessError as exc:
        return refuse(migration_map.unclear(main, exc))
    found = next(m for m in maps if m["folder"] == folder)
    if found["unsure"]:
        return refuse(found["next"])
    line: dict[str, Any] = [{"ref": "", "heads": ()}, *found["lines"]][-1]
    checkout = radar.checkout_label(workspace)
    clean_slug = _SLUG_RE.sub("_", slug.strip().lower()).strip("_")[:60]

    def chain(texts: Iterable[str]) -> list[dict[str, Any]]:
        parsed = map(sensors.parse_alembic_source, texts)
        return [{"number": number, "parents": up} for number, up in parsed if number]

    try:
        # One's own files, also a published one that is changed: there the name does not say it all.
        files_ = {*(repo / folder).glob("*.py")} - {repo / folder / "__init__.py"}
        own = chain(f.read_text(errors="replace") for f in files_)
        sources = git_alembic_sources(repo, [folder], base_ref) if base_ref else {}
        rows = chain(sources.values()) if base_ref else own
        seen = {migration_map.digits(row["number"]) for row in (*own, *rows)}
        seen |= {migration_map.number_in(Path(name).name) for name in sources}
        place = migration_view.place_of(found, str(repo))
        riddle = "" if base_ref else migration_view.riddle(found, place)
        others = [m["folder"] for m in maps if m["folder"] != folder]
        inner = any(other.startswith(f"{folder}/") for other in others)
        if inner or (files_ and not (own or riddle or sources)):
            known = ", ".join(others) or "none"
            return refuse(f"{folder} is no folder of migrations. Known here: {known}")
        heads = migration_view.own_ends(found, place)
        if base_ref:
            heads = migration_view.ends(rows)
            line = {"ref": base_ref, "heads": heads}
        published = [r for r in found["migrations"] if not (r["places"] or base_ref)]
        remember_numbers(config, main, folder, seen - {""})
        twice = [n for n, k in Counter(r["number"] for r in rows).items() if k > 1]
        if twice:
            why = f"{twice[0]} is the revision of two files"
        elif ring := migration_view.ring([*rows, *published]):
            why = f"{' and '.join(ring)} follow each other"
        elif len(heads) > 1 and not chain_reserved:
            why = riddle or f"{' and '.join(heads)} are both ends"
        else:
            why = ""
        if why:
            raise ValueError(f"not clear what to follow, {why}. {_REPAIR}")
        wish = {"heads": heads, "slug": clean_slug, "checkout": checkout}
        wish |= {"base_ref": line["ref"], "chained": chain_reserved}
        wish |= {"asked": "", "written": []}
        if migration_giver.giver(config):
            got = migration_giver.next_number(config, main, found, actor, wish)
        else:
            got = reserve_number(config, ws, main, found, actor, wish, now)
    except ValueError as exc:
        return refuse(str(exc))
    except HarnessError as exc:
        return refuse(f"not clear, {base_ref or folder} cannot be read ({exc.code})")
    except (OSError, sqlite3.Error) as exc:
        return refuse(f"not clear, this cannot be read or written now: {exc}")
    return {
        "ok": True,
        **about,
        "base_ref": line["ref"],
        "base_heads": [*line["heads"]],
        "revision": got["revision"],
        "down_revision": got["parent_revision"],
        "filename": f"{got['revision']}_{clean_slug or 'migration'}.py",
        "owner_thread": actor.thread_id,
        "checkout": checkout,
        "other_active_reservations": got["others"],
    }


def reserve_number(
    config: paths.HarnessPaths,
    workspace: Path,
    main: Path,
    m: dict[str, Any],
    actor: radar.Actor,
    wish: dict[str, Any],
    now: int | None = None,
) -> dict[str, Any]:
    """Take the next free number in one transaction. Who asks at the same moment is told apart in it, by the list of all
    numbers. A wish with an ID that has its number already gets back what was reserved, with the parent of then, unless
    the number has its file by now: then the wish was fulfilled, though its answer was lost, and this is the next one."""
    from harness_core import migration_map
    from harness_core import migration_view as view

    folder, ts = m["folder"], int(time.time()) if now is None else now
    shown = ("revision", "parent_revision", "owner_thread", "slug")
    with open_db(config, main, write=True) as conn:
        slots = list_migrations(
            config, workspace, repo_rel=m["repo"], include_closed=True, strict=True
        )
        # Those of before do not say their folder. The map has found out which are for this one.
        old = {("", slot["revision"]) for slot in m["reserved"]}
        active = [
            s
            for s in slots
            if s["status"] == "reserved"
            and (s["folder"] == folder or (s["folder"], s["revision"]) in old)
        ]
        same = [s for s in active if wish["asked"] and s["asked"] == wish["asked"]]
        written = {migration_map.digits(r["number"]) for r in m["migrations"]}
        same = [s for s in same if s["revision"] not in written.union(wish["written"])]
        others = [{k: s[k] for k in shown} for s in active if s not in same]
        if same:
            return same[-1] | {"others": others}
        chained = [s["revision"] for s in active][-1:] if wish["chained"] else []
        heads = chained or wish["heads"]
        if len(heads) > 1:
            both = f"{' and '.join(heads)} are both ends"
            raise ValueError(f"not clear what to follow, {both}. {_REPAIR}")
        ask = "SELECT number FROM numbers WHERE folder = ?"
        taken = {row["number"] for row in conn.execute(ask, (folder,))}
        number = view.free(m, taken)
        # In a repository a number can be reserved only once, whatever the folder.
        held = {int(migration_map.digits(slot["revision"]) or 0) for slot in slots}
        while number.isdecimal() and int(number) in held:
            taken.add(number)
            number = view.free(m, taken)
        if not number.isdecimal():
            raise ValueError(number)
        if not migration_map.digits(number):
            raise ValueError(f"not clear, {number} is too long for a number")
        conn.execute("INSERT INTO numbers VALUES(?, ?)", (folder, number))
        row = {"repo": main.name, "revision": number, "parent_revision": "".join(heads)}
        row |= {"owner_thread": actor.thread_id, "provider": actor.provider}
        row |= {k: wish[k] for k in ("checkout", "slug", "base_ref", "asked")}
        row |= {"folder": folder, "created_at": ts, "updated_at": ts}
        marks = ", ".join(f":{name}" for name in row)
        ask = f"INSERT INTO migration_slots({', '.join(row)}) VALUES({marks})"
        conn.execute(ask, row)
    return row | {"others": others}


def bring_back(
    config: paths.HarnessPaths,
    workspace: Path,
    main: Path,
    key: str,
    slots: Sequence[dict[str, Any]],
) -> None:
    """Take in open reservations that another machine knows and that are missing here. No row is ever removed from a list,
    so one that is missing was lost: with the whole list, or because an old one was put in its place."""
    rows = list_migrations(
        config, workspace, repo_rel=key, include_closed=True, strict=True
    )
    here = {int(row["revision"]) for row in rows if row["revision"].isdecimal()}
    lost = [s | {"repo": main.name} for s in slots if int(s["revision"]) not in here]
    if lost:
        said = ", ".join(f"json_extract(value, '$.{name}')" for name in lost[0])
        ask = f"INSERT OR IGNORE INTO migration_slots({', '.join(lost[0])}) SELECT {said} FROM json_each(?)"
        with open_db(config, main, write=True) as conn:
            conn.execute(ask, (json.dumps(lost),))


def plain(text: str, most: int = 200) -> str:
    """Words from outside, as they may stand in the text that every agent reads."""
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())[:most]


def give_migrations(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    page: Iterable[str],
    *,
    by: str = "",
    rest: bool = False,
    repo_rel: str = "",
    versions_dir: str = "alembic/versions",
    at: tuple[Path, dict[str, Any]] | None = None,
    files_there: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Write down numbers that a person has given out. From then on they are reservations like those of `next`.

    All of them or none: `left` says who has the others, and `rest` gives the rest. What has a file is `done`. Where `next`
    gives none because nobody can read something, a person gives none either: it can have the very number. For another
    machine that asks, `at` is the repository and its map, and `files_there` are files that only it has."""
    from harness_core import migration_giver, migration_map
    from harness_core import migration_view as view

    if at:
        repo, key, folder = at[0], at[1]["repo"], at[1]["folder"]
    else:
        repo, key, folder = _resolve_migration_repo(workspace, repo_rel, versions_dir)
    wanted, given, done, left = (dict[str, str]() for _ in range(4))
    why = free = ""
    try:
        if not folder:
            raise ValueError(f"{versions_dir} is no folder in there")
        migration_map.settings_of(workspace)
        main, ws = map(radar.canonical_workspace, (repo, workspace))
        try:
            maps = [at[1]] if at else migration_map.read(config, ws, main, also=folder)
        except HarnessError as exc:
            raise ValueError(migration_map.unclear(main, exc)) from None
        m = next(m for m in maps if m["folder"] == folder)
        if m["unsure"]:
            raise ValueError(m["next"])
        if migration_giver.giver(config):
            more = {"page": [*page], "by": by, "rest": rest}
            there = migration_giver.give(config, main, m, actor, **more)
            return there | {"repo": key, "versions_dir": folder}
        rows = (*files_there, *m["migrations"])
        rows = {migration_map.digits(r["number"]): r for r in rows}
        seen = remember_numbers(config, main, folder, ())
        high = m["top"] or max(map(int, seen))
        for line in filter(None, map(str.strip, page)):
            said = re.fullmatch(_GIVEN, line, re.ASCII)
            if not said or (last := int(said[2] or said[1])) < (first := int(said[1])):
                like = "`1242 = WHOM` or `1240-1242 = WHOM`"
                raise ValueError(f"{plain(line)[:60]!r} is not like {like}")
            if last > min(view.reach(high), first + 9_999):  # It would stay for good.
                raise ValueError(f"{line[:60]!r} goes too far beyond {high}")
            for n in range(first, last + 1):
                number, whom = str(n).zfill(m["rules"]["width"]), plain(said[3])
                if view.is_placeholder(m["rules"], number):
                    raise ValueError(f"{number} is a placeholder")
                if (other := wanted.setdefault(number, whom)) != whom:
                    raise ValueError(f"{number} is there for {other} and for {whom}")
        with open_db(config, main, write=True) as conn:
            slots = list_migrations(
                config, workspace, repo_rel=key, include_closed=True, strict=True
            )
            held = {slot["revision"]: slot for slot in slots}
            for number, whom in wanted.items():
                slot, row = held.get(number), rows.get(number)
                its = slot and (slot["owner_thread"], slot["folder"] or folder)
                if slot and its != (whom, folder):
                    left[number] = f"{number} belongs to {view.holder(slot)}"
                elif row:
                    other = not slot and view.foreign(whom, row)
                    (left if other else done)[number] = view.whose(row)
                elif number in seen and not slot:
                    left[number] = f"{number} was here before or is on another machine"
                else:
                    given[number] = whom
            if left and not rest:
                raise ValueError("others have some of them, --rest gives the rest")
            line = {n for n in done if not rows[n]["places"]}
            keep = {n: w for n, w in wanted.items() if n not in line | left.keys()}
            new = json.dumps(keep)
            ask = "INSERT OR IGNORE INTO numbers SELECT ?, key FROM json_each(?)"
            conn.execute(ask, (folder, new))
            about = (actor.provider, radar.checkout_label(workspace), int(time.time()))
            conn.execute(
                """INSERT INTO migration_slots(repo, revision, parent_revision, owner_thread, provider, checkout,
                                               status, created_at, updated_at, folder, given_by)
                   SELECT ?1, key, '', value, ?2, ?3, 'reserved', ?4, ?4, ?5, ?6 FROM json_each(?7) WHERE 1
                   ON CONFLICT(repo, revision) DO UPDATE SET status = excluded.status, given_by = excluded.given_by,
                     folder = excluded.folder, created_at = excluded.created_at, updated_at = excluded.updated_at
                   WHERE status = 'released'""",
                (main.name, *about, folder, plain(by) or actor.thread_id, new),
            )
        free = view.free(m, seen | wanted.keys())
    except (OSError, ValueError, sqlite3.Error) as exc:
        why, given, done = str(exc), {}, {}
    answer = {"ok": not why, "repo": key, "versions_dir": folder, "why": why}
    return answer | {"given": given, "done": done, "left": left, "next": free}


def _slot_stores(
    config: paths.HarnessPaths, workspace: Path, repos: Collection[str] = ()
) -> list[tuple[Path, list[str], str]]:
    """Where the reservations of a workspace are: under each of its repositories, where a new one goes, and where they
    went before: under the workspace itself and under the folders above a repository.

    With each comes what its repository is called in there, all of them if that is empty, and what it is called here."""
    ws = radar.canonical_workspace(workspace)
    found: list[tuple[Path, list[str], str]] = [(ws, [*repos], "")]
    for main, checkouts in _repositories(ws):
        # Whoever stands in a worktree calls it by that. The map calls it by its main checkout.
        names = [radar.repo_key(repo, ws) for repo in (*checkouts, main)]
        here = names[0]
        if not repos or not {*names}.isdisjoint(repos):
            found += [
                (root, [radar.repo_key(main, root)], here)
                for root in (main, *main.parents)
                if root != ws and _db_at(config, root).is_file()
            ]
    return found


def list_migrations(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_rel: str = "",
    include_closed: bool = False,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """List reserved (or all) migration slots for the canonical workspace."""
    found: list[dict[str, Any]] = []
    query = """SELECT * FROM migration_slots WHERE (?1 OR status = 'reserved')
               AND (?2 = '[]' OR repo IN (SELECT value FROM json_each(?2)))"""
    names = [repo_rel] if repo_rel else []
    for root, there, here in _slot_stores(config, workspace, names):
        try:
            with open_db(config, root) as conn:
                asked = (include_closed, json.dumps(there))
                # harness: allow-loop-io the few stores of one workspace, whatever is in them
                rows = conn.execute(query, asked) if conn else ()
                found += [{**row, "repo": here or row["repo"]} for row in rows]
        except sqlite3.Error:
            if strict:
                raise
    found.sort(key=lambda row: (row["created_at"], row["revision"]))
    return [{"folder": "", "given_by": "", "asked": "", **row} for row in found]


def close_migration_slot(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    revision: str,
    *,
    repo_rel: str = "",
    status: str = "released",
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    from harness_core import migration_giver

    there: dict[str, Any] = {"ok": True, "updated": 0}
    if migration_giver.giver(config):
        more = {"numbers": [revision], "status": status, "force": force}
        there = migration_giver.close(config, workspace, repo_rel, actor, **more)
        if not there["ok"] or there["updated"]:
            return {**there, "revision": revision}
    # Here can still lie one from before that machine had the list.
    result = close_migration_slots(
        config,
        workspace,
        actor,
        [revision],
        repo_rel=repo_rel,
        status=status,
        force=force,
        now=now,
    )
    return {**result, "revision": revision}


def close_migration_slots(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    revisions: Sequence[str],
    *,
    repo_rel: str = "",
    status: str = "released",
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Close reservations, or none of them if one belongs to somebody else."""
    if status not in ("released", "landed", "unseen"):
        raise HarnessError("invalid_migration_status", detail={"status": status})
    if not revisions:
        return {"ok": True, "updated": 0}
    slots = list_migrations(config, workspace, repo_rel=repo_rel, strict=True)
    slots = [slot for slot in slots if slot["revision"] in revisions]
    me = radar.actor_ids(actor)
    # Whoever gave a number out can take it back as well.
    me |= {slot["owner_thread"] for slot in slots if slot["given_by"] in me}
    if not force and (foreign := {slot["owner_thread"] for slot in slots} - me):
        return {"ok": False, "updated": 0, "owner_thread": min(foreign)}
    names = [repo_rel] if repo_rel else []
    mine = None if force else me
    updated = _close(config, workspace, names, status, now, mine, revisions)
    return {"ok": True, "updated": updated, **({"status": status} if updated else {})}


def _close(
    config: paths.HarnessPaths,
    workspace: Path,
    repos: Collection[str],
    status: str,
    now: int | None,
    owners: Collection[str] | None,
    revisions: Collection[str] | None = None,
) -> int:
    """Close the reservations of these owners with these revisions, by one statement for each store. None means any."""
    query = """UPDATE migration_slots SET status = ?1, updated_at = ?2 WHERE status = 'reserved'
               AND (?3 IS NULL OR owner_thread IN (SELECT value FROM json_each(?3)))
               AND (?4 IS NULL OR revision IN (SELECT value FROM json_each(?4)))
               AND (?5 = '[]' OR repo IN (SELECT value FROM json_each(?5)))"""
    ts = int(time.time()) if now is None else now
    these = [None if v is None else json.dumps([*v]) for v in (owners, revisions)]
    closed = 0
    for root, there, _ in _slot_stores(config, workspace, repos):
        if db_path(config, root).is_file():
            asked = (status, ts, *these, json.dumps(there))
            with open_db(config, root, write=True) as conn:
                # harness: allow-loop-io the few stores of one workspace, whatever is in them
                closed += conn.execute(query, asked).rowcount
    return closed


def release_thread_resources_batch(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
    *,
    repo: str = "",
    repos: Sequence[str] = (),
    migration_status: str = "landed",
    release_migrations: bool = True,
    now: int | None = None,
) -> dict[str, int]:
    """Set-based O(1) release of resource locks and reserved migration slots owned by `thread_id`.

    Executes one statement for each store of locks or reservations, regardless of whether the thread owns 1 or 1,000 of them. When `repo` or `repos` is provided, migration
    slot updates are scoped strictly to those repository key(s).
    """
    if migration_status not in ("released", "landed"):
        raise HarnessError(
            "invalid_migration_status", detail={"status": migration_status}
        )
    if not thread_id.strip():
        return {"locks": 0, "migrations": 0}
    target_repos = sorted(
        {
            part.strip()
            for raw in (repo, *repos)
            for part in raw.split(",")
            if part.strip()
        }
    )
    owners = sorted(radar.owner_ids(thread_id))
    freed = closed = 0
    query = "DELETE FROM resource_locks WHERE owner_thread IN (SELECT value FROM json_each(?))"
    for path in filter(Path.is_file, _stores(config, workspace)):
        with _open_store(config, path, write=True) as conn:
            # harness: allow-loop-io at most two stores, whatever is in them
            freed += conn.execute(query, (json.dumps(owners),)).rowcount
    if release_migrations:
        closed = _close(config, workspace, target_repos, migration_status, now, owners)
    return {"locks": freed, "migrations": closed}
