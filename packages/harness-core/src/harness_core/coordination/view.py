"""Read the current graph, scoped by assignment. History is never replayed to resume."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from typing import cast

from harness_core import read_budget
from harness_core.errors import HarnessError

from . import focus, measurement
from .store import Doc, Store, canonical, key, positive, require

# Deduplicate by id before joining any input. A diamond or chain must not
# produce a separate copy of the same ancestor for each page root. Keep the
# edges separate from topic aggregation to avoid a topics x prerequisites join.
_INPUTS = """
WITH RECURSIVE page_inputs(id) AS MATERIALIZED (
 SELECT value FROM json_each(:page)
 UNION SELECT r.upstream FROM page_inputs d CROSS JOIN requires r ON r.task=d.id
)
SELECT t.id,max(t.seq,coalesce(max(f.seq),0)),coalesce(p.reviewed,p.submitted,0),
       CASE WHEN p.verdict='pass' AND p.judge IS NOT NULL AND p.author=t.owner
         AND t.hold IS NULL AND NOT t.cancelled THEN p.version END,
       CASE WHEN :pins THEN t.input_pins END,NULL
 FROM page_inputs d CROSS JOIN tasks t ON t.id=d.id
 LEFT JOIN proofs p ON p.task=t.id LEFT JOIN needs u ON u.task=t.id
 LEFT JOIN topics f ON f.id=u.topic GROUP BY t.id
UNION ALL
SELECT r.task,NULL,NULL,NULL,NULL,r.upstream FROM page_inputs d CROSS JOIN requires r ON r.task=d.id
"""


@dataclass(slots=True)
class _Input:
    version: int
    publication: int
    passed_at: int | None


class GraphError(HarnessError):
    """Only wide readers can receive repair IDs, never private ancestor text."""

    def __init__(self, kind: str, names: Iterable[str], *, wide: bool):
        super().__init__("team_graph_" + kind)
        self.task_ids = list(dict.fromkeys(key(n) for n in names)) if wide else []


_GRAPH = """
WITH page(id) AS MATERIALIZED ({select_ids})
SELECT t.*,p.version proof_version,p.author,p.submitted,p.reviewed,
       retired.actor IS NOT NULL owner_retired, retired_judge.actor IS NOT NULL judge_retired,
       writer_label.label owner_label, judge_label.label reviewer_label,
       released.task IS NOT NULL claims_released,
       p.result,p.evidence,p.verdict,p.judge,p.reason,s.version read_at,s.applied,s.disposition,
       json_extract(ch.detail,'$.reason') change_reason,json_extract(ch.detail,'$.recorded_by') change_origin,
       json_extract(pr.detail,'$.counts') counts, ch.kind change_kind,
       a.version note_version,a.note,a.kind note_kind,a.evidence note_evidence,
       a.counterexample,a.reconsider,a.seq note_seq,
       json_extract(a_event.detail,'$.stage') stage,json_extract(a_event.detail,'$.revision') stage_revision,
       n.assessment,n.counterexample review_counter,n.reconsider review_reconsider,
       initial.ts created_at, ch.ts scope_at, a_event.ts activity_at, pr.ts submitted_at,
       result_event.ts reviewed_at, json_extract(ch.detail,'$.next_action') next_action,
       json_extract(pr.detail,'$.outcome_proof') outcome_proof,
       json_extract(pr.detail,'$.integration') integration,
       json_extract(result_event.detail,'$.stance') review_stance,
       json_extract(result_event.detail,'$.evidence') review_evidence,
       {projection}
 FROM page JOIN tasks t ON t.id=page.id
 LEFT JOIN retired ON retired.actor=t.owner
 LEFT JOIN retired retired_judge ON retired_judge.actor=t.reviewer
 LEFT JOIN released ON released.task=t.id
 LEFT JOIN labels writer_label ON writer_label.actor=t.owner
 LEFT JOIN labels judge_label ON judge_label.actor=t.reviewer
 LEFT JOIN proofs p ON p.task=t.id
 LEFT JOIN events ch ON ch.seq=t.seq
 LEFT JOIN events initial ON initial.seq=t.created
 LEFT JOIN events pr ON pr.seq=p.submitted
 LEFT JOIN events result_event ON result_event.seq=p.reviewed
 LEFT JOIN seen s ON s.actor=t.owner AND s.task=t.id
 LEFT JOIN activity a ON a.task=t.id
 LEFT JOIN events a_event ON a_event.seq=a.seq
 LEFT JOIN review_notes n ON n.task=t.id AND n.submission=p.submitted AND n.actor=coalesce(p.judge,t.reviewer)
 {workflow_joins}
 ORDER BY t.created
"""

_PROJECTION = """
 w.workflow,w.source,w.objective original_objective,w.done_when original_done_when,
 w.metric,w.cadence,w.next_due,w.last_pass,w.finding finding_seq,
 ref.issue linked_issue,ref.scope linked_scope,ref.revision linked_revision,
 first_read.detail first_assessment, first_read.actor investigator, applied_event.detail application,
 w.measurement,sample_event.detail sample,w.lead_duty,w.finding_version,
 handback_event.actor returned_by,json_extract(handback_event.detail,'$.next_action') returned_next,
 json_extract(handback_event.detail,'$.evidence') returned_evidence,
 inventory.detail last_inventory,
 json_extract(ar.detail,'$.exposure') review_exposure,
 json_extract(ar.detail,'$.evidence') assessment_evidence
"""
_WORKFLOW_JOINS = """
 LEFT JOIN mandates w ON w.task=t.id
 LEFT JOIN ticket_links ref ON ref.task=t.id
 LEFT JOIN events first_read ON first_read.seq=w.finding
 LEFT JOIN events applied_event ON applied_event.seq=w.applied_at
 LEFT JOIN events inventory ON inventory.seq=w.last_inventory
 LEFT JOIN events sample_event ON sample_event.seq=w.measurement
 LEFT JOIN events handback_event ON handback_event.seq=t.handback
 LEFT JOIN events ar ON ar.seq=n.assessed
"""


def when(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


# Old writers stored canonical JSON, sometimes repeating the same reference.
# Reduce those pairs before Python decoding. Keep a bad list visible as a
# non-object so it cannot silently turn into an empty set of dependencies.
_PIN_PAIRS = """
SELECT DISTINCT t.id, j.type, j.value
  FROM json_each(?) p CROSS JOIN tasks t ON t.id=p.value
  CROSS JOIN json_each(CASE
    WHEN NOT json_valid(t.input_pins) THEN '[null]'
    WHEN json_type(t.input_pins) != 'array' THEN '[null]'
    ELSE t.input_pins END) j
"""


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
                """SELECT project.*,l.label AS lead_name,n.label AS successor_name,
            EXISTS(SELECT 1 FROM sqlite_schema WHERE name='mandates' AND type='table') AS workflows,EXISTS(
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
        self.clock_drift = self.now < self.meta["last_clock"]
        self.effective_now = max(self.now, self.meta["last_clock"])
        self.clock_wrong = False
        self.due = self.effective_now >= self.meta["started"] + self.meta["term"]
        # Unattended deadlines and NTP clock drift never brick ongoing work.
        # Only an explicit in-flight handover (`preparing=1`) pauses new outgoing-lead commitments.
        self.frozen = bool(self.meta["preparing"])

    def allowed(self) -> None:
        require(self.wide or self.meta["member"], "not_assigned")

    def graph(self, query: str) -> str:
        modern = self.meta["workflows"]
        return _GRAPH.format(
            select_ids=query,
            projection=_PROJECTION if modern else "NULL AS workflow",
            workflow_joins=_WORKFLOW_JOINS if modern else "",
        )

    def overview(self) -> Doc:
        from . import threads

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
            "state": "preparing"
            if self.frozen
            else "transfer_due"
            if self.due
            else "active",
            "clock_drift": self.clock_drift,
            "standby": json.loads(m.get("standby_meta") or "{}") if self.wide else None,
            "role_policy": json.loads(m.get("role_policy") or "{}")
            if self.wide
            else None,
            "observed_at": when(self.now),
            "since": when(m["started"]),
            "due": when(m["started"] + m["term"]),
            "position": m["updated"],
            "term_hours": m["term"] / 3600,
            "notice_hours": m.get("notice_hours", 1),
            "routing": m["routing"],
            "project_threads": threads.enabled(self),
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

    def active_rows(self, after: int, limit: int, complete: bool) -> list[Doc]:
        sql = focus.active(self.wide, complete=complete, indexed=self.meta["workflows"])
        return self._hydrate(
            "SELECT id FROM (" + sql + ")",
            {
                "actor": self.actor,
                "after": positive(after, zero=True),
                "limit": positive(limit),
            },
        )

    def excluded_passes(
        self, query: str, params: Doc, *, exempt_reported: bool
    ) -> list[str]:
        """Resolve live passes without exporting task details to a count."""
        return [
            t["id"]
            for t in self._hydrate(query, params)
            if not focus.is_open(t) or (exempt_reported and t["status"] == "reported")
        ]

    def _check_pins(self, pinned: list[str]) -> set[str]:
        if not pinned:
            return set()
        from harness_core import decisions, leak

        # A reference may be pinned on several tasks. Check its current
        # decision exactly once, then propagate gaps through the graph.
        refs: dict[decisions.VersionRef, list[str]] = defaultdict(list)
        decoded: dict[str, decisions.VersionRef] = {}
        for name, kind, value in self.db.execute(_PIN_PAIRS, (canonical(pinned),)):
            require(kind == "object", "pins")
            if value not in decoded:
                decoded[value] = decisions.VersionRef.from_dict(json.loads(value))
            refs[decoded[value]].append(name)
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
        views = ds.check_many(tuple(refs))
        # A stopped decision read must never look like stale evidence.
        if budget := read_budget.current():
            budget.check()
        return {
            name
            for names, view in zip(refs.values(), views, strict=True)
            if view.status != "current" or view.gaps
            for name in names
        }

    def _graph_rows(self, query: str, params: Doc) -> list[Doc]:
        """Load the selected records without exposing ancestors to the caller."""
        cur = self.db.cursor()
        cur.row_factory = None
        cur.execute(self.graph(query), params)
        columns = tuple(col[0] for col in cur.description)
        rows = [dict(zip(columns, x, strict=True)) for x in cur]
        missing = [
            row["id"]
            for row in rows
            if row["created_at"] is None or row["scope_at"] is None
        ]
        if missing:
            raise GraphError("missing", missing, wide=self.wide)
        return rows

    def _input_graph(
        self, ids: Iterable[str], *, check_pins: bool
    ) -> tuple[dict[str, _Input], dict[str, list[str]], set[str]]:
        """Reduce each reachable task once, including private prerequisites."""
        cur = self.db.cursor()
        cur.row_factory = None
        nodes: dict[str, _Input] = {}
        parents: dict[str, list[str]] = defaultdict(list)
        pinned: list[str] = []
        page = canonical(list(ids))
        for name, version, publication, passed, pins, upstream in cur.execute(
            _INPUTS, {"page": page, "pins": check_pins}
        ):
            if upstream is not None:
                parents[name].append(upstream)
            else:
                nodes[name] = _Input(version, publication, passed)
                if check_pins and self.meta["tenant"] and pins != "[]":
                    pinned.append(name)

        for child, inputs in parents.items():
            for upstream in inputs:
                if upstream not in nodes:
                    raise GraphError("missing", (child, upstream), wide=self.wide)

        stale = self._check_pins(pinned)
        try:
            for child in TopologicalSorter(parents).static_order():
                node = nodes[child]
                for upstream in parents.get(child, ()):
                    base = nodes[upstream]
                    # A review advances consumers, never its own input version.
                    node.version = max(node.version, base.version, base.publication)
                    if upstream in stale:
                        stale.add(child)
        except CycleError as exc:
            raise GraphError(
                "cycle", cast(list[str], exc.args[1]), wide=self.wide
            ) from None
        return nodes, parents, stale

    def changed_passes(self, through: int) -> dict[str, int]:
        """Current input versions that outgrew an independent pass.

        Include a rebuilt projection where the original retired watch is
        gone. A second edit may not retire another edition. Use the same
        version reduction as the board, without reading external decisions
        under the writer lock. They cannot create team event positions.
        """
        candidates = dict(
            self.db.execute(
                f"""SELECT t.id,p.version FROM ({focus.active(True, complete=True)}) a
                CROSS JOIN tasks t ON t.id=a.id CROSS JOIN proofs p ON p.task=t.id
                WHERE p.verdict='pass' AND p.judge IS NOT NULL AND p.author=t.owner
                  AND p.version>=t.seq AND p.version<:through AND t.input_pins='[]'
                  AND (t.owner IN (SELECT actor FROM routes) OR t.reviewer IN (SELECT actor FROM routes))""",
                {"after": 0, "through": through},
            )
        )
        if not candidates:
            return {}
        nodes, _, _ = self._input_graph(candidates, check_pins=False)
        return {
            name: nodes[name].version
            for name, prior in candidates.items()
            if prior < nodes[name].version <= through
        }

    def _resolve_inputs(self, rows: list[Doc]) -> None:
        if not rows:
            return
        nodes, parents, stale = self._input_graph(
            (t["id"] for t in rows), check_pins=True
        )

        for row in rows:
            name = row["id"]
            node = nodes[name]
            row["version"] = node.version
            row["proved"] = int(node.passed_at == node.version)
            row["after"] = sorted(parents.get(name, ()))
            row["waiting"] = [
                parent
                for parent in row["after"]
                if nodes[parent].passed_at != nodes[parent].version
            ]
            row["stale_evidence"] = name in stale

    def withheld(self, proposals: set[str]) -> set[str]:
        """A simultaneous lead role or another visible task cannot reveal a proposal."""
        return self._resolve_scope([], proposals)

    def _resolve_scope(self, rows: list[Doc], proposals: set[str]) -> set[str]:
        """Use one evidence snapshot for the page and off-page review checks."""
        if not proposals:
            self._resolve_inputs(rows)
            return set()
        # Evaluate all reviewer tasks sharing these proposals together, using
        # the same transitive versions as a task brief, even off this page.
        query = """SELECT DISTINCT n.task FROM json_each(:topics) j
            JOIN needs n ON n.topic=j.value JOIN tasks t ON t.id=n.task
            WHERE t.reviewer=:me AND NOT t.cancelled"""
        if self.meta["workflows"]:
            query += """ UNION SELECT n.task FROM json_each(:topics) j
                JOIN needs n ON n.topic=j.value JOIN tasks t ON t.id=n.task
                JOIN mandates w ON w.task=t.id WHERE t.owner=:me AND NOT t.cancelled AND w.next_due IS NULL"""
        candidates = self._graph_rows(
            query, {"topics": canonical(sorted(proposals)), "me": self.actor}
        )
        self._resolve_inputs(rows + candidates)
        blocked = [
            t["id"]
            for t in candidates
            if t["stale_evidence"]
            or (
                not self.first_recorded(t)
                if t["owner"] == self.actor
                else (
                    not t["assessment"]
                    or t["judge"] not in (None, self.actor)
                    or (
                        t["proof_version"] != t["version"] and not self.failed_review(t)
                    )
                )
            )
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

    @staticmethod
    def first_recorded(row: Doc) -> bool:
        raw = row.get("first_assessment")
        return bool(
            raw
            and row.get("investigator") == row["owner"]
            and row["finding_version"] == row["version"]
        )

    def projection(self, t: Doc) -> None:
        t["questions"] = []
        t["examined"] = False
        if t.get("handback"):
            t["next_action"] = t.pop("returned_next")
        t["integration"] = json.loads(t["integration"]) if t["integration"] else None
        t["outcome_proof"] = (
            json.loads(t["outcome_proof"]) if t["outcome_proof"] else None
        )
        t["investigated"] = self.first_recorded(t)
        t["gathering"] = bool(
            t["workflow"]
            and t["owner"] == self.actor
            and t["next_due"] is None
            and not t["investigated"]
            and not t.get("auto_claimed")
            and t.get("change_origin") != "direct"
            and not (t["proof_version"] == t["version"] and t["author"] == t["owner"])
        )
        t["read_only"] = t["workflow"] in ("diagnosis", "cleanup")
        if not t["workflow"]:
            return
        t["metric"] = json.loads(t["metric"]) if t["metric"] else None
        if t["sample"]:
            if t["metric"] is None:
                require(False, "metric")
                return
            t["sample"] = measurement.observed(t["metric"], json.loads(t["sample"]))
        for column, fields in (
            (
                "first_assessment",
                "version exposure note trace evidence counterexample reconsider",
            ),
            ("application", "version stance note evidence"),
        ):
            if t[column] is not None:
                payload = json.loads(t[column])
                require(
                    type(payload) is dict and all(k in payload for k in fields.split()),
                    "state",
                )
                t[column] = {k: payload[k] for k in fields.split()}
        if t["last_inventory"]:
            t["last_inventory"] = json.loads(t["last_inventory"])["outcome_proof"]
        t["cycle_due"] = t["next_due"] is not None and self.now >= t["next_due"]

    def claims_and_questions(self, batch: str, grouped: dict[str, Doc]) -> None:
        # Both sets are bounded by the selected page, never all prior reviews.
        statement = """SELECT r.task,r.name, NULL opened, NULL author, NULL detail,
            NULL reply, NULL response, NULL responder, NULL examined_at, NULL author_label,
            NULL responder_label,NULL former
            FROM json_each(:page) j CROSS JOIN resources r ON r.task=j.value"""
        if self.meta["workflows"]:
            statement += """
              UNION ALL SELECT q.task,NULL,q.opened,e.actor,e.detail,q.reply,a.detail,a.actor,
                CASE WHEN seen.seq>=q.opened THEN seen.version END,author.label,respondent.label,retired.actor IS NOT NULL
              FROM json_each(:page) j CROSS JOIN objections q INDEXED BY open_questions
                ON q.task=j.value AND q.closed IS NULL
              CROSS JOIN events e ON e.seq=q.opened LEFT JOIN events a ON a.seq=q.reply
              LEFT JOIN question_reads seen ON seen.task=q.task AND seen.actor=:actor
              LEFT JOIN labels author ON author.actor=e.actor LEFT JOIN labels respondent ON respondent.actor=a.actor
              LEFT JOIN retired ON retired.actor=e.actor"""
        for x in self.db.execute(
            statement + " ORDER BY 1,2,3", {"page": batch, "actor": self.actor}
        ):
            task = grouped[x["task"]]
            if x["name"] is not None:
                task["claims"].append(x["name"])
                continue
            question = json.loads(x["detail"])
            task["examined"] = x["examined_at"] == task["version"]
            reply: Doc = json.loads(x["response"]) if x["response"] else {}
            task["questions"].append(
                {
                    "opened": x["opened"],
                    "author": x["author"],
                    "author_label": x["author_label"],
                    "author_role": question["recorded_by"],
                    "former": bool(x["former"]),
                    "responder_label": x["responder_label"],
                    "reason": question["reason"],
                    "evidence": question["evidence"],
                    "reconsider": question["reconsider"],
                    "reply": x["reply"],
                    "responder": x["responder"],
                    "answer": reply.get("note"),
                    "answer_evidence": reply.get("evidence"),
                    "answer_version": reply.get("version"),
                }
            )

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
        return self._hydrate(query, params)

    def selected(self, ids: list[str]) -> list[Doc]:
        """A feed cursor is never permission. Repeat the current role filter here."""
        self.allowed()
        if not ids:
            return []
        query = (
            """SELECT t.id FROM json_each(:ids) j CROSS JOIN tasks t ON t.id=j.value"""
        )
        if not self.wide:
            query += " WHERE t.owner=:actor OR t.reviewer=:actor"
        return self._hydrate(query, {"ids": canonical(ids), "actor": self.actor})

    def _hydrate(self, query: str, params: Doc) -> list[Doc]:
        rows = self._graph_rows(query, params)
        if not rows:
            return []
        ids = [t["id"] for t in rows]
        batch = canonical(ids)
        grouped = {t["id"]: t for t in rows}
        for t in rows:
            t["needs"] = []
        # A fact with a thousand consumers should cross the SQLite boundary
        # once. Only collect the edge IDs for the caller's visible page.
        for x in self.db.execute(
            """WITH inputs AS MATERIALIZED (
                SELECT n.topic, json_group_array(n.task) recipients
                FROM json_each(?) j CROSS JOIN needs n ON n.task=j.value GROUP BY n.topic
            ) SELECT n.recipients,t.*,json_extract(e.detail,'$.contract') contract,
                json_extract(e.detail,'$.recorded_by') recorded_by,
                json_extract(e.detail,'$.evidence') evidence,json_extract(e.detail,'$.reconsider') reconsider
                FROM inputs n CROSS JOIN topics t ON t.id=n.topic CROSS JOIN events e ON e.seq=t.seq ORDER BY t.id""",
            (batch,),
        ):
            item = dict(x)
            recipients = json.loads(item.pop("recipients"))
            if item["origin"] == "outcome":
                item["goal"] = json.loads(item["note"])
                item["note"] = item["goal"]["objective"]
                item["evidence"] = item["reconsider"] = None
            if item["contract"]:
                item["contract"] = json.loads(item["contract"])
            item = {
                k: val for k, val in item.items() if val is not None or k == "editor"
            }
            for name in recipients:
                grouped[name]["needs"].append(item)
        hidden = self._resolve_scope(
            rows,
            {
                m["id"]
                for t in rows
                for m in t["needs"]
                if m["origin"] in ("proposal", "decision", "constraint")
            },
        )
        for t in rows:
            self.projection(t)
            t["claims"] = []
            t["pending"] = []
            t["proposals"] = []
            t["counts"] = json.loads(t["counts"]) if t["counts"] else None
            t["current_proof"] = (
                t["proof_version"] == t["version"]
                and t["author"] == t["owner"]
                and not t["stale_evidence"]
            )
            t["active_failure"] = self.failed_review(t)
            t["blind"] = t["reviewer"] == self.actor and (
                not (t["current_proof"] or t["active_failure"])
                or not t["assessment"]
                or t["judge"] not in (None, self.actor)
            )
            t["needs"] = [
                {"id": m["id"], "seq": m["seq"], "origin": "withheld"}
                if m["origin"] in ("proposal", "decision", "constraint")
                and (t["blind"] or t["gathering"] or m["id"] in hidden)
                else m
                for m in t["needs"]
            ]
        self.claims_and_questions(batch, grouped)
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
            t["job_ids"] = [effect["id"] for effect in t["pending"]]
            t["proposal_ids"] = [effect["id"] for effect in t["proposals"]]
            t["status"] = self.state(t)
            if t.get("next_due") and t["status"] in ("scheduled", "cleanup_due"):
                t["due"] = t["next_due"]
            t["overdue"] = (
                t["due"] is not None
                and t["due"] < self.now
                and focus.is_open(t)
                and t["status"] != "scheduled"
            )
            t["due_soon"] = bool(
                t["due"] is not None
                and self.now
                <= t["due"]
                <= self.now + self.meta.get("notice_hours", 1) * 3600
                and focus.is_open(t)
            )
            t["last_activity"] = max(
                x
                for x in (
                    t["created_at"],
                    t["scope_at"],
                    t["activity_at"],
                    t["submitted_at"],
                    t["reviewed_at"],
                )
                if x is not None
            )
            t["no_recent_evidence"] = bool(
                t["status"]
                in (
                    "working",
                    "reported",
                    "review",
                    "awaiting_reviewer",
                    "changes_requested",
                )
                and t["last_activity"] + self.meta["term"] <= self.now
            )
            t["due"] = when(t["due"]) if t["due"] is not None else None
            if t["blind"] or t["gathering"]:
                own_return = t.get("returned_by") == self.actor
                for k in (
                    "result",
                    "sample",
                    "stage",
                    "stage_revision",
                    "returned_evidence",
                    "integration",
                    "change_reason",
                    "reason",
                    "judge",
                    "verdict",
                    "note",
                    "note_evidence",
                    "counterexample",
                    "reconsider",
                    "disposition",
                    "application",
                    "first_assessment",
                    "last_inventory",
                    "review_evidence",
                    "review_stance",
                    "assessment_evidence",
                    "review_exposure",
                    "next_action",
                    "pending",
                    "proposals",
                ):
                    if t["gathering"] and k in ("pending", "proposals"):
                        continue
                    if own_return and k in ("next_action", "returned_evidence"):
                        continue
                    t[k] = [] if k in ("pending", "proposals") else None
                if t["workflow"]:
                    if t["hold"] and not own_return:
                        t["hold"] = "On hold"
                    t["outcome_proof"] = None
                t["questions"] = [
                    q
                    if q["author"] == self.actor or t["examined"]
                    else {"opened": q["opened"]}
                    for q in t["questions"]
                ]
            if t["note_version"] != t["version"]:
                t["note_stale"] = t["note_version"] is not None
            if (
                t["blind"]
                or t["gathering"]
                or (not t["current_proof"] and not t["active_failure"])
            ):
                for k in (
                    "assessment",
                    "review_counter",
                    "review_reconsider",
                    "review_exposure",
                    "assessment_evidence",
                    "review_evidence",
                    "review_stance",
                ):
                    t[k] = None
            t.pop("input_pins")
        return rows

    @staticmethod
    def state(t: Doc) -> str:
        if t["cancelled"]:
            return "cancelled"
        if any(
            e["target"] != "@reviewer" or e["kind"] != "launch" for e in t["pending"]
        ):
            return "reconcile"
        if t["hold"]:
            return "returned" if t.get("handback") else "paused"
        if not t["owner"]:
            return "unassigned"
        if t["stale_evidence"]:
            return "evidence_changed"
        if t["waiting"]:
            return "waiting"
        if any(m.get("goal") and m["goal"]["held"] for m in t["needs"]):
            return "goal_held"
        if t.get("questions"):
            return "challenged"
        if t["workflow"] == "cleanup" and (
            t["owner_retired"]
            or t["judge_retired"]
            or (t.get("next_due") is not None and not t["reviewer"])
        ):
            return "reassign"
        if t.get("next_due") is not None:
            return "cleanup_due" if t["cycle_due"] else "scheduled"
        if t["current_proof"] and t["verdict"] == "pass":
            return "verified" if t["judge"] else "reported"
        if t["current_proof"] and not t["verdict"]:
            if not t["reviewer"]:
                return "awaiting_reviewer"
            return "reassign" if t["judge_retired"] else "review"
        if t["owner_retired"]:
            return "reassign"
        if t["claims_released"]:
            return "reclaim"
        if t["read_at"] != t["version"]:
            return "refresh"
        if (
            t["workflow"]
            and not t["investigated"]
            and not t.get("auto_claimed")
            and t.get("change_origin") != "direct"
        ):
            return "investigate"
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

    def board(
        self,
        after: int = 0,
        limit: int = 50,
        *,
        complete: bool = False,
        active: bool = False,
    ) -> Doc:
        meta = self.overview()
        require(limit < 2**63 - 1, "number")
        rows = (
            self.active_rows(after, limit + 1, complete)
            if active
            else self.rows(after=after, limit=limit + 1, all_tasks=complete)
        )
        more = not complete and len(rows) > limit
        if more:
            rows.pop()
        cursor = rows[-1]["created"] if more else None
        if active:
            rows = [row for row in rows if focus.is_open(row)]
        if complete and self.wide:
            from .updates import coverage

            meta["coverage"] = coverage(self, rows)
        from .attention import summary

        return {
            **meta,
            "current": self.current(),
            "tasks": rows,
            "health": summary(rows, meta),
            "next": cursor,
        }

    def authorize(self, task: str, version: int) -> Doc:
        row = self.one(task)
        require(row["version"] == version, "stale")
        return self.writable(row)

    def writable(self, row: Doc, *, reporting: bool = False) -> Doc:
        """Check the selected row while the current snapshot is still open."""
        require(row["owner"] == self.actor, "not_owner")
        require(
            not self.db.execute(
                "SELECT 1 FROM retired WHERE actor=?", (self.actor,)
            ).fetchone(),
            "retired",
        )
        require(not self.lead or not self.frozen, "handover")
        require(row["status"] in ("working", "changes_requested"), row["status"])
        require(reporting or not row["read_only"], "read_only")
        return row
