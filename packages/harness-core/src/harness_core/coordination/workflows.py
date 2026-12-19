"""Goals, independent investigations and recurring reviews inside the team transaction.

The journal owns the evidence. These checks constrain transitions and units,
not the truth of a claim. A reviewer still needs to open the named sources.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, cast

from . import focus, measurement
from .store import Doc, canonical, clean, digest, key, opaque, positive, require

if TYPE_CHECKING:
    from .view import View

KINDS = ("change", "diagnosis", "delivery", "journey", "cleanup")
READ_ONLY = ("diagnosis", "cleanup")
TRACES = ("producer", "consumer", "test")
PROOFS = {
    "change": ("revision", "regression", "observed", "next_reader"),
    "delivery": ("revision", "environment", "receipt", "observed", "next_reader"),
    "diagnosis": ("revision", "reproduction", "cause", "contrary_test", "next_action"),
    "journey": (
        "revision",
        "persona",
        "task",
        "visible",
        "persisted",
        "next_reader",
        "failure",
        "retry",
        "denial",
    ),
    "cleanup": (
        "revision",
        "inventory",
        "producer",
        "callers",
        "retention",
        "next_action",
    ),
}


JOURNEY_SCORES = ("active_ms", "wait_ms", "actions", "reentries", "backtracks")
INVENTORY_COUNTS = ("total", "keep", "uncertain", "candidates")


def requirements(kind: str) -> Doc:
    proof: Doc = dict.fromkeys(PROOFS[kind], "evidence or result")
    if kind == "cleanup":
        proof.update(dict.fromkeys(INVENTORY_COUNTS, "count"))
    if kind == "journey":
        for side in ("before", "after"):
            proof[side] = dict.fromkeys(JOURNEY_SCORES, "count")
    return {
        "workflow": kind,
        "read_only": kind in READ_ONLY,
        "investigate": {
            "trace": dict.fromkeys(TRACES, "observation"),
            "exposure": ["fresh", "informed"],
            "required": ["note", "evidence", "counterexample", "reconsider"],
        },
        "apply_and_review": {
            "stance": ["retain", "revise"],
            "evidence": "what changed or confirmed the conclusion",
        },
        "submit": {
            "outcome_proof": proof,
            "when_metric_is_set": "For timed delivery run team measure first, then supply --measurement POSITION. For other metrics add measured to outcome_proof.",
        },
        "review": "A distinct reviewer records their own assessment, evidence and exposure before judging.",
    }


def record(raw: object, fields: tuple[str, ...], extra: tuple[str, ...] = ()) -> Doc:
    require(type(raw) is dict, "proof_fields")
    data = cast(Doc, raw)
    require(set(data) == set(fields + extra), "proof_fields")
    for field in fields:
        clean(data[field])
    return data


def metric(raw: object) -> str:
    values = record(raw, ("name", "unit", "from", "to", "rule"), ("target",))
    require(values["rule"] in ("below", "at_most", "at_least", "exact"), "metric")
    require(values["from"].strip() != values["to"].strip(), "metric")
    positive(values["target"], zero=True)
    if values["unit"] in measurement.UNITS:
        require(
            values["from"] == values["from"].strip()
            and values["to"] == values["to"].strip(),
            "metric",
        )
    return canonical(values)


def reference(v: View, t: Doc, d: Doc, seq: int) -> None:
    """Local traceability only. An observed version can never grant a ticket write."""
    data = record(d["reference"], ("scope", "key"), ("version",))
    scope = opaque(data["scope"])
    issue = data["key"]
    require(re.fullmatch(r"[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*", issue), "ticket")
    require(not t["ticket"] or t["ticket"] == issue, "ticket")
    revision = positive(data["version"])
    if t["linked_issue"]:
        require(
            v.operator or (t["linked_scope"], t["linked_issue"]) == (scope, issue),
            "protected",
        )
        if (t["linked_scope"], t["linked_issue"]) == (scope, issue):
            require(t["linked_revision"] < revision, "stale")
    v.db.execute(
        """INSERT INTO ticket_links VALUES(?,?,?,?,?)
        ON CONFLICT(task) DO UPDATE SET scope=excluded.scope,issue=excluded.issue,
        revision=excluded.revision,seq=excluded.seq""",
        (t["id"], scope, issue, revision, seq),
    )
    v.db.execute("UPDATE tasks SET seq=? WHERE id=?", (seq, t["id"]))


def publish_goal(v: View, name: str, seq: int) -> None:
    """Keep the original outcome visible to contributors without copying private notes.

    The topic only changes on scope, hold or objection changes. Finishing a
    contributor must never make that contributor stale via its own parent.
    """
    ident = "goal." + name
    current = v.db.execute(
        """SELECT t.objective,t.done_when,t.hold IS NOT NULL OR t.cancelled
             OR EXISTS(SELECT 1 FROM objections q WHERE q.task=t.id AND q.closed IS NULL) AS held,
             m.source, m.metric, g.origin FROM mandates m JOIN tasks t ON m.task=t.id
             LEFT JOIN topics g ON g.id=? WHERE m.task=?""",
        (ident, name),
    ).fetchone()
    if not current:
        return
    require(current["origin"] in (None, "outcome"), "topic_reserved")
    note = canonical(
        {
            "task": name,
            "objective": current["objective"],
            "done_when": current["done_when"],
            "metric": json.loads(current["metric"]) if current["metric"] else None,
            "held": bool(current["held"]),
        }
    )
    saved = v.db.execute(
        """INSERT INTO topics VALUES(?,?,'outcome',?,NULL,?,?)
            ON CONFLICT(id) DO UPDATE SET seq=excluded.seq,publisher=excluded.publisher,
              note=excluded.note,source=excluded.source WHERE topics.note!=excluded.note""",
        (ident, seq, v.actor, note, current["source"]),
    )
    if saved.rowcount:
        focus.change(v.db, "i." + ident, seq)


def contribute(v: View, t: Doc) -> None:
    """A slice is one necessary part of a larger outcome. Other children stay independent."""
    parent = t["parent"]
    require(parent, "parent")
    group = v.one(parent)
    require(
        group["workflow"] and not group["cadence"] and t["workflow"] != "cleanup",
        "parent",
    )
    require(not group["job_ids"] and not group["proposal_ids"], "reconcile")
    require(
        not group["cancelled"] and not group["hold"] and not group["questions"], "held"
    )
    name = t["id"]
    # Propagate the original, attributable goal even across nested subteams.
    v.db.execute(
        """INSERT OR IGNORE INTO needs(task,topic)
        SELECT ?,id FROM topics WHERE id=? AND origin='outcome'
        UNION ALL SELECT ?,n.topic FROM needs n JOIN topics a ON a.id=n.topic
        WHERE n.task=? AND a.origin='outcome'""",
        (name, "goal." + parent, name, parent),
    )
    v.db.execute("INSERT INTO requires(task,upstream) VALUES(?,?)", (parent, name))


def protect(v: View, t: Doc, d: Doc, seq: int) -> None:
    workflow = d["workflow"]
    require(workflow in KINDS and not t["workflow"], "workflow")
    require(not t["claims"] or workflow not in READ_ONLY, "read_only")
    require(not t["job_ids"] and not t["proposal_ids"], "reconcile")
    cadence = None
    if workflow == "cleanup":
        require(
            t["owner"] and t["due"] is not None and d.get("cadence_hours"),
            "cleanup_owner",
        )
        cadence = positive(d["cadence_hours"]) * 3600
        require(cadence + v.now <= 253402300799, "term")
        require(
            not v.db.execute(
                "SELECT 1 FROM requires WHERE upstream=? LIMIT 1", (t["id"],)
            ).fetchone(),
            "recurring_dependency",
        )
    else:
        require("cadence_hours" not in d, "cadence")
    v.db.execute(
        """INSERT INTO mandates(task,workflow,source,objective,done_when,metric,cadence,lead_duty)
            VALUES(?,?,?,?,?,?,?,?)""",
        (
            t["id"],
            workflow,
            d["source"],
            t["objective"],
            t["done_when"],
            metric(d["metric"]) if "metric" in d else None,
            cadence,
            int(d.get("owner") == "lead"),
        ),
    )
    if d["op"] == "protect":
        v.db.execute("UPDATE tasks SET seq=? WHERE id=?", (seq, t["id"]))


def transfer_duties(v: View) -> None:
    """Only explicitly role-owned, read-only duties move. Jobs and claims stay put."""
    if not v.meta["workflows"]:
        return
    v.db.execute(
        """INSERT OR IGNORE INTO contributors(task,actor)
        SELECT m.task,? FROM mandates m JOIN tasks t ON t.id=m.task
        WHERE m.lead_duty=1 AND NOT t.cancelled""",
        (v.actor,),
    )
    v.db.execute(
        """UPDATE tasks SET owner=:lead,seq=(SELECT updated FROM project),
        reviewer=CASE WHEN reviewer=:lead THEN NULL ELSE reviewer END
        WHERE id IN (SELECT task FROM mandates WHERE lead_duty=1) AND NOT cancelled""",
        {"lead": v.actor},
    )
    # Keep the prior author's record. The acceptance event is a new revision,
    # so no previous read, judgment, grant or submission can be reused.


def exposure(v: View, t: Doc, d: Doc, seq: int) -> None:
    """Reject known conflicts even if the participant labels their view fresh."""
    require(d.get("exposure") in ("fresh", "informed"), "exposure")
    if d["exposure"] == "informed":
        return
    check_role(v, t)
    boundary = max(t["created"], t.get("last_pass") or 0)
    require(
        not v.db.execute(
            """SELECT 1 FROM events WHERE target=:task AND actor=:actor AND seq>=:first AND seq<:current
            AND kind IN ('challenge','answer','resolve','examine','assess','apply','investigate')
        LIMIT 1""",
            {"actor": v.actor, "first": boundary, "task": t["id"], "current": seq},
        ).fetchone(),
        "informed",
    )


def check_role(v: View, t: Doc) -> None:
    require(
        not v.wide
        and not v.db.execute(
            "SELECT 1 FROM prior_access WHERE actor=? AND through>=?",
            (v.actor, max(t["created"], t.get("last_pass") or 0)),
        ).fetchone(),
        "informed",
    )


def amend(v: View, t: Doc, d: Doc, op: str) -> None:
    if t["questions"] and op == "cancel":
        require(False, "unresolved")
    if not t["workflow"]:
        return
    if op == "cancel":
        require(v.operator, "protected")
    if op == "correct":
        protected = {"objective", "done_when", "ticket", "pins"}
        require(v.operator or not protected.intersection(d), "protected")
        if t["read_only"]:
            require(not d.get("claims"), "read_only")
        if t["cadence"]:
            require(
                "due" not in d or (v.operator and d["due"] is not None),
                "cadence",
            )
        if not v.operator:
            # Adding discovered dependencies is allowed. Removing one changes
            # the evidence needed for completion.
            for field, items in (
                ("after", t["after"]),
                ("needs", [i["id"] for i in t["needs"]]),
            ):
                if field in d:
                    require(
                        type(d[field]) is list and set(items).issubset(d[field]),
                        "protected",
                    )


def question(v: View, t: Doc, d: Doc, seq: int, op: str) -> None:
    name = t["id"]
    if op == "examine":
        require(t["questions"] and v.actor in (t["owner"], t["reviewer"]), "challenge")
        require(not t["examined"], "already_assessed")
        exposure(v, t, d, seq)
        v.db.execute(
            """INSERT INTO question_reads VALUES(?,?,?,?)
           ON CONFLICT(actor,task) DO UPDATE SET version=excluded.version,seq=excluded.seq""",
            (v.actor, name, t["version"], seq),
        )
        return
    if op == "challenge":
        require(
            v.operator or v.lead or v.actor in (t["owner"], t["reviewer"]),
            "not_assigned",
        )
        v.db.execute("INSERT INTO objections(opened,task) VALUES(?,?)", (seq, name))
        if t["questions"]:
            # A second question must be examined on its own merits. Keep
            # existing replies valid for the version they actually address.
            v.db.execute(
                "UPDATE mandates SET finding_version=NULL WHERE task=?", (name,)
            )
            return
    else:
        item = v.db.execute(
            """SELECT a.actor,q.reply,b.actor respondent,json_extract(b.detail,'$.version') AS version,
               json_extract(a.detail,'$.recorded_by') AS role,retired.actor IS NOT NULL AS former
            FROM objections q JOIN events a ON a.seq=q.opened LEFT JOIN events b ON b.seq=q.reply
            LEFT JOIN retired ON retired.actor=a.actor
            WHERE q.opened=? AND q.task=? AND q.closed IS NULL""",
            (d["challenge"], name),
        ).fetchone()
        require(item, "challenge")
        if op == "answer":
            require(
                v.actor != item["actor"]
                and (v.actor in (t["owner"], t["reviewer"]) or v.operator or v.lead),
                "other_actor",
            )
            require(
                t["examined"] or v.operator or (not t["gathering"] and not t["blind"]),
                "assess_first",
            )
            v.db.execute(
                "UPDATE objections SET reply=? WHERE opened=?", (seq, d["challenge"])
            )
            return
        inherited = (
            v.lead
            and item["role"] == "lead"
            and item["former"]
            and item["respondent"] != v.actor
            and v.actor not in (t["owner"], t["reviewer"])
            and not v.db.execute(
                "SELECT 1 FROM contributors WHERE task=? AND actor IN (?,?) LIMIT 1",
                (name, v.actor, item["actor"]),
            ).fetchone()
        )
        require(v.operator or item["actor"] == v.actor or inherited, "challenger")
        require(
            item["reply"] == d["reply"] and item["version"] == t["version"],
            "reply_changed",
        )
        v.db.execute(
            "UPDATE objections SET closed=? WHERE opened=?", (seq, d["challenge"])
        )
        if len(t["questions"]) > 1:
            return
        if t["investigated"]:
            v.db.execute(
                "UPDATE mandates SET finding_version=? WHERE task=?", (seq, name)
            )
    # The answer is a proposal. Only the resolution makes work usable again.
    v.db.execute("UPDATE tasks SET seq=? WHERE id=?", (seq, name))


def return_work(v: View, t: Doc, d: Doc, seq: int) -> None:
    require(v.actor == t["owner"] or v.lead or v.operator, "not_owner")
    require(not t["job_ids"] and not t["proposal_ids"], "reconcile")
    require(
        t["status"]
        not in (
            "returned",
            "scheduled",
            "verified",
            "reported",
            "review",
            "awaiting_reviewer",
            "paused",
        ),
        "submitted",
    )
    v.db.execute(
        "UPDATE tasks SET seq=?,handback=?,hold=? WHERE id=?",
        (seq, seq, d["reason"], t["id"]),
    )


def renew(v: View, t: Doc, d: Doc, seq: int) -> None:
    require(v.actor == t["owner"] or v.lead or v.operator, "not_owner")
    require(
        t["workflow"] == "cleanup"
        and t["status"] == "cleanup_due"
        and d["last_pass"] == t["last_pass"],
        "cycle",
    )
    v.db.execute(
        "UPDATE tasks SET seq=?,due=? WHERE id=?", (seq, t["next_due"], t["id"])
    )
    v.db.execute("UPDATE mandates SET next_due=NULL WHERE task=?", (t["id"],))


def record_pass(v: View, t: Doc, seq: int) -> None:
    if t["workflow"] != "cleanup":
        return
    # Anchor on the original deadline. A missed window remains overdue up
    # to the review. No fabricated receipts for the intervals that elapsed.
    due = v.db.execute("SELECT due FROM tasks WHERE id=?", (t["id"],)).fetchone()[0]
    interval = t["cadence"]
    following = due + (1 + max(0, (v.now - due) // interval)) * interval
    require(following <= 253402300799, "term")
    v.db.execute("UPDATE tasks SET due=? WHERE id=?", (following, t["id"]))
    v.db.execute(
        "UPDATE mandates SET next_due=?,last_inventory=?,last_pass=? WHERE task=?",
        (following, t["submitted"], seq, t["id"]),
    )


def investigate(v: View, t: Doc, d: Doc, seq: int) -> None:
    require(t["read_at"] == t["version"], "refresh")
    require(not t.get("next_due"), "cycle")
    require(not t["investigated"], "already_assessed")
    require(not t["current_proof"] and not t["waiting"], "held")
    exposure(v, t, d, seq)
    record(d.get("trace"), TRACES)
    v.db.execute(
        "UPDATE mandates SET finding=?,finding_version=?,applied_at=NULL WHERE task=?",
        (seq, t["version"], t["id"]),
    )


def compare(d: Doc) -> None:
    require(
        d.get("stance") in ("retain", "revise") and d.get("evidence"), "evidence_diff"
    )


def interface(raw: object) -> None:
    require(type(raw) is dict and raw, "interface")
    for name, value in cast(Doc, raw).items():
        key(name)
        clean(value)


def acknowledge(t: Doc, d: Doc) -> None:
    expected = {m["id"]: m["contract"] for m in t["needs"] if m.get("contract")}
    require(d.get("interfaces", {}) == expected, "interface_mismatch")


def integrated(t: Doc, d: Doc) -> None:
    expected = {m["id"]: m["seq"] for m in t["needs"] if m.get("contract")}
    results: Doc = d.get("integration", {})
    require(type(results) is dict and results.keys() == expected.keys(), "integration")
    for name, version in expected.items():
        actual = record(results[name], ("receipt",), ("version",))
        require(positive(actual["version"]) == version, "integration")


def transfer(report: Doc) -> Doc:
    """Pin the live obligations, including in-flight identities, across a change of lead."""
    obligations: list[Doc] = []
    for t in report["tasks"]:
        if t["status"] in ("verified", "cancelled") and not t["pending"]:
            continue
        obligations.append(
            {
                "task": t["id"],
                "version": t["version"],
                "status": t["status"],
                "owner": t["owner"],
                "reviewer": t["reviewer"],
                "due": t["due"],
                "ticket": t["ticket"],
                "reference": [
                    t.get("linked_scope"),
                    t.get("linked_issue"),
                    t.get("linked_revision"),
                ],
                "source": t.get("source"),
                "after": t["after"],
                "inputs": {x["id"]: x["seq"] for x in t["needs"]},
                "jobs": t["job_ids"],
                "prior_proposals": t["proposal_ids"],
                "questions": [x["opened"] for x in t["questions"]],
                "next_action": t.get("next_action"),
                "last_pass": t.get("last_pass"),
            }
        )
    return {
        "cut": digest([report["generation"], report["lead"], obligations]),
        "account_for": obligations,
        "confirmation_required": any(t.get("workflow") for t in report["tasks"]),
    }


def confirm_transfer(v: View, d: Doc) -> None:
    if (
        not v.meta["workflows"]
        or not v.db.execute("SELECT 1 FROM mandates LIMIT 1").fetchone()
    ):
        return
    # This is the exceptional transfer of *all* responsibility. Read the
    # complete current set once, using the same scoped graph as inspection.
    current = transfer(v.board(complete=True, active=True))
    if not current["confirmation_required"]:
        return
    require(d.get("cut") and d.get("note") and d.get("counterexample"), "account_first")
    require(current["cut"] == d["cut"], "changed")


def submit(t: Doc, d: Doc) -> None:
    timed = measurement.temporal(t)
    require(timed or "measurement" not in d, "metric")
    if not t["workflow"]:
        require("outcome_proof" not in d, "workflow")
        return
    kind = t["workflow"]
    fields: tuple[str, ...] = PROOFS[kind]
    extra: tuple[str, ...] = ("measured",) if t["metric"] and not timed else ()
    if kind == "cleanup":
        extra += INVENTORY_COUNTS
    if kind == "journey":
        extra += ("before", "after")
    proof = record(d.get("outcome_proof"), fields, extra)
    if kind == "cleanup":
        counts = [
            positive(proof[k], zero=True) for k in ("keep", "uncertain", "candidates")
        ]
        require(positive(proof["total"], zero=True) == sum(counts), "inventory")
    if kind == "journey":
        for step in ("before", "after"):
            sample = record(proof[step], (), JOURNEY_SCORES)
            for score in sample.values():
                positive(score, zero=True)
    if timed:
        measurement.confirm(t, d, proof)
    elif goal := t["metric"]:
        require(
            measurement.meets(goal, positive(proof["measured"], zero=True)),
            "missed_target",
        )
