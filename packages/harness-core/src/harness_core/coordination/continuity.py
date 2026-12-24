"""Keep a verified incumbent working when a review date passes and manage verified standbys.

A check-in refreshes the review window without changing generation, jobs, claims,
approvals, assignments, or verified standby registration. A standby holds zero
execution or release authority until an orderly inspect -> accept handover.
"""

from __future__ import annotations

import json
import os

from . import delivery, threads
from .store import Doc, Store, actor_for_thread, canonical, digest, opaque, require
from .view import View, when


def _incumbent(v: View) -> None:
    require(v.lead and not v.operator, "lead_only")
    require(not v.meta["preparing"], "handover")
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
        "successor": v.meta["successor"],
        "standby": json.loads(v.meta.get("standby_meta") or "{}"),
        "next_review": when(v.meta["started"] + v.meta["term"]),
    }


def check_in(store: Store, who: str) -> Doc:
    """Preserve the same owner at an unattended boundary. Keeps verified standby intact."""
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
        ts = v.effective_now
        data = {
            "recorded_by": "lead",
            "reason": "Review date passed while incumbent remained active. Same generation retained.",
            "previous_due": previous,
            "run": run,
            "prior_position": m["updated"],
        }
        tag = digest(["check-in", m["instance"], m["generation"], previous])
        seq = db.execute(
            """INSERT INTO events(ts,actor,generation,kind,target,request,digest,detail)
          VALUES(?,?,?,'check-in','project',?,?,?)""",
            (ts, who, m["generation"], tag, digest(data), canonical(data)),
        ).lastrowid
        db.execute("UPDATE project SET started=?,last_clock=?,updated=?", (ts, ts, seq))
        return _summary(View(store, db, who), changed=True)


def standby(
    store: Store,
    who: str,
    *,
    thread: str | None = None,
    actor: str | None = None,
    clear: bool = False,
    operator: bool = False,
) -> Doc:
    """Register, verify, or clear a non-executing standby successor without waking it.

    A standby receives zero execution or release authority until it explicitly runs
    inspect and accept. Verifies host project and liveness when T3 binding is active.
    """
    require(sum([bool(thread), bool(actor), bool(clear)]) == 1, "fields")
    with store.open() as db:
        v = View(store, db, who, operator=operator)
        require(v.lead or v.operator, "lead_only")
        require(
            v.operator
            or not db.execute("SELECT 1 FROM retired WHERE actor=?", (who,)).fetchone(),
            "retired",
        )
        old = v.meta
        use_t3 = bool(thread and threads.enabled(v))
    candidate: str | None = None
    meta: Doc = {}
    if clear:
        candidate = None
        meta = {}
    elif thread is not None:
        candidate = actor_for_thread(thread)
        require(candidate != old["lead"], "successor")
        if use_t3:
            proof = delivery.client(store, old["host_project"])(
                {
                    "purpose": "standby",
                    "inspect": True,
                    "projectId": old["host_project"],
                    "threadId": thread,
                }
            )
            require(
                proof.get("actor") == candidate
                and proof.get("projectId") == old["host_project"],
                "thread_origin",
            )
            meta = {
                "verified": True,
                "provider": proof.get("provider"),
                "model": proof.get("model"),
                "status": proof.get("status"),
                "thread_hash": digest(thread),
            }
        else:
            meta = {"verified": False, "thread_hash": digest(thread)}
    else:
        assert actor is not None
        candidate = opaque(actor)
        require(candidate != old["lead"], "successor")
        meta = {"verified": False}

    with store.open(write=True) as db:
        v = View(store, db, who, operator=operator)
        require(v.lead or v.operator, "lead_only")
        m = v.meta
        require(
            m["instance"] == old["instance"] and m["generation"] == old["generation"],
            "changed",
        )
        if candidate is not None:
            require(candidate != m["lead"], "successor")
            require(
                not db.execute(
                    "SELECT 1 FROM retired WHERE actor=?", (candidate,)
                ).fetchone(),
                "retired",
            )
            meta["verified_at"] = v.effective_now
        ts = v.effective_now
        data = {
            "recorded_by": "operator" if v.operator else "lead",
            "successor": candidate,
            "standby": meta,
            "clear": clear,
        }
        tag = digest(
            ["standby", m["instance"], m["generation"], candidate, m["updated"]]
        )
        seq = db.execute(
            """INSERT INTO events(ts,actor,generation,kind,target,request,digest,detail)
          VALUES(?,?,?,'standby','project',?,?,?)""",
            (ts, who, m["generation"], tag, digest(data), canonical(data)),
        ).lastrowid
        if m["workflows"] and m["successor"]:
            db.execute(
                """INSERT INTO prior_access SELECT ?,updated FROM project WHERE singleton=1
                ON CONFLICT(actor) DO UPDATE SET through=excluded.through""",
                (m["successor"],),
            )
        if clear:
            db.execute(
                "UPDATE project SET successor=NULL,standby_meta='{}',preparing=0,last_clock=?,updated=?",
                (ts, seq),
            )
        else:
            db.execute(
                "UPDATE project SET successor=?,standby_meta=?,last_clock=?,updated=?",
                (candidate, canonical(meta), ts, seq),
            )
        fresh = View(store, db, who, operator=operator)
        return {
            "generation": fresh.meta["generation"],
            "position": fresh.meta["updated"],
            "successor": fresh.meta["successor"],
            "standby": json.loads(fresh.meta.get("standby_meta") or "{}"),
            "release_authority_transferred": False,
        }
