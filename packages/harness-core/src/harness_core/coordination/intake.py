"""Map structured intents to the existing work and effect transactions.

The agent classifies the request. Quoted chat, ticket text and model speculation
cannot trigger a launch. A host must still apply its native delegation policy.
"""

from __future__ import annotations

from .commands import check_fields
from .engine import Change
from .store import Doc, Store, digest, key, require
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
        "new": "work",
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
    doc = {**body, "op": op}
    check_fields(doc)
    with store.open(write=True) as db:
        v = Change(store, db, who, operator=operator)
        result = v.execute(doc, op)
        result["intent"] = intent
        if (
            intent == "new"
            and not result["replayed"]
            and v.meta["routing"] == "linked"
            and doc.get("parent")
            and not doc.get("owner")
        ):
            task = v.one(doc["id"])
            if task["waiting"] or task["stale_evidence"]:
                result["pending"] = "dependencies"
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
