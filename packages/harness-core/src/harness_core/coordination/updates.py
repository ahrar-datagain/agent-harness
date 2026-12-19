"""One event cursor per stream. Re-evaluate visibility at read and before delivery.

A notification contains no project text. Events are immutable, the queue is a
coalesced wake-up hint. Reading a hint never updates a task's application receipt.
"""

from __future__ import annotations

import json
import sqlite3

from .store import Doc, Store, actor_for_thread, key, positive, require
from .view import View, when

# Bound the *event window* first. Empty visible pages advance too. A dependency
# may point at a private task. Notify the consumer by its own name only.
IMPACT = """
WITH RECURSIVE window AS MATERIALIZED (
 SELECT seq,kind,target,actor,ts,
   CASE WHEN kind IN ('assign','topic') THEN json_extract(detail,'$.removed') END AS removed
 FROM events WHERE seq>:after AND seq<=:through
 ORDER BY seq LIMIT :size
), changed(seq,task) AS (
 SELECT w.seq,t.id FROM window w JOIN tasks t ON w.target=t.id
 WHERE w.kind NOT IN ('topic','settings','init','handover','accept','extend','label')
 UNION
 SELECT w.seq,n.task FROM window w JOIN needs n ON n.topic=w.target WHERE w.kind='topic'
 UNION
 SELECT w.seq,n.task FROM window w JOIN topics g ON g.id='goal.'||w.target AND g.origin='outcome'
 JOIN needs n ON n.topic=g.id WHERE w.kind IN ('correct','pause','resume','return','cancel','challenge','resolve')
 UNION
 SELECT c.seq,r.task FROM changed c JOIN requires r ON c.task=r.upstream
 JOIN window w ON w.seq=c.seq
 WHERE w.kind IN ('topic','ticket','assign','bind','correct','pause','resume','cancel','submit','review',
                  'plan','protect','reference','challenge','resolve','return','renew')
), affected(seq,recipient,task) AS (
 SELECT c.seq,t.owner,c.task FROM changed c JOIN tasks t ON t.id=c.task WHERE t.owner IS NOT NULL
 UNION ALL SELECT c.seq,t.reviewer,c.task FROM changed c JOIN tasks t ON t.id=c.task WHERE t.reviewer IS NOT NULL
 UNION ALL SELECT w.seq,t.editor,NULL FROM window w JOIN topics t ON w.target=t.id WHERE w.kind='topic' AND t.editor IS NOT NULL
 UNION ALL SELECT w.seq,:lead,NULL FROM window w
 UNION ALL SELECT w.seq,:next,NULL FROM window w WHERE :next IS NOT NULL AND w.kind IN ('handover','settings')
 UNION ALL SELECT w.seq,j.value,'' FROM window w JOIN json_each(w.removed) j
 UNION ALL SELECT w.seq,:me,NULL FROM window w WHERE w.kind IN ('accept','extend')
 UNION ALL SELECT w.seq,r.actor,NULL FROM window w CROSS JOIN routes r
            WHERE :relay AND w.kind IN ('accept','extend')
)
"""


# Identical current-membership check at selection, reservation and reporting.
# Only substitute a table alias from this module or delivery.py.
def member(alias: str) -> str:
    return f"""{alias}.actor NOT IN (SELECT actor FROM retired)
          AND ({alias}.actor IN (SELECT lead FROM project UNION SELECT successor FROM project)
            OR EXISTS(SELECT 1 FROM tasks WHERE owner={alias}.actor OR reviewer={alias}.actor)
            OR EXISTS(SELECT 1 FROM topics WHERE editor={alias}.actor))"""


def _args(v: View, after: int, limit: int, through: int | None = None) -> Doc:
    head = v.meta["updated"]
    end = head if through is None else positive(through, zero=True)
    require(positive(after, zero=True) <= end <= head, "cursor")
    return {
        "after": after,
        "size": positive(limit),
        "through": end,
        "lead": v.meta["lead"],
        "next": v.meta["successor"],
        "me": v.actor,
        "relay": False,
    }


def _cursor(db: sqlite3.Connection, args: Doc) -> int:
    return db.execute(
        """SELECT coalesce(max(seq),:after) FROM
        (SELECT seq FROM events WHERE seq>:after AND seq<=:through ORDER BY seq LIMIT :size)""",
        args,
    ).fetchone()[0]


def hint(v: View, after: int) -> tuple[bool, bool]:
    """Hints concern the current snapshot. The inbox owns ordered catch-up."""
    head = v.meta["updated"]
    if after == head:
        return False, False
    args = _args(v, after, 50)
    if head - after > args["size"]:
        # A long absence needs an explicit catch-up, not a crawl at one
        # historical event page per subsequent tool call.
        return True, True
    return v.wide or v.db.execute(
        IMPACT + "SELECT 1 FROM affected WHERE recipient=:me LIMIT 1", args
    ).fetchone() is not None, False


def changes(
    v: View, after: int = 0, limit: int = 50, through: int | None = None
) -> Doc:
    v.allowed()
    args = _args(v, after, limit, through)
    end = _cursor(v.db, args)
    if v.wide:
        query = """SELECT seq,kind,target,ts FROM events
          WHERE seq>:after AND seq<=:through ORDER BY seq LIMIT :size"""
    else:
        query = (
            IMPACT
            + """
         SELECT DISTINCT w.seq,CASE WHEN a.task='' THEN 'assignment_changed'
           WHEN w.kind IN ('accept','extend') THEN w.kind
           WHEN w.kind='topic' THEN 'input_changed'
           WHEN w.target=a.task THEN w.kind ELSE 'dependency_changed' END kind,
           CASE WHEN a.task='' THEN 'project' ELSE coalesce(a.task,w.target) END target,w.ts
         FROM affected a JOIN window w ON w.seq=a.seq WHERE a.recipient=:me ORDER BY w.seq,target"""
        )
    items = [
        {
            "position": r["seq"],
            "event": r["kind"],
            "subject": r["target"],
            "at": when(r["ts"]),
        }
        for r in v.db.execute(query, args)
    ]
    return {
        "events": items,
        "position": end,
        "through": args["through"],
        "more": end < args["through"],
    }


def history(v: View, task: str, after: int = 0, limit: int = 50) -> Doc:
    """Task-scoped notes. Never return another assignee's private review draft."""
    row = v.one(key(task))
    require(not row["blind"] and not row["gathering"], "assess_first")
    args = _args(v, after, limit)
    args["id"] = task
    args["size"] += 1
    entries: list[Doc] = []
    for event in v.db.execute(
        """SELECT seq,actor,kind,ts,detail FROM events
       WHERE target=:id AND seq>:after AND seq<=:through
       AND kind IN ('work','plan','protect','reference','challenge','answer','resolve','return','renew','assign','correct','ticket','progress','measure','dispute','investigate','submit','review','apply','pause','resume','cancel','finish','withdraw','release')
       ORDER BY seq LIMIT :size""",
        args,
    ):
        d = json.loads(event["detail"])
        entries.append(
            {
                "at": when(event["ts"]),
                "position": event["seq"],
                "actor": event["actor"],
                "event": event["kind"],
                **{
                    k: d[k]
                    for k in (
                        "note",
                        "result",
                        "source",
                        "counterexample",
                        "reconsider",
                        "reason",
                        "evidence",
                        "verdict",
                        "outcome",
                        "counts",
                        "recorded_by",
                        "retain_reason",
                        "receipt",
                        "version",
                        "objective",
                        "done_when",
                        "workflow",
                        "outcome_proof",
                        "metric",
                        "exposure",
                        "stance",
                        "trace",
                        "next_action",
                        "challenge",
                        "reply",
                        "last_pass",
                        "interfaces",
                        "integration",
                        "reference",
                        "contributes",
                        "timing",
                        "measurement",
                        "stage",
                        "revision",
                        "environment",
                    )
                    if k in d
                },
            }
        )
    more = len(entries) > limit
    if more:
        entries.pop()
    return {"events": entries, "next": entries[-1]["position"] if more else None}


def topic(v: View, subject: str) -> Doc:
    row = v.db.execute(
        """SELECT t.*,json_extract(e.detail,'$.contract') contract,
        json_extract(e.detail,'$.recorded_by') recorded_by,json_extract(e.detail,'$.evidence') evidence,
        json_extract(e.detail,'$.reconsider') reconsider FROM topics t JOIN events e ON e.seq=t.seq
        WHERE t.id=?""",
        (key(subject),),
    ).fetchone()
    require(
        row
        and (
            v.wide
            or row["editor"] == v.actor
            or v.db.execute(
                """SELECT 1 FROM needs n JOIN tasks t ON t.id=n.task
        WHERE n.topic=? AND (t.owner=? OR t.reviewer=?) AND NOT t.cancelled LIMIT 1""",
                (subject, v.actor, v.actor),
            ).fetchone()
        ),
        "not_assigned",
    )
    if row["origin"] in ("proposal", "decision", "constraint"):
        require(subject not in v.withheld({subject}), "assess_first")
    item = dict(row)
    if item["origin"] == "outcome":
        item["goal"] = json.loads(item["note"])
        item["note"] = item["goal"]["objective"]
        item["evidence"] = item["reconsider"] = None
    if item["contract"]:
        item["contract"] = json.loads(item["contract"])
    return {k: x for k, x in item.items() if x is not None or k == "editor"}


def peer(v: View, receiver: str) -> bool:
    """Only graph-related readers may steer one another while a write is held.

    The host still checks active delivery. This is not a permission to launch
    work or expand the approved recipients of private material.
    """
    if v.frozen and v.lead or v.actor == receiver:
        return False
    return bool(
        v.db.execute(
            """WITH selected AS (
        SELECT t.id,t.parent,t.owner,t.reviewer FROM sessions s JOIN tasks t ON s.task=t.id
        WHERE s.actor=:me AND (t.owner=:me OR t.reviewer=:me) AND NOT t.cancelled
    ), related(id) AS (
        SELECT id FROM selected
        UNION SELECT parent FROM selected WHERE parent IS NOT NULL
        UNION SELECT t.id FROM selected s JOIN tasks t ON t.parent=s.id
        UNION SELECT r.upstream FROM selected s JOIN requires r ON r.task=s.id
        UNION SELECT r.task FROM selected s JOIN requires r ON r.upstream=s.id
        UNION SELECT b.task FROM selected s JOIN needs a ON a.task=s.id JOIN needs b ON b.topic=a.topic
    )
    SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM retired WHERE actor IN (:me,:target))
    AND EXISTS(SELECT 1 FROM selected)
    AND (:target=:lead OR EXISTS(
        SELECT 1 FROM related r JOIN tasks t ON t.id=r.id
        WHERE NOT t.cancelled AND (t.owner=:target OR t.reviewer=:target)
    ))""",
            {"me": v.actor, "lead": v.meta["lead"], "target": receiver},
        ).fetchone()
    )


def format_delta(
    v: View, recipient: str, since: int, through: int, *, limit: int = 8
) -> str:
    """Concise, leak-screened, role-aware delta for authorized participants.

    Never exposes raw objective prose, private notes, or an author's conclusion
    to a blind independent reviewer.
    """
    if through <= since:
        return ""
    target_view = v if recipient == v.actor else View(v.store, v.db, recipient)
    try:
        target_view.allowed()
    except Exception:
        return ""
    page = changes(target_view, since, limit, through)
    events: list[Doc] = page["events"]
    if not events:
        return ""
    seen_pairs: list[str] = []
    for ev in events:
        label = f"{ev['event']} on {ev['subject']}"
        if label not in seen_pairs:
            seen_pairs.append(label)
        if len(seen_pairs) >= 5:
            break
    summary = ", ".join(seen_pairs)
    if page["more"] or len(events) > len(seen_pairs):
        summary += " (+more)"
    # Role-aware next hint: preserve blind-review separation for unassessed reviewers.
    needs_blind = False
    if not target_view.wide:
        needs_blind = bool(
            v.db.execute(
                """SELECT 1 FROM tasks t JOIN proofs p ON p.task=t.id
                LEFT JOIN review_notes n ON n.task=t.id AND n.submission=p.submitted AND n.actor=:me
                WHERE t.reviewer=:me AND t.cancelled=0 AND p.verdict IS NULL AND n.actor IS NULL LIMIT 1""",
                {"me": recipient},
            ).fetchone()
        )
    guidance = (
        "Assess independently before opening author notes, then run harness team inbox --ack."
        if needs_blind
        else "Run harness team inbox --ack then harness team brief."
    )
    return f"Harness delta (g{target_view.meta['generation']}, pos {since + 1}..{page['position']}): {summary}. {guidance}"


def auto_register(v: View, thread: str) -> bool:
    """Automatically bind an active T3 participant route without resending historical noise."""
    who, db = v.actor, v.db
    if not thread or not v.meta["host_project"] or actor_for_thread(thread) != who:
        return False
    inserted = db.execute(
        "INSERT OR IGNORE INTO routes(actor,thread) VALUES(?,?)", (who, thread)
    )
    if inserted.rowcount:
        # Anchor new auto-registered routes at the current head so historical noise is never re-sent.
        head = v.meta["updated"]
        db.execute(
            """INSERT INTO sessions(actor,announced,generation,hinted) VALUES(?,?,?,?)
            ON CONFLICT(actor) DO UPDATE SET announced=max(announced,excluded.announced),generation=excluded.generation""",
            (who, head, v.meta["generation"], head),
        )
        return True
    return False


def connect(store: Store, who: str, thread: str) -> None:
    require(actor_for_thread(thread) == who, "identity")
    with store.open(write=True) as db:
        v = View(store, db, who)
        v.allowed()
        require(v.meta["host_project"], "host_project")
        register(v, thread)


def register(v: View, thread: str, *, joined: int | None = None) -> None:
    """Bind the actual caller in the assignment transaction, without a network call."""
    who, db = v.actor, v.db
    require(actor_for_thread(thread) == who and v.meta["host_project"], "identity")
    if joined is not None:
        # Only a newly attested participant may start at its own join. There
        # are no earlier assignments to this first-time member.
        require(not v.meta["member"] and not v.wide, "assigned")
        db.execute(
            """INSERT INTO sessions(actor,announced,generation,hinted)
          VALUES(?,?,?,?) ON CONFLICT(actor) DO UPDATE SET announced=excluded.announced,
            generation=excluded.generation,hinted=excluded.hinted""",
            (who, joined, v.meta["generation"], joined),
        )
    registered = db.execute(
        "INSERT OR IGNORE INTO routes(actor,thread) VALUES(?,?)", (who, thread)
    )
    # Offer one catch-up hint only on first registration. An assignment
    # accepted through join starts at that receipt, never at project origin.
    db.execute(
        """INSERT OR IGNORE INTO outbox(actor,upto,status)
          SELECT ?,cursor,'ready' FROM relay
          WHERE ? AND cursor>coalesce((SELECT announced FROM sessions WHERE actor=?),0)""",
        (who, registered.rowcount, who),
    )


def acknowledgements(v: View, through: int) -> None:
    # Called only by an explicit receiver action. This is a notice receipt,
    # never evidence that an agent reviewed or applied a decision.
    require(0 <= through <= v.meta["updated"], "cursor")
    v.db.execute(
        """INSERT INTO sessions(actor,announced,generation) VALUES(?,?,?)
      ON CONFLICT(actor) DO UPDATE SET announced=max(announced,excluded.announced),generation=excluded.generation""",
        (v.actor, through, v.meta["generation"]),
    )
    v.db.execute("DELETE FROM outbox WHERE actor=? AND upto<=?", (v.actor, through))
    v.db.execute(
        """UPDATE outbox SET status='ready',batch=NULL,through=NULL,receipt=NULL,retry=0
                WHERE actor=? AND through<=?""",
        (v.actor, through),
    )


def inbox_page(
    store: Store,
    who: str,
    *,
    limit: int = 50,
    consume: bool = False,
    operator: bool = False,
) -> Doc:
    with store.open(write=consume) as db:
        v = View(store, db, who, operator=operator)
        current = db.execute(
            "SELECT announced FROM sessions WHERE actor=?", (who,)
        ).fetchone()
        data = changes(v, current[0] if current else 0, limit)
        data["generation"] = v.meta["generation"]
        if consume:
            acknowledgements(v, data["position"])
        return data


def prepare_outbox(v: View, limit: int) -> int:
    after = v.db.execute("SELECT cursor FROM relay").fetchone()[0]
    args = _args(v, after, limit)
    end = _cursor(v.db, args)
    if end == after:
        return end
    args["relay"] = True
    v.db.execute(
        IMPACT
        + """
        INSERT INTO outbox(actor,upto,status,next_retry_at)
        SELECT a.recipient,max(a.seq),'ready',0 FROM affected a
        JOIN window w ON w.seq=a.seq JOIN routes b ON b.actor=a.recipient
        LEFT JOIN sessions s ON s.actor=a.recipient
        LEFT JOIN retired old ON old.actor=a.recipient
        WHERE old.actor IS NULL AND a.recipient!=w.actor AND a.seq>coalesce(s.announced,0)
        GROUP BY a.recipient
        ON CONFLICT(actor) DO UPDATE SET upto=max(upto,excluded.upto),retry=0,next_retry_at=0,
            status=CASE WHEN outbox.status='deferred' OR
                 (outbox.status='steered' AND excluded.upto>outbox.through)
                 THEN 'ready' ELSE outbox.status END""",
        args,
    )
    v.db.execute("UPDATE relay SET cursor=?", (end,))
    return end


def coverage(v: View, rows: list[Doc] | None = None) -> Doc:
    """Routes and live commitments at this cut, excluding historical owners."""
    require(v.wide, "lead_only")
    if rows is None:
        rows = v.active_rows(0, 1, True)
    owners: set[str] = {v.meta["lead"]}
    if v.meta["successor"]:
        owners.add(v.meta["successor"])
    shared: dict[str, Doc] = {}
    reported = paused = returned = pending = 0
    for row in rows:
        if row["status"] in ("cancelled", "verified"):
            continue
        pending += len(row["job_ids"])
        paused += row["status"] == "paused"
        returned += row["status"] == "returned"
        reported += row["status"] == "reported"
        owners.update(who for who in (row["owner"], row["reviewer"]) if who)
        for m in row["needs"]:
            if m.get("editor"):
                owners.add(m["editor"])
            if m["origin"] in ("direction", "decision", "interface", "constraint"):
                shared[m["id"]] = {
                    k: m[k] for k in ("id", "origin", "seq", "note", "source")
                }
    # Include operator directions even when they are not yet attached.
    for entry in v.db.execute(
        "SELECT id,origin,seq,note,source FROM topics WHERE origin='direction' ORDER BY seq DESC"
    ):
        shared[entry["id"]] = dict(entry)
    unconnected: list[Doc] = []
    recipients: list[Doc] = []
    for item in v.db.execute(
        """SELECT a.value AS actor,l.label,r.actor IS NOT NULL connected,
          coalesce(q.status,'quiet') as delivery, q.upto as queued_through, q.through as attempted_through,
          q.receipt,coalesce(s.announced,0) as acknowledged_through
          FROM json_each(?) a LEFT JOIN labels l ON l.actor=a.value
          LEFT JOIN routes r ON r.actor=a.value LEFT JOIN retired o ON o.actor=a.value
          LEFT JOIN sessions s ON s.actor=a.value LEFT JOIN outbox q ON q.actor=a.value
          WHERE o.actor IS NULL ORDER BY a.value""",
        (json.dumps(sorted(owners)),),
    ):
        row = dict(item)
        if row.pop("connected"):
            recipients.append(row)
        else:
            unconnected.append({"actor": row["actor"], "label": row["label"]})
    return {
        "processed_through": v.db.execute("SELECT cursor FROM relay").fetchone()[0],
        "unresolved": pending,
        "paused": paused,
        "returned": returned,
        "reported": reported,
        "recipients": recipients,
        "unconnected": unconnected,
        "shared": sorted(shared.values(), key=lambda m: m["seq"], reverse=True),
    }


def _recipients(v: View, after: str, limit: int) -> list[Doc]:
    return [
        dict(r)
        for r in v.db.execute(
            f"""SELECT r.actor, l.label,
          coalesce(q.status,'quiet') as delivery, q.upto as queued_through, q.through as attempted_through,
          q.receipt,coalesce(s.announced,0) as acknowledged_through
          FROM routes r LEFT JOIN labels l ON l.actor=r.actor LEFT JOIN sessions s ON s.actor=r.actor
          LEFT JOIN outbox q ON q.actor=r.actor WHERE r.actor>? AND {member("r")} ORDER BY r.actor LIMIT ?""",
            (after, limit),
        )
    ]


def status(v: View, *, after: str = "", limit: int = 50) -> Doc:
    """Expose delivery coverage separately from read, application and proof."""
    v.allowed()
    require(v.wide, "lead_only")
    if after:
        key(after)
    require(positive(limit) < 2**63 - 1, "number")
    rows = _recipients(v, after, limit + 1)
    more = len(rows) > limit
    if more:
        rows.pop()
    return {
        "enabled": bool(v.meta["delivery"]),
        "position": v.meta["updated"],
        "processed_through": v.db.execute("SELECT cursor FROM relay").fetchone()[0],
        "recipients": rows,
        "next": rows[-1]["actor"] if more else None,
    }
