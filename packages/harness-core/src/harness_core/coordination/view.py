"""Read the current graph, scoped by assignment. History is never replayed to resume."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from .store import Doc, Store, canonical, key, positive, require

# Compute revisions from authoritative inputs at read time. A publication is one
# write regardless of subscriber count. Include a task's direct prerequisites as
# roots too, so we can independently check their proof against all their inputs.
# A late proof of an ancestor changes every dependent stamp, never its siblings'.
_GRAPH = """
WITH RECURSIVE page(id) AS MATERIALIZED ({select_ids}),
roots(id) AS (
 SELECT id FROM page UNION SELECT r.upstream FROM page CROSS JOIN requires r ON r.task=page.id
),
reach(root,id) AS (
 SELECT id,id FROM roots UNION
 SELECT g.root,d.upstream FROM reach g JOIN requires d ON d.task=g.id
),
versions(id,version) AS (
 SELECT r.root, max(max(t.seq,coalesce(f.seq,0),
    CASE WHEN r.id!=r.root THEN coalesce(p.reviewed,p.submitted,0) ELSE 0 END))
 FROM reach r JOIN tasks t ON t.id=r.id LEFT JOIN needs u ON u.task=t.id
 LEFT JOIN topics f ON f.id=u.topic LEFT JOIN proofs p ON p.task=t.id
 GROUP BY r.root
),
ready(id,version,proved) AS MATERIALIZED (
 SELECT v.id,v.version,coalesce(p.version=v.version AND p.verdict='pass'
    AND t.hold IS NULL AND NOT t.cancelled,0)
 FROM versions v JOIN tasks t ON t.id=v.id LEFT JOIN proofs p ON p.task=v.id
),
blocked(task,waiting) AS MATERIALIZED (
 SELECT r.task,json_group_array(r.upstream) FROM page
 CROSS JOIN requires r ON r.task=page.id
 CROSS JOIN ready a ON a.id=r.upstream
 WHERE a.proved=0 GROUP BY r.task
)
SELECT t.*,coalesce(b.waiting,'[]') waiting,v.version,v.proved,p.version proof_version,p.author,p.submitted,p.reviewed,
       retired.actor IS NOT NULL owner_retired, retired_judge.actor IS NOT NULL judge_retired,
       writer_label.label owner_label, judge_label.label reviewer_label,
       released.task IS NOT NULL claims_released,
       p.result,p.evidence,p.verdict,p.judge,p.reason,s.version read_at,s.applied,s.disposition,
       json_extract(ch.detail,'$.reason') change_reason,json_extract(ch.detail,'$.recorded_by') change_origin,
       json_extract(pr.detail,'$.counts') counts, ch.kind change_kind,
       a.version note_version,a.note,a.kind note_kind,a.evidence note_evidence,
       a.counterexample,a.reconsider,a.seq note_seq,
       n.assessment,n.counterexample review_counter,n.reconsider review_reconsider
 FROM page JOIN tasks t ON t.id=page.id JOIN ready v ON v.id=t.id
 LEFT JOIN blocked b ON b.task=t.id
 LEFT JOIN retired ON retired.actor=t.owner
 LEFT JOIN retired retired_judge ON retired_judge.actor=t.reviewer
 LEFT JOIN released ON released.task=t.id
 LEFT JOIN labels writer_label ON writer_label.actor=t.owner
 LEFT JOIN labels judge_label ON judge_label.actor=t.reviewer
 LEFT JOIN proofs p ON p.task=t.id
 JOIN events ch ON ch.seq=t.seq
 LEFT JOIN events pr ON pr.seq=p.submitted
 LEFT JOIN seen s ON s.actor=t.owner AND s.task=t.id
 LEFT JOIN activity a ON a.task=t.id
 LEFT JOIN review_notes n ON n.task=t.id AND n.submission=p.submitted AND n.actor=coalesce(p.judge,t.reviewer)
 ORDER BY t.created
"""


def when(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


class View:
    def __init__(
        self,
        store: Store,
        db: sqlite3.Connection,
        actor: str,
        *,
        operator: bool = False,
    ):
        self.store = store
        self.db = db
        self.actor = actor
        self.operator = operator
        self.meta: Doc = dict(
            db.execute(
                """SELECT project.*,l.label AS lead_name,n.label AS successor_name,EXISTS(
              SELECT 1 FROM tasks WHERE owner=:actor UNION ALL
              SELECT 1 FROM tasks WHERE reviewer=:actor UNION ALL
              SELECT 1 FROM topics WHERE editor=:actor
            ) AS member FROM project LEFT JOIN labels l ON l.actor=project.lead
            LEFT JOIN labels n ON n.actor=project.successor WHERE project.singleton=1""",
                {"actor": actor},
            ).fetchone()
        )
        self.now = store.now()
        self.lead = self.meta["lead"] == actor
        self.wide = operator or self.lead or actor == self.meta["successor"]
        self.due = self.now >= self.meta["started"] + self.meta["term"]
        self.clock_wrong = self.now < self.meta["last_clock"]
        self.frozen = self.clock_wrong or self.due or bool(self.meta["preparing"])

    def allowed(self) -> None:
        require(self.wide or self.meta["member"], "not_assigned")

    def overview(self) -> Doc:
        self.allowed()
        m = self.meta
        return {
            "workspace": m["name"],
            "actor": self.actor,
            "generation": m["generation"],
            "lead": m["lead"],
            "lead_label": m["lead_name"],
            "successor": m["successor"] if self.wide else None,
            "successor_label": m["successor_name"] if self.wide else None,
            "state": "clock_changed"
            if self.clock_wrong
            else "transfer_due"
            if self.due
            else "preparing"
            if self.frozen
            else "active",
            "observed_at": when(self.now),
            "since": when(m["started"]),
            "due": when(m["started"] + m["term"]),
            "position": m["updated"],
            "term_hours": m["term"] / 3600,
            "routing": m["routing"],
            "review_required": bool(m["review"]),
            "model": m["model"],
            "provider": m.get("provider"),
            "model_options": json.loads(m.get("model_options", "{}")),
            "budget": m["budget"],
            "delivery": bool(m["delivery"]),
        }

    def _select(
        self,
        *,
        task: str | None = None,
        after: int = 0,
        limit: int = 50,
        all_tasks: bool = False,
    ) -> tuple[str, Doc]:
        params: Doc = {
            "actor": self.actor,
            "after": positive(after, zero=True),
            "limit": positive(limit),
        }
        if task is not None:
            params["id"] = key(task)
            return "SELECT id FROM tasks WHERE id=:id" + (
                "" if self.wide else " AND (owner=:actor OR reviewer=:actor)"
            ), params
        if self.wide:
            sql = "SELECT id FROM tasks WHERE created>:after ORDER BY created"
        else:
            # Bound each indexed arm before merging a worker's two roles.
            stop = "" if all_tasks else " LIMIT :limit"
            sql = f"""SELECT id FROM (
                SELECT * FROM (SELECT id,created FROM tasks WHERE owner=:actor AND created>:after ORDER BY created{stop})
                UNION ALL SELECT * FROM (SELECT id,created FROM tasks WHERE reviewer=:actor AND created>:after ORDER BY created{stop})
            ) ORDER BY created"""
        return sql + ("" if all_tasks else " LIMIT :limit"), params

    def _check_pins(self, roots: list[str]) -> set[str]:
        if not self.meta["tenant"]:
            return set()
        from harness_core import decisions, leak

        # Independently recorded evidence may be invalidated in the formal
        # decision store without a task edit. Re-read all pins in one snapshot.
        records = self.db.execute(
            """
          WITH RECURSIVE tree(root,id) AS (
            SELECT value,value FROM json_each(?) UNION
            SELECT tree.root,r.upstream FROM tree JOIN requires r ON r.task=tree.id
          ) SELECT tree.root,t.input_pins FROM tree JOIN tasks t ON t.id=tree.id
            WHERE t.input_pins!='[]'""",
            (canonical(roots),),
        )
        refs = [
            (row["root"], decisions.VersionRef.from_dict(pin))
            for row in records
            for pin in json.loads(row["input_pins"])
        ]
        if not refs:
            return set()
        conf = self.store.config
        policy = (
            leak.Denylist.load(conf.leak_denylist)
            if conf.leak_denylist.exists()
            else leak.Denylist.empty()
        )
        ds = decisions.DecisionStore(
            conf,
            self.meta["tenant"],
            self.meta["project_key"],
            denylist=policy,
            clock=self.store.timer,
        )
        views = ds.check_many(tuple(pin for _, pin in refs))
        return {
            root
            for (root, _), v in zip(refs, views, strict=True)
            if v.status != "current" or v.gaps
        }

    def withheld(self, proposals: set[str]) -> set[str]:
        """A simultaneous lead role or another visible task cannot reveal a proposal."""
        if not proposals:
            return set()
        # Evaluate all reviewer tasks sharing these proposals together, using
        # the same transitive versions as a task brief, even off this page.
        query = """SELECT DISTINCT n.task FROM json_each(:topics) j
            JOIN needs n ON n.topic=j.value JOIN tasks t ON t.id=n.task
            WHERE t.reviewer=:me AND NOT t.cancelled"""
        candidates = [
            dict(t)
            for t in self.db.execute(
                _GRAPH.format(select_ids=query),
                {"topics": canonical(sorted(proposals)), "me": self.actor},
            )
        ]
        if not candidates:
            return set()
        stale = self._check_pins([t["id"] for t in candidates])
        blocked = [
            t["id"]
            for t in candidates
            if not t["assessment"]
            or t["judge"] not in (None, self.actor)
            or t["id"] in stale
            or (t["proof_version"] != t["version"] and not self.failed_review(t))
        ]
        if not blocked:
            return set()
        return {
            row[0]
            for row in self.db.execute(
                "SELECT DISTINCT topic FROM json_each(?) j JOIN needs n ON n.task=j.value",
                (canonical(blocked),),
            )
        }

    @staticmethod
    def failed_review(row: Doc) -> bool:
        # A newer input cannot resolve a finding. Rework stays open until
        # the worker submits fresh evidence or the task is cancelled.
        return row["verdict"] == "fail" and not row["cancelled"]

    def rows(
        self,
        *,
        task: str | None = None,
        after: int = 0,
        limit: int = 50,
        all_tasks: bool = False,
    ) -> list[Doc]:
        query, params = self._select(
            task=task, after=after, limit=limit, all_tasks=all_tasks
        )
        rows = [
            dict(x) for x in self.db.execute(_GRAPH.format(select_ids=query), params)
        ]
        if not rows:
            return []
        ids = [t["id"] for t in rows]
        batch = canonical(ids)
        grouped = {t["id"]: t for t in rows}
        stale = self._check_pins(ids)
        for t in rows:
            t["waiting"] = sorted(json.loads(t["waiting"]))
            t["needs"] = []
            t["after"] = []
            t["claims"] = []
            t["pending"] = []
            t["proposals"] = []
            t["counts"] = json.loads(t["counts"]) if t["counts"] else None
            t["stale_evidence"] = t["id"] in stale
            t["current_proof"] = (
                t["proof_version"] == t["version"] and not t["stale_evidence"]
            )
            t["active_failure"] = self.failed_review(t)
            t["blind"] = t["reviewer"] == self.actor and (
                not (t["current_proof"] or t["active_failure"])
                or not t["assessment"]
                or t["judge"] not in (None, self.actor)
            )
        for x in self.db.execute(
            """SELECT n.task,t.* FROM json_each(?) j JOIN needs n ON n.task=j.value
                JOIN topics t ON t.id=n.topic ORDER BY n.task,t.id""",
            (batch,),
        ):
            t = grouped[x["task"]]
            item = dict(x)
            del item["task"]
            t["needs"].append(item)
        hidden = self.withheld(
            {m["id"] for t in rows for m in t["needs"] if m["origin"] == "proposal"}
        )
        for t in rows:
            t["needs"] = [
                {"id": m["id"], "seq": m["seq"], "origin": "withheld"}
                if m["origin"] == "proposal" and (t["blind"] or m["id"] in hidden)
                else m
                for m in t["needs"]
            ]
        for x in self.db.execute(
            """SELECT r.task,r.upstream FROM json_each(?) j JOIN requires r ON r.task=j.value
             ORDER BY r.task,r.upstream""",
            (batch,),
        ):
            grouped[x["task"]]["after"].append(x["upstream"])
        for x in self.db.execute(
            """SELECT r.task,r.name FROM json_each(?) j JOIN resources r ON r.task=j.value ORDER BY r.task,r.name""",
            (batch,),
        ):
            grouped[x["task"]]["claims"].append(x["name"])
        for x in self.db.execute(
            """WITH page AS MATERIALIZED (SELECT key AS id,value AS version FROM json_each(?))
              SELECT e.task,e.id,e.kind,e.state,e.version,e.generation,e.target,e.seq FROM page
              CROSS JOIN effects e INDEXED BY outstanding ON e.task=page.id AND e.state='pending'
              UNION ALL
              SELECT e.task,e.id,e.kind,e.state,e.version,e.generation,e.target,e.seq FROM page
              CROSS JOIN effects e INDEXED BY outstanding ON e.task=page.id AND e.state IN ('approved','proposed')
                AND e.generation=? AND e.version=page.version
              ORDER BY 1,8""",
            (canonical({t["id"]: t["version"] for t in rows}), self.meta["generation"]),
        ):
            entry = grouped[x["task"]]
            if x["state"] == "pending":
                entry["pending"].append(dict(x))
            else:
                entry["proposals"].append(dict(x))
        for t in rows:
            if not self.wide and t["parent"] and t["owner"] != self.actor:
                t["parent"] = None
            t["status"] = self.state(t)
            t["overdue"] = (
                t["due"] is not None
                and t["due"] < self.now
                and t["status"] not in ("verified", "reported", "cancelled")
            )
            t["due"] = when(t["due"]) if t["due"] is not None else None
            if t["blind"]:
                for k in (
                    "result",
                    "change_reason",
                    "reason",
                    "judge",
                    "verdict",
                    "note",
                    "note_evidence",
                    "counterexample",
                    "reconsider",
                    "disposition",
                    "pending",
                    "proposals",
                ):
                    t[k] = [] if k in ("pending", "proposals") else None
            if t["note_version"] != t["version"]:
                t["note_stale"] = t["note_version"] is not None
            if t["blind"] or (not t["current_proof"] and not t["active_failure"]):
                for k in ("assessment", "review_counter", "review_reconsider"):
                    t[k] = None
            t.pop("input_pins")
        return rows

    @staticmethod
    def state(t: Doc) -> str:
        if t["cancelled"]:
            return "cancelled"
        if t["pending"]:
            return "reconcile"
        if t["hold"]:
            return "paused"
        if not t["owner"]:
            return "unassigned"
        if t["stale_evidence"]:
            return "evidence_changed"
        if t["waiting"]:
            return "waiting"
        if t["current_proof"] and t["verdict"] == "pass":
            return "verified" if t["judge"] else "reported"
        if t["current_proof"] and not t["verdict"]:
            return "reassign" if t["judge_retired"] or not t["reviewer"] else "review"
        if t["owner_retired"]:
            return "reassign"
        if t["claims_released"]:
            return "reclaim"
        if t["read_at"] != t["version"]:
            return "refresh"
        if not t["applied"]:
            return "disputed" if t["disposition"] else "read"
        if t["active_failure"]:
            return "changes_requested"
        return "working"

    def one(self, task: str) -> Doc:
        rows = self.rows(task=task)
        require(rows, "not_assigned")
        return rows[0]

    def current(self) -> str | None:
        row = self.db.execute(
            "SELECT task FROM sessions WHERE actor=?", (self.actor,)
        ).fetchone()
        return row[0] if row else None

    def board(self, after: int = 0, limit: int = 50, *, complete: bool = False) -> Doc:
        meta = self.overview()
        if complete and self.wide:
            from .updates import coverage

            meta["coverage"] = coverage(self)
        require(limit < 2**63 - 1, "number")
        rows = self.rows(after=after, limit=limit + 1, all_tasks=complete)
        more = not complete and len(rows) > limit
        if more:
            rows.pop()
        return {
            **meta,
            "current": self.current(),
            "tasks": rows,
            "next": rows[-1]["created"] if more else None,
        }

    def authorize(self, task: str, version: int) -> Doc:
        row = self.one(task)
        require(row["version"] == version, "stale")
        return self.writable(row)

    def writable(self, row: Doc) -> Doc:
        """Check the selected row while the current snapshot is still open."""
        require(row["owner"] == self.actor, "not_owner")
        require(not self.clock_wrong, "clock_changed")
        require(
            not self.db.execute(
                "SELECT 1 FROM retired WHERE actor=?", (self.actor,)
            ).fetchone(),
            "retired",
        )
        require(not self.lead or not self.frozen, "handover")
        require(row["status"] in ("working", "changes_requested"), row["status"])
        return row
