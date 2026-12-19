"""Keep a verified incumbent working when a review date has no receiver.

A check-in is a new review window, not a transfer or a fresh grant. Jobs,
claims, approvals, assignments, and generation keep their exact identities.
"""

from __future__ import annotations

import os

from . import delivery, threads
from .store import Doc, Store, actor_for_thread, canonical, digest, opaque, require
from .view import View, when


def _incumbent(v: View) -> None:
    require(v.lead and not v.operator, "lead_only")
    require(not v.clock_wrong, "clock_changed")
    require(not v.meta["preparing"] and not v.meta["successor"], "handover")
    require(threads.enabled(v), "project_threads")
    require(
        not v.db.execute("SELECT 1 FROM retired WHERE actor=?", (v.actor,)).fetchone(),
        "retired",
    )


def _summary(v: View, *, changed: bool) -> Doc:
    return {
        "generation": v.meta["generation"],
        "position": v.meta["updated"],
        "state": "active",
        "changed": changed,
        "current": v.current(),
        "next_review": when(v.meta["started"] + v.meta["term"]),
    }


def check_in(store: Store, who: str) -> Doc:
    """Preserve the same owner at an unattended boundary. No terminal impersonation."""
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    require(thread and actor_for_thread(thread) == who, "identity")
    with store.open() as db:
        v = View(store, db, who)
        _incumbent(v)
        if not v.due:
            return _summary(v, changed=False)
        old = v.meta
    # Contact only the pinned local transport, outside the write transaction.
    proof = delivery.client(store, old["host_project"])(
        {
            "purpose": "lead",
            "inspect": True,
            "projectId": old["host_project"],
            "threadId": thread,
        }
    )
    require(
        proof.get("actor") == who and proof.get("projectId") == old["host_project"],
        "thread_origin",
    )
    run = opaque(proof.get("run"))
    with store.open(write=True) as db:
        v = View(store, db, who)
        _incumbent(v)
        m = v.meta
        require(
            all(
                m[k] == old[k]
                for k in ("instance", "generation", "term", "host_project")
            ),
            "changed",
        )
        if not v.due:
            return _summary(v, changed=False)
        require(m["started"] == old["started"], "changed")
        previous = m["started"] + m["term"]
        data = {
            "recorded_by": "lead",
            "reason": "Review date passed without a successor. Existing lead confirmed active.",
            "previous_due": previous,
            "run": run,
            "prior_position": m["updated"],
        }
        tag = digest(["check-in", m["instance"], m["generation"], previous])
        seq = db.execute(
            """INSERT INTO events(ts,actor,generation,kind,target,request,digest,detail)
          VALUES(?,?,?,'check-in','project',?,?,?)""",
            (v.now, who, m["generation"], tag, digest(data), canonical(data)),
        ).lastrowid
        db.execute(
            "UPDATE project SET started=?,last_clock=?,updated=?", (v.now, v.now, seq)
        )
        return _summary(View(store, db, who), changed=True)
