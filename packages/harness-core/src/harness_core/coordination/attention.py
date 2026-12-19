"""Short, role-scoped reads for resumption, impact and time-sensitive decisions.

All outputs are projections of the same transaction. The deadline cursor is the
last key inspected, even when a whole page has since been verified.
"""

from __future__ import annotations

from collections import Counter

from . import focus
from .board import STEPS
from .store import Doc, key, positive, require
from .view import View, when

CLOSED = ("verified", "cancelled")


def gaps(t: Doc, meta: Doc) -> list[str]:
    if t["status"] in CLOSED:
        return []
    flags: list[str] = []
    if t["overdue"]:
        flags.append("overdue")
    if t["due_soon"]:
        flags.append("due_soon")
    if t["questions"]:
        flags.append("open_objection")
    if not t["owner"] or t["owner_retired"]:
        flags.append("needs_owner")
    if (t["workflow"] or meta["review_required"]) and (
        not t["reviewer"] or t["judge_retired"]
    ):
        flags.append("needs_reviewer")
    if t.get("review_exposure") == "informed" and t["status"] == "review":
        flags.append("informed_review")
    if not t["workflow"]:
        flags.append("unprotected")
    if t["no_recent_evidence"]:
        flags.append("no_recent_evidence")
    if t["status"] == "reported":
        flags.append("unverified")
    if t["read_at"] == t["version"] and not t["applied"]:
        flags.append("not_applied")
    if t.get("note_stale"):
        flags.append("prior_update")
    if (
        t.get("sample")
        and t["sample"]["version"] == t["version"]
        and not t["sample"]["met"]
    ):
        flags.append("target_missed")
    return flags


def summary(rows: list[Doc], meta: Doc) -> Doc:
    open_tasks = [t for t in rows if t["status"] not in CLOSED]
    return {
        "scope": "visible_tasks_on_this_page",
        "total": len(rows),
        "status": dict(Counter(t["status"] for t in rows)),
        "open": len(open_tasks),
        "attention": dict(Counter(flag for t in open_tasks for flag in gaps(t, meta))),
        "with_ticket": sum(bool(t["ticket"] or t.get("linked_issue")) for t in rows),
        "with_live_ticket_guard": sum(bool(t["ticket"]) for t in rows),
        "with_dependencies": sum(bool(t["needs"] or t["after"]) for t in rows),
        "with_parent": sum(bool(t["parent"]) for t in rows),
        "with_reviewer": sum(
            bool(t["reviewer"] and not t["judge_retired"]) for t in rows
        ),
        "with_current_proof": sum(bool(t["current_proof"]) for t in rows),
        "protected": sum(bool(t["workflow"]) for t in rows),
        "cleanup_responsibilities": sum(t["workflow"] == "cleanup" for t in open_tasks),
        "jobs_to_reconcile": sum(len(t["job_ids"]) for t in rows),
    }


def concise(t: Doc, meta: Doc) -> Doc:
    state = t["status"]
    return {
        "id": t["id"],
        "version": t["version"],
        "status": state,
        "workflow": t["workflow"],
        "source": t.get("source"),
        "objective": t["objective"],
        "done_when": t["done_when"],
        "ticket": t["ticket"],
        "linked_issue": t.get("linked_issue"),
        "linked_revision": t.get("linked_revision"),
        "owner": t["owner"],
        "owner_label": t["owner_label"],
        "reviewer": t["reviewer"],
        "reviewer_label": t["reviewer_label"],
        "due": t["due"],
        "last_activity": when(t["last_activity"]),
        "attention": gaps(t, meta),
        "next": t["next_action"] or STEPS[state],
        "update": None if t.get("note_stale") else t["note"],
        "evidence": t["evidence"] if t["current_proof"] else t.get("returned_evidence"),
        "jobs": t["job_ids"],
        "open_questions": [q["opened"] for q in t["questions"]],
        "waiting": t["waiting"],
        "stage": None if t.get("note_stale") else t["stage"],
        "sample": t.get("sample"),
        "inputs": {i["id"]: i["seq"] for i in t["needs"]},
    }


def snapshot(v: View, position: int | None) -> Doc:
    state = v.overview()
    if position is not None:
        require(state["position"] == positive(position), "changed")
    if v.wide:
        state["needs_successor"] = not v.meta["successor"]
        state["transfer_soon"] = (
            v.now + v.meta.get("notice_hours", 1) * 3600
            >= v.meta["started"] + v.meta["term"]
        )
    return state


def assignments(v: View, *, since: int | None = None, limit: int = 50) -> Doc:
    """Discover one's own work without knowing an id or changing the selected task.

    Seek the latest entries of both role indexes. Promote recent grants and
    corrections on older tasks even when the recipient has many open items.
    A long absence still goes through the paginated inbox and catch-up.
    """
    v.allowed()
    require(v.meta["workflows"], "upgrade")
    head = v.meta["updated"]
    start = max(0, head - 50, since or 0)
    window = v.db.execute(
        """WITH recent AS MATERIALIZED (
      SELECT target,max(seq) changed FROM events WHERE seq>:start AND seq<=:head
        AND kind IN ('assign','bind','plan','work','correct','reference','pause','resume','return','renew',
            'submit','review','challenge','answer','resolve','ticket')
        GROUP BY target
    ), mine AS (
      SELECT * FROM (SELECT id,created FROM tasks INDEXED BY active_owned
        WHERE owner=:me AND settled=0 AND cancelled=0 ORDER BY created DESC LIMIT :take)
      UNION ALL SELECT * FROM (SELECT id,created FROM tasks INDEXED BY active_reviewed
        WHERE reviewer=:me AND settled=0 AND cancelled=0 ORDER BY created DESC LIMIT :take)
      UNION ALL SELECT * FROM (SELECT DISTINCT task AS id,created FROM watched INDEXED BY awake_owner_created
        WHERE epoch IN (SELECT epoch FROM invalidated) AND owner=:me ORDER BY created DESC LIMIT :take)
      UNION ALL SELECT * FROM (SELECT DISTINCT task AS id,created FROM watched INDEXED BY awake_reviewer_created
        WHERE epoch IN (SELECT epoch FROM invalidated) AND reviewer=:me ORDER BY created DESC LIMIT :take)
      UNION ALL SELECT t.id,t.created FROM recent r CROSS JOIN tasks t ON t.id=r.target
        WHERE (t.owner=:me OR t.reviewer=:me) AND t.cancelled=0 AND (t.settled=0 OR EXISTS(
            SELECT 1 FROM watched w JOIN invalidated i ON i.epoch=w.epoch WHERE w.task=t.id))
    ) SELECT id FROM mine LEFT JOIN recent ON target=id GROUP BY id
     ORDER BY coalesce(max(changed),0) DESC, max(created) DESC LIMIT :take""",
        {"start": start, "head": head, "me": v.actor, "take": positive(limit) + 1},
    ).fetchall()
    ids = [x[0] for x in window[:limit]]
    records = {t["id"]: t for t in v.selected(ids)}
    items: list[Doc] = []
    for name in ids:
        t = records[name]
        role = "owner" if t["owner"] == v.actor else "reviewer"
        items.append(
            {
                "id": name,
                "version": t["version"],
                "status": t["status"],
                "role": role,
                "read_only": role == "reviewer" or t["read_only"],
            }
        )
    return {
        "generation": v.meta["generation"],
        "position": head,
        "current": v.current(),
        "assignments": items,
        "more": len(window) > limit or (since is not None and since < start),
        "next": "Use team refresh TASK to select. Check team catch-up and inbox for all work, including reopened results.",
    }


def catch_up(v: View, after: int, limit: int, position: int | None = None) -> Doc:
    meta = snapshot(v, position)
    page = v.board(after, limit, active=True)
    rows = page["tasks"]
    return {
        **meta,
        "health": page["health"],
        "current": page["current"],
        "work": [concise(t, meta) for t in rows if t["status"] not in CLOSED],
        "next": page["next"],
    }


def impact(
    v: View, subject: str, cursor: str, limit: int, position: int | None = None
) -> Doc:
    from .updates import topic

    meta = snapshot(v, position)
    shared = topic(v, key(subject))
    if cursor:
        key(cursor)
    require(positive(limit) < 2**63 - 1, "number")
    # Do not let a publisher enumerate private owners or tasks. A contributor
    # sees the same subset as their own board, including on subsequent pages.
    # Bound visibility before filtering a sparse topic. A page may be empty
    # with a continuation, without walking another team's subscriptions.
    params = {"source": subject, "cursor": cursor, "me": v.actor, "take": limit + 1}
    if v.wide:
        sql = """SELECT task,1 FROM needs INDEXED BY by_topic WHERE topic=:source
               AND task>:cursor ORDER BY task LIMIT :take"""
    else:
        sql = """WITH mine AS MATERIALIZED (
            SELECT * FROM (SELECT id FROM tasks WHERE owner=:me AND cancelled=0 AND id>:cursor ORDER BY id LIMIT :take)
            UNION ALL
            SELECT * FROM (SELECT id FROM tasks WHERE reviewer=:me AND cancelled=0 AND id>:cursor ORDER BY id LIMIT :take)
            ORDER BY id LIMIT :take)
            SELECT m.id,n.topic IS NOT NULL FROM mine m
            LEFT JOIN needs n ON n.task=m.id AND n.topic=:source ORDER BY m.id"""
    window = v.db.execute(sql, params).fetchall()
    ids = [x[0] for x in window[:limit] if x[1]]
    records = {t["id"]: t for t in v.selected(ids)}
    consumers: list[Doc] = []
    for name in ids:
        t = records[name]
        if t["cancelled"]:
            continue
        current = t["read_at"] == t["version"]
        applied = current and bool(t["applied"])
        consumers.append(
            {
                **concise(t, meta),
                "refreshed": current,
                "applied": applied,
                "disputed": bool(
                    current and not applied and t["disposition"] or t["questions"]
                ),
                "applied_how": t["disposition"] if applied else None,
                "combined_test": t["integration"].get(subject)
                if t["current_proof"] and t["integration"]
                else None,
                "verified": t["status"] == "verified",
            }
        )
    return {
        **meta,
        "topic": shared,
        "scope": "visible_direct_consumers",
        "consumers": consumers,
        "next": window[limit - 1][0] if len(window) > limit else None,
    }


def due_window(
    v: View, earliest: int, latest: int, limit: int, after_id: str = ""
) -> list[tuple[int, str]]:
    params = {
        "actor": v.actor,
        "floor": earliest,
        "ceiling": latest,
        "id": after_id,
        "limit": limit,
    }

    def arm(role: str | None) -> str:
        condition = f"{role}=:actor AND " if role else ""
        if v.meta["workflows"]:
            condition += "settled=0 AND "
        return (
            """SELECT * FROM (SELECT due,id FROM tasks WHERE """
            + condition
            + """
           due IS NOT NULL AND cancelled=0 AND (due,id)>(:floor,:id)
           AND due<=:ceiling ORDER BY due,id LIMIT :limit)"""
        )

    sql = (
        arm(None)
        if v.wide
        else arm("owner")
        + " UNION ALL "
        + arm("reviewer")
        + " ORDER BY due,id LIMIT :limit"
    )
    if v.meta["workflows"]:
        sql = focus.active(sql, v.wide, due=True)
    return [(row["due"], row["id"]) for row in v.db.execute(sql, params)]


def deadlines(
    v: View,
    cursor: str,
    limit: int,
    position: int | None = None,
    within: int | None = None,
) -> Doc:
    meta = snapshot(v, position)
    hours = meta["notice_hours"] if within is None else positive(within, zero=True)
    require(
        positive(limit) < 2**63 - 1 and v.now + 3600 * hours <= 253402300799, "number"
    )
    floor = -62135596801
    after = ""
    if cursor:
        epoch, _, name = cursor.partition(":")
        floor, after = int(epoch), key(name)
    end = v.now + 3600 * hours
    page = due_window(v, floor, end, limit + 1, after)
    scoped = {t["id"]: t for t in v.selected([name for _, name in page[:limit]])}
    alerts: list[Doc] = []
    for due, name in page[:limit]:
        t = scoped[name]
        if t["status"] in CLOSED:
            continue
        alerts.append(
            {
                **concise(t, meta),
                "remaining_seconds": due - v.now,
                "escalate_to": meta["lead"] if t["overdue"] else None,
            }
        )
    return {
        **meta,
        "until": when(end),
        "alerts": alerts,
        "examined": min(limit, len(page)),
        "next": f"{page[limit - 1][0]}:{page[limit - 1][1]}"
        if len(page) > limit
        else None,
    }


def crossings(v: View, last: int | None) -> tuple[bool, bool]:
    """Two indexed existence probes. Exact verification remains a paged read."""
    if last is None or v.now <= last:
        return False, False
    window = v.meta.get("notice_hours", 1) * 3600
    return (
        bool(due_window(v, last, v.now - 1, 1)),
        bool(due_window(v, last + window + 1, v.now + window, 1)),
    )
