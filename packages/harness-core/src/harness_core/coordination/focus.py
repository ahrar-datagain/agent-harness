"""Index unfinished work without a write to each subscriber on an input change.

The work graph remains authoritative. Only independent passes without dynamic
external decision pins can leave the attention queue. Store their direct input
edges with the proof version. One changed input wakes every affected result at
read time. Old input markers disappear with their last affected subscriber.
"""

from __future__ import annotations

import sqlite3

from .store import canonical

SCHEMA = (
    "ALTER TABLE tasks ADD COLUMN settled INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX active_created ON tasks(created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX active_owned ON tasks(owner,created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX active_reviewed ON tasks(reviewer,created) WHERE settled=0 AND cancelled=0",
    "CREATE INDEX task_due ON tasks(due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
    "CREATE INDEX owner_due ON tasks(owner,due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
    "CREATE INDEX reviewer_due ON tasks(reviewer,due,id) WHERE due IS NOT NULL AND cancelled=0 AND settled=0",
    """CREATE TABLE watched(task TEXT NOT NULL REFERENCES tasks(id),source TEXT NOT NULL,
          version INTEGER NOT NULL, PRIMARY KEY(task,source)) STRICT""",
    "CREATE INDEX consumers ON watched(source,version,task)",
    "CREATE TABLE invalidated(source TEXT PRIMARY KEY,seq INTEGER NOT NULL) STRICT",
)
# Recursion follows only invalidated proofs, not every previous assignment.
CHANGED = """WITH RECURSIVE reopened(id) AS (
    SELECT w.task FROM invalidated i CROSS JOIN watched w ON w.source=i.source AND w.version<i.seq
    UNION
    SELECT w.task FROM reopened r JOIN watched w ON w.source='t.'||r.id
) """
EDGES = """INSERT INTO watched(task,source,version)
     SELECT q.id,'t.'||r.upstream,p.version FROM selected q
       JOIN proofs p ON p.task=q.id JOIN requires r ON r.task=q.id
     UNION ALL SELECT q.id,'i.'||n.topic,p.version FROM selected q
       JOIN proofs p ON p.task=q.id JOIN needs n ON n.task=q.id"""


def rebuild(db: sqlite3.Connection) -> None:
    """Single transaction on migration, including any previously stale proofs."""
    for statement in SCHEMA:
        db.execute(statement)
    reconcile(db)


def reconcile(db: sqlite3.Connection) -> None:
    """Reconstruct only the read index from primary rows in a single transaction."""
    db.execute("DELETE FROM watched")
    db.execute("DELETE FROM invalidated")
    db.execute("UPDATE tasks SET settled=0 WHERE settled=1")
    db.execute("""WITH RECURSIVE dynamic(id) AS (
        SELECT id FROM tasks WHERE input_pins!='[]'
        UNION SELECT task FROM mandates WHERE cadence IS NOT NULL
        UNION SELECT task FROM proofs WHERE judge IS NULL AND verdict='pass'
        UNION SELECT r.task FROM dynamic d JOIN requires r ON r.upstream=d.id
    ) UPDATE tasks SET settled=1 WHERE cancelled=0 AND hold IS NULL AND id NOT IN dynamic
      AND id IN (SELECT task FROM proofs WHERE verdict='pass' AND judge IS NOT NULL)
      AND seq<=(SELECT version FROM proofs WHERE task=tasks.id)""")
    db.execute("WITH selected(id) AS (SELECT id FROM tasks WHERE settled=1) " + EDGES)
    db.execute("""INSERT INTO invalidated
       SELECT 'i.'||t.id,t.seq FROM topics t JOIN watched w ON w.source='i.'||t.id
         WHERE w.version<t.seq GROUP BY t.id
       UNION ALL
       SELECT 't.'||t.id,max(t.seq,coalesce(p.reviewed,p.submitted,0)) FROM tasks t
         JOIN watched w ON w.source='t.'||t.id LEFT JOIN proofs p ON p.task=t.id
         WHERE w.version<max(t.seq,coalesce(p.reviewed,p.submitted,0)) GROUP BY t.id""")


def change(db: sqlite3.Connection, source: str, seq: int) -> None:
    db.execute(
        """INSERT INTO invalidated(source,seq)
         SELECT :source,:seq WHERE EXISTS (
            SELECT 1 FROM watched WHERE source=:source AND version<:seq)
         ON CONFLICT(source) DO UPDATE SET seq=excluded.seq""",
        {"source": source, "seq": seq},
    )


def reopen(db: sqlite3.Connection, name: str, seq: int) -> None:
    if db.execute(
        "UPDATE tasks SET settled=0 WHERE id=? AND settled=1", (name,)
    ).rowcount:
        prior = [
            x[0]
            for x in db.execute(
                "DELETE FROM watched WHERE task=? RETURNING source", (name,)
            )
        ]
        if prior:
            db.execute(
                """DELETE FROM invalidated WHERE source IN (SELECT value FROM json_each(?))
              AND NOT EXISTS(SELECT 1 FROM watched w WHERE w.source=invalidated.source AND w.version<invalidated.seq)""",
                (canonical(prior),),
            )
    change(db, "t." + name, seq)


def review(db: sqlite3.Connection, name: str, seq: int) -> None:
    reopen(db, name, seq)
    # External decisions have their own permission and invalidation clock.
    # Preserve the live read for them and all transitive consumers.
    if db.execute(
        """UPDATE tasks SET settled=1 WHERE id=:name AND input_pins='[]'
       AND NOT EXISTS(SELECT 1 FROM mandates WHERE task=:name AND cadence IS NOT NULL)
       AND NOT EXISTS(SELECT 1 FROM requires r JOIN tasks up ON up.id=r.upstream
            WHERE r.task=:name AND up.settled=0)""",
        {"name": name},
    ).rowcount:
        db.execute("WITH selected(id) AS (SELECT ?) " + EDGES, (name,))


def active(sql: str, wide: bool, *, due: bool = False, complete: bool = False) -> str:
    """Merge a bounded active page with only the re-opened part of the graph."""
    key = "due,id" if due else "created"
    role = "" if wide else "AND (t.owner=:actor OR t.reviewer=:actor)"
    where = (
        "AND (t.due,t.id)>(:floor,:id) AND t.due<=:ceiling"
        if due
        else "AND t.created>:after"
    )
    extra = "t.due,t.id" if due else "t.id,t.created"
    limit = "" if complete else " LIMIT :limit"
    return (
        CHANGED
        + f"""SELECT * FROM ({sql}) UNION ALL SELECT {extra} FROM reopened r
          CROSS JOIN tasks t ON t.id=r.id WHERE t.cancelled=0 AND t.settled=1 {role} {where}
          ORDER BY {key}{limit}"""
    )
