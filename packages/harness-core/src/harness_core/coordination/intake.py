"""Map structured intents to the existing work and effect transactions.

The agent classifies the request. Quoted chat, ticket text and model speculation
cannot trigger a launch. A host must still apply its native delegation policy.
"""

from __future__ import annotations

from . import threads
from .commands import check_fields
from .engine import Change
from .store import Doc, Store, canonical, digest, key, require
from .view import View


def route(store: Store, who: str, packet: Doc, *, operator: bool = False) -> Doc:
    body = dict(packet)
    intent = key(body.pop("intent", None))
    if intent in ("question", "continue"):
        require(body.keys() <= {"id"}, "fields")
        with store.open() as db:
            v = View(store, db, who, operator=operator)
            task = key(body["id"]) if "id" in body else v.current()
            context = v.one(task) if task else v.board()
            return {
                "intent": intent,
                "position": v.meta["updated"],
                "generation": v.meta["generation"],
                "context": context,
                "unchanged": True,
            }
    modes = {
        "new": "plan",
        "slice": "plan",
        "correction": "correct",
        "hold": "pause",
        "shared": "topic",
        "clarification": "correct",
    }
    require(intent in modes and "op" not in body, "intent")
    op = modes[intent]
    # Require the host's stable source key even if a model paraphrases the same
    # instruction differently after recovery. An incompatible replay must stop.
    key(body.get("request"))
    if op == "plan":
        body.setdefault("workflow", "change")
        body.setdefault("source", body["request"])
        require("contributes" not in body, "fields")
        if intent == "slice":
            body["contributes"] = True
    doc: Doc = {**body, "op": op}
    check_fields(doc)
    instance = None
    ready_to_split = (
        op == "plan" and doc.get("parent") and not doc.get("owner") and not operator
    )
    if ready_to_split:
        with store.open() as db:
            previous = View(store, db, who)
            use_native = previous.lead and threads.enabled(previous)
        if use_native:
            instance = threads.verify_lead(store, who, doc["generation"])
    with store.open(write=True) as db:
        v = Change(store, db, who, operator=operator)
        if op == "correct":
            require(v.lead or v.operator, "lead_only")
        if op == "correct" and not operator and {"objective", "done_when"} & doc.keys():
            # A lead can propose a different destination, but cannot quietly
            # turn the owner's existing request into a smaller task.
            if v.one(doc["id"]).get("workflow"):
                require(
                    set(doc)
                    <= {
                        "objective",
                        "done_when",
                        "id",
                        "generation",
                        "request",
                        "version",
                        "reason",
                        "op",
                    },
                    "separate_change",
                )
                doc = {
                    **{
                        k: doc[k]
                        for k in ("id", "generation", "request", "version", "reason")
                    },
                    "op": "challenge",
                    "evidence": canonical(
                        {k: doc[k] for k in ("objective", "done_when") if k in doc}
                    ),
                    "reconsider": "Confirm the intended outcome against the original request.",
                }
                op = check_fields(doc)
        result = v.execute(doc, op)
        if op == "challenge":
            result["scope_change"] = "proposed"
        result["intent"] = intent
        if (
            intent in ("new", "slice")
            and not result["replayed"]
            and (instance is not None or v.meta["routing"] == "linked")
            and doc.get("parent")
            and not doc.get("owner")
        ):
            task = v.one(doc["id"])
            if task["waiting"] or task["stale_evidence"]:
                result["pending"] = "dependencies"
                return result
            if instance is not None:
                require(instance == v.meta["instance"], "policy")
                if not task["read_only"] and not task["claims"]:
                    result["pending"] = "claims"
                    return result
                result["launch"] = threads.reserve(
                    v,
                    digest(["project-intake", doc["request"]]),
                    [(doc["id"], task["version"])],
                    doc["generation"],
                )
                result["position"] = result["launch"]["position"]
                return result
            # Reserve the slot in the same commit, before any adapter runs.
            launch: Doc = {
                "op": "dispatch",
                "id": doc["id"],
                "generation": doc["generation"],
                "request": digest(["dispatch", doc["request"]]),
                "version": task["version"],
            }
            reserved = v.execute(launch, "dispatch")
            result["launch"] = reserved
            result["position"] = reserved["position"]
        return result
