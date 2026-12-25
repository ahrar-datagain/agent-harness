"""One private work projection per workspace. The sealed decision store stays independent.

A write, its receipt and the intent to notify commit together. Only human-readable,
approved summaries enter this store. Providers keep their own transcripts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from harness_core import inbox, read_budget
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from harness_core import clock, paths

type Doc = dict[str, Any]
SCHEMA = 5
DATABASE = "work.sqlite3"
DAY = 86400
# A private stream uses a different schema and lifetime from formal decisions.
# Edges always reference an existing producer. Revisions are journal positions.
DDL = """
CREATE TABLE project(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), root TEXT NOT NULL, instance TEXT NOT NULL,
  name TEXT NOT NULL, lead TEXT NOT NULL, generation INTEGER NOT NULL,
  started INTEGER NOT NULL, term INTEGER NOT NULL, successor TEXT, preparing INTEGER NOT NULL,
  updated INTEGER NOT NULL, last_clock INTEGER NOT NULL, routing TEXT NOT NULL, model TEXT,
  budget INTEGER, review INTEGER NOT NULL, delivery INTEGER NOT NULL,
  host_project TEXT, tenant TEXT, project_key TEXT
) STRICT;
CREATE TABLE events(
  seq INTEGER PRIMARY KEY, ts INTEGER NOT NULL, actor TEXT NOT NULL,
  generation INTEGER NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
  request TEXT NOT NULL, digest TEXT NOT NULL, detail TEXT NOT NULL,
  UNIQUE(actor,request)
) STRICT;
CREATE INDEX by_subject ON events(target,seq);
CREATE TABLE retired(actor TEXT PRIMARY KEY, generation INTEGER NOT NULL) STRICT;
CREATE TABLE labels(actor TEXT PRIMARY KEY, label TEXT NOT NULL UNIQUE) STRICT;
CREATE TABLE topics(
  id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES events(seq),
  origin TEXT NOT NULL, publisher TEXT NOT NULL, editor TEXT, note TEXT NOT NULL, source TEXT NOT NULL
) STRICT;
CREATE INDEX by_editor ON topics(editor);
CREATE TABLE tasks(
  id TEXT PRIMARY KEY, created INTEGER NOT NULL, seq INTEGER NOT NULL REFERENCES events(seq),
  parent TEXT REFERENCES tasks(id), owner TEXT, reviewer TEXT, objective TEXT NOT NULL,
  done_when TEXT NOT NULL, ticket TEXT, due INTEGER, hold TEXT, cancelled INTEGER NOT NULL,
  input_pins TEXT NOT NULL
) STRICT;
CREATE UNIQUE INDEX task_position ON tasks(created);
CREATE INDEX by_owner ON tasks(owner,created);
CREATE INDEX by_reviewer ON tasks(reviewer,created);
CREATE INDEX by_parent ON tasks(parent,created);
CREATE TABLE resources(
  name TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id)
) STRICT;
CREATE INDEX by_task ON resources(task);
CREATE TABLE released(task TEXT PRIMARY KEY REFERENCES tasks(id)) STRICT;
CREATE TABLE launches(id TEXT PRIMARY KEY REFERENCES effects(id), signature TEXT NOT NULL, consumed INTEGER NOT NULL) STRICT;
CREATE TABLE contributors(
  task TEXT NOT NULL REFERENCES tasks(id), actor TEXT NOT NULL, PRIMARY KEY(task,actor)
) STRICT;
CREATE TABLE needs(
  task TEXT NOT NULL REFERENCES tasks(id), topic TEXT NOT NULL REFERENCES topics(id),
  PRIMARY KEY(task,topic)
) STRICT;
CREATE INDEX by_topic ON needs(topic,task);
CREATE TABLE requires(
  task TEXT NOT NULL REFERENCES tasks(id), upstream TEXT NOT NULL REFERENCES tasks(id),
  PRIMARY KEY(task,upstream), CHECK(task!=upstream)
) STRICT;
CREATE INDEX by_upstream ON requires(upstream,task);
CREATE TABLE activity(
  task TEXT PRIMARY KEY REFERENCES tasks(id), version INTEGER NOT NULL, seq INTEGER NOT NULL,
  author TEXT NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL, evidence TEXT,
  counterexample TEXT, reconsider TEXT
) STRICT;
CREATE TABLE proofs(
  task TEXT PRIMARY KEY REFERENCES tasks(id), version INTEGER NOT NULL, submitted INTEGER NOT NULL,
  author TEXT NOT NULL, evidence TEXT NOT NULL, result TEXT NOT NULL,
  reviewed INTEGER, verdict TEXT, judge TEXT, reason TEXT
) STRICT;
CREATE TABLE review_notes(
  task TEXT NOT NULL REFERENCES tasks(id), submission INTEGER NOT NULL, actor TEXT NOT NULL,
  assessment TEXT NOT NULL, counterexample TEXT NOT NULL, reconsider TEXT NOT NULL,
  PRIMARY KEY(task,submission,actor)
) STRICT;
CREATE TABLE seen(
  actor TEXT NOT NULL, task TEXT NOT NULL REFERENCES tasks(id),
  version INTEGER NOT NULL, applied INTEGER NOT NULL, disposition TEXT, ticket_receipt TEXT,
  PRIMARY KEY(actor,task)
) STRICT;
CREATE TABLE sessions(
  actor TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id), announced INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0, handover INTEGER, hinted INTEGER NOT NULL DEFAULT 0, last_hint TEXT
) STRICT;
CREATE TABLE effects(
  id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), version INTEGER NOT NULL,
  generation INTEGER NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
  state TEXT NOT NULL, seq INTEGER NOT NULL, receipt TEXT
) STRICT;
CREATE INDEX outstanding ON effects(task,state,id);
CREATE INDEX by_effect ON effects(task,kind,target,state);
CREATE INDEX effect_state ON effects(state,seq);
CREATE UNIQUE INDEX one_launch ON effects(task) WHERE kind='launch' AND state='pending';
CREATE TABLE routes(
  actor TEXT PRIMARY KEY, thread TEXT NOT NULL UNIQUE
) STRICT;
CREATE TABLE outbox(
  actor TEXT PRIMARY KEY, upto INTEGER NOT NULL, status TEXT NOT NULL, batch TEXT,
  through INTEGER, receipt TEXT
) STRICT;
CREATE INDEX ready_notices ON outbox(status,upto,actor);
CREATE TABLE relay(singleton INTEGER PRIMARY KEY CHECK(singleton=1), cursor INTEGER NOT NULL) STRICT;
INSERT INTO relay VALUES(1,0);
"""


def _upgrade(db: sqlite3.Connection) -> None:
    """Keep the original project and all its receipts. DDL shares the writer transaction."""
    _upgrade_v2(db)
    _upgrade_v3(db)


def _upgrade_v2(db: sqlite3.Connection) -> None:
    for statement in (
        "ALTER TABLE project ADD COLUMN provider TEXT",
        "ALTER TABLE project ADD COLUMN model_options TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE outbox ADD COLUMN retry INTEGER NOT NULL DEFAULT 0",
        "DROP INDEX ready_notices",
        "CREATE INDEX ready_notices ON outbox(status DESC,retry,upto,actor)",
        "DROP INDEX outstanding",
        "CREATE INDEX outstanding ON effects(task,state,generation,version,seq)",
        "CREATE INDEX control_changes ON events(seq) WHERE kind!='progress'",
        "CREATE INDEX setting_changes ON events(seq) WHERE kind='settings'",
        "PRAGMA user_version=2",
    ):
        db.execute(statement)


def _upgrade_v3(db: sqlite3.Connection) -> None:
    # Keep one small projection per task. The displaced notes, answers and
    # reviews remain in the journal. Nothing here executes a cleanup or a job.
    for sql in (
        """CREATE TABLE mandates(
          task TEXT PRIMARY KEY REFERENCES tasks(id), workflow TEXT NOT NULL,
          source TEXT NOT NULL, objective TEXT NOT NULL, done_when TEXT NOT NULL,
          metric TEXT, cadence INTEGER, next_due INTEGER,
          last_inventory INTEGER REFERENCES events(seq), last_pass INTEGER REFERENCES events(seq),
          finding INTEGER REFERENCES events(seq),finding_version INTEGER,applied_at INTEGER REFERENCES events(seq),
          measurement INTEGER REFERENCES events(seq),
          lead_duty INTEGER NOT NULL DEFAULT 0 CHECK(lead_duty=0 OR workflow='cleanup')
        ) STRICT""",
        "CREATE INDEX lead_duties ON mandates(task) WHERE lead_duty=1",
        """CREATE TABLE objections(
          opened INTEGER PRIMARY KEY REFERENCES events(seq), task TEXT NOT NULL REFERENCES tasks(id),
          reply INTEGER REFERENCES events(seq), closed INTEGER REFERENCES events(seq)
        ) STRICT""",
        "CREATE INDEX open_questions ON objections(task,opened) WHERE closed IS NULL",
        """CREATE TABLE question_reads(
             actor TEXT NOT NULL,task TEXT NOT NULL REFERENCES tasks(id), version INTEGER NOT NULL,
             seq INTEGER NOT NULL REFERENCES events(seq),PRIMARY KEY(actor,task)
           ) STRICT""",
        "ALTER TABLE tasks ADD COLUMN handback INTEGER REFERENCES events(seq)",
        "CREATE INDEX by_cadence ON mandates(next_due,task) WHERE cadence IS NOT NULL",
        "CREATE INDEX task_evidence ON events(target,kind,seq)",
        "CREATE INDEX assessor_event ON events(target,actor,seq) WHERE kind='assess'",
        "ALTER TABLE review_notes ADD COLUMN assessed INTEGER REFERENCES events(seq)",
        "ALTER TABLE sessions ADD COLUMN clock_seen INTEGER",
        "ALTER TABLE project ADD COLUMN notice_hours INTEGER NOT NULL DEFAULT 1",
        """CREATE TABLE ticket_links(
           task TEXT PRIMARY KEY REFERENCES tasks(id), scope TEXT NOT NULL,
           issue TEXT NOT NULL, revision INTEGER NOT NULL, seq INTEGER NOT NULL REFERENCES events(seq)
        ) STRICT""",
        "CREATE INDEX by_issue ON ticket_links(scope,issue,task)",
        "CREATE INDEX owner_task_key ON tasks(owner,id) WHERE cancelled=0",
        "CREATE INDEX reviewer_task_key ON tasks(reviewer,id) WHERE cancelled=0",
        "CREATE INDEX by_guarded_ticket ON tasks(ticket,id) WHERE ticket IS NOT NULL",
        "CREATE INDEX standing_directions ON topics(seq) WHERE origin='direction'",
    ):
        db.execute(sql)
    _upgrade_v4(db)


def _upgrade_v4(db: sqlite3.Connection, *, preview: bool = False) -> None:
    """Recognize both preview layouts by their columns, never by folder name."""
    from . import focus

    modern = bool(
        db.execute(
            "SELECT 1 FROM pragma_table_info('mandates') WHERE name='finding_version'"
        ).fetchone()
    )
    if not modern:
        for statement in (
            "ALTER TABLE mandates ADD COLUMN finding_version INTEGER",
            "ALTER TABLE mandates ADD COLUMN measurement INTEGER REFERENCES events(seq)",
            "ALTER TABLE mandates ADD COLUMN lead_duty INTEGER NOT NULL DEFAULT 0 CHECK(lead_duty=0 OR workflow='cleanup')",
            "CREATE INDEX lead_duties ON mandates(task) WHERE lead_duty=1",
            """CREATE TABLE question_reads(actor TEXT NOT NULL,task TEXT NOT NULL REFERENCES tasks(id),
              version INTEGER NOT NULL,seq INTEGER NOT NULL REFERENCES events(seq),PRIMARY KEY(actor,task)) STRICT""",
            "ALTER TABLE tasks ADD COLUMN handback INTEGER REFERENCES events(seq)",
            "CREATE INDEX owner_task_key ON tasks(owner,id) WHERE cancelled=0",
            "CREATE INDEX reviewer_task_key ON tasks(reviewer,id) WHERE cancelled=0",
            "CREATE INDEX by_guarded_ticket ON tasks(ticket,id) WHERE ticket IS NOT NULL",
            "CREATE INDEX standing_directions ON topics(seq) WHERE origin='direction'",
            "DROP INDEX task_due",
            "DROP INDEX owner_due",
            "DROP INDEX reviewer_due",
            """UPDATE mandates SET finding_version=json_extract(e.detail,'$.version') FROM events e WHERE e.seq=mandates.finding""",
            """UPDATE tasks SET handback=seq WHERE hold IS NOT NULL AND seq IN (SELECT seq FROM events WHERE kind='return')""",
            """UPDATE tasks SET due=m.next_due FROM mandates m WHERE m.task=tasks.id AND m.next_due IS NOT NULL""",
            """INSERT INTO topics(id,seq,origin,publisher,editor,note,source)
              SELECT 'goal.'||t.id,t.seq,'outcome',e.actor,NULL,
                json_object('task',t.id,'objective',t.objective,'done_when',t.done_when,
                   'metric',json(m.metric),'held',t.cancelled OR t.hold IS NOT NULL OR q.task IS NOT NULL),m.source
              FROM mandates m JOIN tasks t ON t.id=m.task JOIN events e ON e.seq=t.seq
              LEFT JOIN (SELECT DISTINCT task FROM objections WHERE closed IS NULL) q ON t.id=q.task""",
        ):
            db.execute(statement)
    db.execute(
        """CREATE TABLE prior_access(actor TEXT PRIMARY KEY, through INTEGER NOT NULL) STRICT"""
    )
    db.execute("""INSERT INTO prior_access
       SELECT actor,max(through) FROM (
         SELECT json_extract(detail,'$.successor') AS actor,
           lead(seq,1,(SELECT updated FROM project)) OVER (ORDER BY seq) AS through
         FROM events WHERE kind IN ('handover','accept','extend')
           OR (kind='settings' AND json_type(detail,'$.successor') IS NOT NULL))
       WHERE actor IS NOT NULL GROUP BY actor""")
    db.execute("DROP INDEX assessor_event")
    db.execute("""CREATE INDEX task_exposure ON events(target,actor,seq) WHERE
        kind IN ('challenge','answer','resolve','examine','assess','apply','investigate')""")
    focus.rebuild(db, existing=preview and modern)
    db.execute("PRAGMA user_version=4")
    _upgrade_v5(db)


def _upgrade_v5(db: sqlite3.Connection) -> None:
    """Additive continuity, standby, backoff, and auto-claim columns; preserves all history."""
    proj_cols = {
        row[1] for row in db.execute("PRAGMA table_info('project')").fetchall()
    }
    if "standby_meta" not in proj_cols:
        db.execute(
            "ALTER TABLE project ADD COLUMN standby_meta TEXT NOT NULL DEFAULT '{}'"
        )
    if "role_policy" not in proj_cols:
        db.execute(
            "ALTER TABLE project ADD COLUMN role_policy TEXT NOT NULL DEFAULT '{}'"
        )
    outbox_cols = {
        row[1] for row in db.execute("PRAGMA table_info('outbox')").fetchall()
    }
    if "next_retry_at" not in outbox_cols:
        db.execute(
            "ALTER TABLE outbox ADD COLUMN next_retry_at INTEGER NOT NULL DEFAULT 0"
        )
    task_cols = {row[1] for row in db.execute("PRAGMA table_info('tasks')").fetchall()}
    if "auto_claimed" not in task_cols:
        db.execute(
            "ALTER TABLE tasks ADD COLUMN auto_claimed INTEGER NOT NULL DEFAULT 0"
        )
    db.execute(f"PRAGMA user_version={SCHEMA}")


def require(ok: object, reason: str = "invalid") -> None:
    if not ok:
        raise HarnessError("team_" + reason)


def canonical(value: object, *, ensure_ascii: bool = False) -> str:
    return json.dumps(
        value,
        ensure_ascii=ensure_ascii,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value: object, *, ensure_ascii: bool = False) -> str:
    return hashlib.sha256(
        canonical(value, ensure_ascii=ensure_ascii).encode()
    ).hexdigest()


def unique(pairs: list[tuple[str, Any]]) -> Doc:
    result: Doc = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result


def opaque(value: object) -> str:
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value), "identity")
    return cast(str, value)


def key(value: object) -> str:
    require(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value),
        "key",
    )
    return cast(str, value)


def claim_key(value: object) -> str:
    """Validate a resource claim key or a normalized relative path claim ('path:a/b.py')."""
    if isinstance(value, str) and value.startswith("path:"):
        rel = value[5:]
        parts = rel.split("/")
        require(
            bool(rel)
            and not rel.startswith("/")
            and not rel.endswith("/")
            and all(
                p and p not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9_.-]+", p)
                for p in parts
            ),
            "key",
        )
        return value
    return key(value)


def positive(value: object, *, zero: bool = False) -> int:
    require(type(value) is int and int(zero is False) <= value < 2**63, "number")
    return cast(int, value)


def clean(value: object) -> str:
    require(
        isinstance(value, str)
        and value.strip()
        and all(c.isprintable() or c == "\n" for c in value),
        "text",
    )
    return cast(str, value).strip()


def actor_for_thread(thread: str) -> str:
    require(
        clean(thread) == thread and not any(c.isspace() for c in thread), "identity"
    )
    return digest(["t3", thread])


def remember_root(
    config: paths.HarnessPaths, conversation: object, root: object
) -> None:
    """Pin one top-level native identity per thread, never the chat or raw IDs."""
    thread = os.getenv("T3CODE_THREAD_ID")
    if (
        not thread
        or not conversation
        or conversation != root
        or conversation != os.getenv("ANTIGRAVITY_CONVERSATION_ID")
    ):
        return
    if os.getenv("ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        return
    from harness_core import files

    folder = config.ensure_state_dir(config.state / "team-gates" / "origins")
    slot = folder / (actor_for_thread(thread) + ".json")
    expected = {"root": digest([thread, conversation])}
    if files.read_state(slot) != expected:
        files.update_state(slot, lambda _: {"root": expected["root"]})


def session(
    env: Mapping[str, str] | None = None,
    *,
    child: object = None,
    acp_conversation: object = None,
    acp_root: object = None,
) -> str:
    """A provider restart in the same T3 thread keeps its identity. Native children do not."""
    e = os.environ if env is None else env
    names = (
        "T3CODE_THREAD_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    )
    children = [
        (k, e[k])
        for k in (
            "CLAUDE_CODE_AGENT_ID",
            "CLAUDE_CODE_SUBAGENT_ID",
            "CODEX_SUBAGENT_ID",
        )
        if e.get(k)
    ]
    # A CLI invoked by a child receives environment markers but no hook
    # payload. Never let an unclassified conversation inherit a T3 lead ID.
    conversation = e.get("ANTIGRAVITY_CONVERSATION_ID")
    root = e.get("ANTIGRAVITY_ROOT_CONVERSATION_ID")
    thread = e.get("T3CODE_THREAD_ID")
    if (
        not root
        and conversation
        and not child
        and isinstance(acp_conversation, str)
        and isinstance(acp_root, str)
        and acp_conversation == acp_root == conversation
    ):
        root = conversation
    if env is None and thread and conversation and not root:
        from harness_core import files, paths

        slot = (
            paths.resolve().state
            / "team-gates"
            / "origins"
            / (actor_for_thread(thread) + ".json")
        )
        if files.read_state(slot) == {"root": digest([thread, conversation])}:
            root = conversation
    if conversation and conversation != root:
        children.append(("ANTIGRAVITY_CONVERSATION_ID", conversation))
    if child:
        require(child in [v for _, v in children], "unknown_child")
    for k in names:
        if e.get(k, "").strip():
            if k == "T3CODE_THREAD_ID" and not children:
                return actor_for_thread(e[k])
            return digest([k, e[k], children])
    raise HarnessError("team_no_session")


def identity(root: Path) -> str:
    require(
        root.is_absolute() and root.is_dir() and root.resolve(strict=True) == root,
        "workspace",
    )
    return inbox.identity(root)


def location(config: paths.HarnessPaths, root: Path) -> Path:
    return config.teams_dir / identity(root) / DATABASE


def locate(config: paths.HarnessPaths, path: Path) -> Path:
    cwd = path.resolve(strict=True)
    for folder in (cwd, *cwd.parents):
        if os.path.lexists(config.teams_dir / inbox.identity(folder)):
            return folder
    raise HarnessError("team_not_initialized")


def _safe(p: Path, *, directory: bool = False) -> None:
    from harness_core import files

    info = p.lstat()
    require(
        info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode)
        == (files.DIR_MODE if directory else files.FILE_MODE)
        and (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        ),
        "unsafe_state",
    )


def _safe_sidecar(p: Path) -> None:
    """Validate SQLite WAL/SHM/journal sidecars without opening a raw fd (preserves POSIX locks)."""
    from harness_core import files

    info = p.lstat()
    require(
        info.st_uid == os.geteuid()
        and stat.S_ISREG(info.st_mode)
        and info.st_nlink in (0, 1),
        "unsafe_state",
    )
    mode = stat.S_IMODE(info.st_mode)
    if mode != files.FILE_MODE:
        # SQLite inherits 0600 from work.sqlite3; if an older sidecar has wider rw bits
        # under our 0700 owned directory, narrow it safely without opening an fd.
        require(
            (mode & 0o111) == 0 and (mode & files.FILE_MODE) == files.FILE_MODE,
            "unsafe_state",
        )
        try:
            os.chmod(p, files.FILE_MODE)
        except FileNotFoundError:
            pass


def _harden_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        other = path.with_name(path.name + suffix)
        if os.path.lexists(other):
            try:
                _safe_sidecar(other)
            except FileNotFoundError:
                pass


def _secure(db: sqlite3.Connection, *, enable_wal: bool = False) -> None:
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    if enable_wal:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            from harness_core import files

            files.share_sqlite(db)
    db.execute("PRAGMA synchronous=NORMAL")


def check_layout(db: sqlite3.Connection, *, write: bool = False) -> int:
    """The preview layout needs a writer upgrade before any read."""
    version = int(db.execute("PRAGMA user_version").fetchone()[0])
    require(version in (1, 2, 3, 4, SCHEMA), "state")
    require(version != 3 or write, "upgrade")
    return version


class Store:
    def __init__(
        self,
        config: paths.HarnessPaths,
        root: Path,
        *,
        timer: clock.Clock | None = None,
    ):
        from harness_core.clock import SYSTEM

        self.config = config
        self.root = root.resolve(strict=True)
        self.file = location(config, self.root)
        self.timer = SYSTEM if timer is None else timer

    def now(self) -> int:
        from harness_core.clock import read_ns

        return read_ns(clock=self.timer) // 1_000_000_000

    @contextmanager
    def open(self, *, write: bool = False) -> Generator[sqlite3.Connection]:
        """No implicit initialization, even on a missing or corrupted existing project."""
        path = self.file
        folder = path.parent
        for directory in (self.config.state, self.config.teams_dir, folder):
            _safe(directory, directory=True)
        _safe(folder / "created")
        _safe(path)
        _harden_sidecars(path)
        db = sqlite3.connect(
            path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=10
        )
        try:
            _secure(db, enable_wal=write)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            row = db.execute(
                "SELECT root,instance FROM project WHERE singleton=1"
            ).fetchone()
            version = check_layout(db, write=write)
            require(
                row
                and row["root"] == identity(self.root)
                and row["instance"] == inbox.read_source(folder / "created").decode(),
                "state",
            )
            if version == 1 and write:
                _upgrade(db)
            elif version == 2 and write:
                _upgrade_v3(db)
            elif version == 3:
                _upgrade_v4(db, preview=True)
            elif version == 4 and write:
                _upgrade_v5(db)
            if write:
                yield db
            else:
                with read_budget.watch(db):
                    yield db
            db.commit()
        finally:
            db.close()
            _harden_sidecars(path)

    @contextmanager
    def initialize(self) -> Generator[sqlite3.Connection]:
        """Publish the new database only once the project record has committed."""
        from harness_core import files

        folder = self.file.parent
        require(
            self.root not in (self.config.home, Path("/"))
            and not folder.is_relative_to(self.root),
            "workspace",
        )
        self.config.ensure_state_dir(folder)
        with files.exclusive_lock(folder / "bootstrap"):
            require(
                not os.path.lexists(self.file)
                and not os.path.lexists(folder / "created"),
                "already_initialized",
            )
            staging = folder / "setup"
            if os.path.lexists(staging):
                _safe(staging)
                # harness: allow-private-unlink Unpublished setup file in private team state under the bootstrap lock.
                staging.unlink()
            os.close(
                os.open(
                    staging,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    files.FILE_MODE,
                )
            )
            db = sqlite3.connect(staging, isolation_level=None, timeout=10)
            try:
                _secure(db, enable_wal=True)
                db.executescript(DDL)
                db.execute("BEGIN IMMEDIATE")
                yield db
                _upgrade(db)
                token = db.execute("SELECT instance FROM project").fetchone()[0]
                db.commit()
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.close()
                for suffix in ("-wal", "-shm"):
                    # harness: allow-private-unlink Exact setup WAL or SHM in private team state under the bootstrap lock.
                    staging.with_name(staging.name + suffix).unlink(missing_ok=True)
            os.rename(staging, self.file)
            files.atomic_write(folder / "created", token.encode())
