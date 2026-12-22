"""Index open outcomes and versioned inputs without rewriting subscribers.

On verification, subscribe a result to the current editions of its inputs,
including those inherited from prerequisites. A changed input retires one
edition in the event transaction. Restoring a page seeks within the affected
editions, by current role and due date or creation position. The authoritative
graph still validates every returned result. No notification is required.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal

from .store import Doc, canonical

if TYPE_CHECKING:
    from .view import View

SCHEMA = (
    "ALTER TABLE tasks ADD COLUMN settled INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX active_created ON tasks(created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX active_owned ON tasks(owner,created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX active_reviewed ON tasks(reviewer,created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX task_due ON tasks(due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
    "CREATE INDEX owner_due ON tasks(owner,due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
    "CREATE INDEX reviewer_due ON tasks(reviewer,due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
)
SUBSCRIPTIONS = (
    """CREATE TABLE editions(epoch INTEGER PRIMARY KEY, source TEXT NOT NULL, retired INTEGER REFERENCES events(seq)) STRICT""",
    "CREATE UNIQUE INDEX current_edition ON editions(source) WHERE retired IS NULL",
    "CREATE INDEX stale_editions ON editions(epoch) WHERE retired IS NOT NULL",
    "CREATE VIEW invalidated AS SELECT epoch FROM editions WHERE retired IS NOT NULL",
    """CREATE TABLE watched(task TEXT NOT NULL REFERENCES tasks(id), epoch INTEGER NOT NULL REFERENCES editions(epoch),
       owner TEXT NOT NULL, reviewer TEXT, created INTEGER NOT NULL, due INTEGER, PRIMARY KEY(task,epoch)) STRICT""",
    "CREATE INDEX awake_created ON watched(epoch,created,task)",
    "CREATE INDEX awake_owner_created ON watched(epoch,owner,created,task)",
    "CREATE INDEX awake_reviewer_created ON watched(epoch,reviewer,created,task)",
    "CREATE INDEX awake_due ON watched(epoch,due,task) WHERE due IS NOT NULL",
    "CREATE INDEX awake_owner_due ON watched(epoch,owner,due,task) WHERE due IS NOT NULL",
    "CREATE INDEX awake_reviewer_due ON watched(epoch,reviewer,due,task) WHERE due IS NOT NULL",
)
SOURCES = """direct(task,source) AS (
    SELECT s.id,'t.'||r.upstream FROM selected s CROSS JOIN requires r ON r.task=s.id
    UNION ALL SELECT s.id,'i.'||n.topic FROM selected s CROSS JOIN needs n ON n.task=s.id
)"""
BIND = """INSERT OR IGNORE INTO editions(source) SELECT DISTINCT source FROM direct"""
EDGES = """INSERT INTO watched(task,epoch,owner,reviewer,created,due)
         SELECT a.task,a.epoch,t.owner,t.reviewer,t.created,t.due FROM attached a JOIN tasks t ON t.id=a.task"""


def rebuild(db: sqlite3.Connection, *, existing: bool = False) -> None:
    """Single transaction on migration, including any previously stale proofs."""
    if existing:
        db.execute("DROP TABLE watched")
        db.execute("DROP TABLE invalidated")
    else:
        for statement in SCHEMA:
            db.execute(statement)
    for statement in SUBSCRIPTIONS:
        db.execute(statement)
    reconcile(db)


def reconcile(db: sqlite3.Connection) -> None:
    """Rebuild only the read projection, leaving every journal entry intact."""
    db.execute("DELETE FROM watched")
    db.execute("DELETE FROM editions")
    db.execute("UPDATE tasks SET settled=0 WHERE settled=1")
    # Keep external decision pins in the live-read set. Their freshness can
    # change independently of this database. Also exclude old self-reports.
    db.execute("""WITH RECURSIVE tree(root,id) AS (
        SELECT task,task FROM proofs WHERE verdict='pass' AND judge IS NOT NULL
        UNION SELECT d.root,r.upstream FROM tree d JOIN requires r ON r.task=d.id
    ), clean(root) AS (
        SELECT d.root FROM tree d JOIN tasks t ON t.id=d.id JOIN proofs base ON base.task=d.root
        LEFT JOIN proofs p ON p.task=t.id LEFT JOIN needs n ON n.task=t.id
        LEFT JOIN topics i ON i.id=n.topic LEFT JOIN mandates m ON m.task=t.id
        GROUP BY d.root HAVING min(t.input_pins='[]' AND t.hold IS NULL AND NOT t.cancelled
         AND m.cadence IS NULL AND p.judge IS NOT NULL AND p.verdict IS 'pass' AND t.owner IS NOT NULL AND p.author IS t.owner)=1
        AND max(max(t.seq,coalesce(i.seq,0),CASE WHEN d.id!=d.root THEN coalesce(p.reviewed,p.submitted,0) ELSE 0 END))=base.version
    ) UPDATE tasks SET settled=1 WHERE id IN clean""")
    base = (
        "WITH RECURSIVE selected(id) AS (SELECT id FROM tasks WHERE settled=1), "
        + SOURCES
    )
    db.execute(base + " " + BIND)
    db.execute(
        base
        + """, attached(task,epoch) AS (
        SELECT d.task,e.epoch FROM direct d JOIN editions e ON e.source=d.source AND e.retired IS NULL
        UNION SELECT r.task,a.epoch FROM attached a JOIN requires r ON r.upstream=a.task JOIN selected s ON s.id=r.task
    ) """
        + EDGES
    )


def change(db: sqlite3.Connection, source: str, seq: int) -> None:
    # One row regardless of the number of people, tasks or indirect readers.
    db.execute(
        "UPDATE editions SET retired=? WHERE source=? AND retired IS NULL",
        (seq, source),
    )


def reopen(db: sqlite3.Connection, name: str, seq: int) -> None:
    if db.execute(
        "UPDATE tasks SET settled=0 WHERE id=? AND settled=1", (name,)
    ).rowcount:
        prior = [
            x[0]
            for x in db.execute(
                "DELETE FROM watched WHERE task=? RETURNING epoch", (name,)
            )
        ]
        if prior:
            db.execute(
                """DELETE FROM editions WHERE epoch IN (SELECT value FROM json_each(?))
              AND NOT EXISTS(SELECT 1 FROM watched w WHERE w.epoch=editions.epoch)""",
                (canonical(prior),),
            )
    change(db, "t." + name, seq)


def review(db: sqlite3.Connection, name: str, seq: int) -> None:
    reopen(db, name, seq)
    # Copy the prerequisite editions in one batch, never replay the history.
    if db.execute(
        """UPDATE tasks SET settled=1 WHERE id=:name AND input_pins='[]'
       AND NOT EXISTS(SELECT 1 FROM mandates WHERE task=:name AND cadence IS NOT NULL)
       AND NOT EXISTS(SELECT 1 FROM requires r JOIN tasks up ON up.id=r.upstream
            WHERE r.task=:name AND up.settled=0)""",
        {"name": name},
    ).rowcount:
        base = "WITH selected(id) AS (SELECT :id), " + SOURCES
        db.execute(base + " " + BIND, {"id": name})
        db.execute(
            base
            + """, attached(task,epoch) AS (
            SELECT d.task,e.epoch FROM direct d JOIN editions e ON e.source=d.source AND e.retired IS NULL
            UNION SELECT r.task,w.epoch FROM requires r JOIN watched w ON w.task=r.upstream WHERE r.task=:id
        ) """
            + EDGES,
            {"id": name},
        )


CLOSED = ("verified", "cancelled")


def is_open(row: Doc) -> bool:
    """Final board decision, after current evidence, prerequisites and holds."""
    return row["status"] not in CLOSED


def may_be_open(alias: str) -> str:
    """Keyed form of active() for claims and notification membership.

    The task's current role is authoritative. A live pin still requires a
    separate evidence check for the exact board status.
    """
    return f"""{alias}.cancelled=0 AND ({alias}.settled=0 OR EXISTS(
        SELECT 1 FROM watched w CROSS JOIN editions e ON e.epoch=w.epoch
        WHERE w.task={alias}.id AND e.retired IS NOT NULL))"""


def active_claim(alias: str) -> str:
    """Reopening alone must not reclaim a path from another writer.

    Only the current owner's refresh beyond the old proof reactivates
    a watched claim. Ordinary unfinished assignments keep their claims.
    """
    return f"""{may_be_open(alias)} AND ({alias}.settled=0 OR EXISTS(
        SELECT 1 FROM proofs p JOIN seen s ON s.task=p.task
        WHERE p.task={alias}.id AND s.actor={alias}.owner AND s.version>p.version))"""


def active(
    wide: bool,
    *,
    window: Literal["created", "due", "newest", "recent"] = "created",
    complete: bool = False,
    indexed: bool = True,
    owner_only: bool = False,
) -> str:
    """Bound each arm before merging a page, or seek the caller's recent(target) keys."""
    roles = ("owner",) if owner_only else ("",) if wide else ("owner", "reviewer")
    due = window == "due"
    recent_only = window == "recent"
    sort = "due,id" if due else "created DESC" if window == "newest" else "created"
    fields = "due,id" if due else "id,created"
    # Complete readers either aggregate or order the final rows themselves.
    page = "" if complete or recent_only else f" ORDER BY {sort} LIMIT :limit"
    tasks = "recent r CROSS JOIN tasks ON id=r.target" if recent_only else "tasks"

    def seek(name: str) -> str:
        if due:
            return f"due IS NOT NULL AND (due,{name})>(:floor,:id) AND due<=:ceiling"
        return "created>:after"

    arms: list[str] = []
    for role in roles:
        scope = f"{role}=:actor AND " if role else ""
        unfinished = "settled=0 AND " if indexed else ""
        arms.append(f"""SELECT * FROM (SELECT {fields} FROM {tasks}
            WHERE {scope}{unfinished}cancelled=0 AND {seek("id")}{page})""")
        if not indexed:
            continue
        index = "awake_" + (role + "_" if role else "") + ("due" if due else "created")
        watches = (
            "recent r CROSS JOIN watched w ON w.task=r.target"
            if recent_only
            else f"watched w INDEXED BY {index}"
        )
        # A pass subscribes only while settled. Check current role and cancellation
        # at the task too. Multiple retired editions still yield one key.
        current = f"AND t.{role}=:actor" if role else ""
        # Put task first in DISTINCT. Matching DISTINCT and ORDER BY lists make
        # SQLite group the entire fan-out before limiting a deadline page.
        # LIMIT 1 keeps the PK recheck from becoming a join that sorts every
        # subscriber before the page cut (test_coordination_cost).
        key = "due" if due else "created"
        arms.append(f"""SELECT {fields} FROM (
            SELECT DISTINCT task AS id,{key} FROM {watches}
            WHERE epoch IN (SELECT epoch FROM invalidated) AND {scope}{seek("task")}
              AND EXISTS(SELECT 1 FROM tasks t WHERE t.id=w.task AND t.settled=1
                  AND t.cancelled=0 {current} LIMIT 1)
            {page})""")
    return " UNION ALL ".join(arms) + page


def open_tasks(
    v: View, *, owner: str | None = None, exempt_reported: bool = False
) -> tuple[str, Doc]:
    """Workspace identity query for aggregate and privileged readers in this snapshot.

    An invalidated subscription witnesses a change *after* the pass. Ordinary
    unfinished rows without an independent pass cannot be verified either.
    Other passes (notably live pins and their dependents) need the board's
    actual status. Validate those together, without hydrating all open work.
    """
    indexed = bool(v.meta["workflows"])
    params: Doc = {"after": 0, "actor": owner, "reports": exempt_reported}
    scope = "t.owner=:actor AND " if owner is not None else ""
    unfinished = "t.settled=0 AND " if indexed else ""
    check = f"""SELECT t.id FROM tasks t CROSS JOIN proofs p ON p.task=t.id
        WHERE {scope}{unfinished}t.cancelled=0 AND p.verdict='pass'
          AND (p.judge IS NOT NULL OR :reports) AND p.author=t.owner AND p.version>=t.seq"""
    params["excluded"] = canonical(
        v.excluded_passes(check, params, exempt_reported=exempt_reported)
    )
    keys = active(True, complete=True, indexed=indexed, owner_only=owner is not None)
    return (
        f"""SELECT id, created FROM ({keys})
            WHERE id NOT IN (SELECT value FROM json_each(:excluded))""",
        params,
    )
