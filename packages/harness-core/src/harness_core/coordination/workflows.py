"""Goals, independent investigations and recurring reviews inside the team transaction.

The journal owns the evidence. These checks constrain transitions and units,
not the truth of a claim. A reviewer still needs to open the named sources.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast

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
            "when_metric_is_set": "Add measured in the original unit to outcome_proof.",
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
        """INSERT INTO mandates(task,workflow,source,objective,done_when,metric,cadence)
            VALUES(?,?,?,?,?,?,?)""",
        (
            t["id"],
            workflow,
            d["source"],
            t["objective"],
            t["done_when"],
            metric(d["metric"]) if "metric" in d else None,
            cadence,
        ),
    )
    if d["op"] == "protect":
        v.db.execute("UPDATE tasks SET seq=? WHERE id=?", (seq, t["id"]))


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
                "due" not in d
                or (v.operator and d["due"] is not None and not t["next_due"]),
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
    if op == "challenge":
        require(
            v.operator or v.lead or v.actor in (t["owner"], t["reviewer"]),
            "not_assigned",
        )
        v.db.execute("INSERT INTO objections(opened,task) VALUES(?,?)", (seq, name))
    else:
        item = v.db.execute(
            """SELECT a.actor,q.reply,b.detail, json_extract(b.detail,'$.version') AS version
            FROM objections q JOIN events a ON a.seq=q.opened LEFT JOIN events b ON b.seq=q.reply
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
                not t["gathering"] and (not t["blind"] or v.operator), "assess_first"
            )
            v.db.execute(
                "UPDATE objections SET reply=? WHERE opened=?", (seq, d["challenge"])
            )
            return
        require(v.operator or item["actor"] == v.actor, "challenger")
        require(
            item["reply"] == d["reply"] and item["version"] == t["version"],
            "reply_changed",
        )
        v.db.execute(
            "UPDATE objections SET closed=? WHERE opened=?", (seq, d["challenge"])
        )
    # The answer is a proposal. Only the resolution makes work usable again.
    v.db.execute("UPDATE tasks SET seq=? WHERE id=?", (seq, name))


def return_work(v: View, t: Doc, d: Doc, seq: int) -> None:
    require(v.actor == t["owner"] or v.lead or v.operator, "not_owner")
    require(not t["job_ids"] and not t["proposal_ids"], "reconcile")
    require(
        t["status"]
        not in ("returned", "scheduled", "verified", "reported", "review", "paused"),
        "submitted",
    )
    v.db.execute(
        "UPDATE tasks SET seq=?,hold=? WHERE id=?", (seq, d["reason"], t["id"])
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
    require(not t["investigated"], "already_assessed")
    require(not t["current_proof"] and not t["waiting"], "held")
    require(d.get("exposure") in ("fresh", "informed"), "exposure")
    record(d.get("trace"), TRACES)
    v.db.execute(
        "UPDATE mandates SET finding=?,applied_at=NULL WHERE task=?", (seq, t["id"])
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
                "note_at": t["note_seq"],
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
    require(d.get("cut") and d.get("note") and d.get("counterexample"), "account_first")
    # This is the exceptional transfer of *all* responsibility. Read the
    # complete current set once, using the same scoped graph as inspection.
    current = transfer(v.board(complete=True))
    require(current["cut"] == d["cut"], "changed")


def submit(t: Doc, d: Doc) -> None:
    if not t["workflow"]:
        require("outcome_proof" not in d, "workflow")
        return
    require(t["reviewer"], "reviewer_missing")
    kind = t["workflow"]
    fields: tuple[str, ...] = PROOFS[kind]
    extra: tuple[str, ...] = ("measured",) if t["metric"] else ()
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
    if goal := t["metric"]:
        value = positive(proof["measured"], zero=True)
        target = goal["target"]
        require(
            {
                "below": value < target,
                "at_most": value <= target,
                "at_least": value >= target,
                "exact": value == target,
            }[goal["rule"]],
            "missed_target",
        )
