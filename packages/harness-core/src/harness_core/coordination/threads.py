"""Launch linked work through the active provider's native T3 project tools.

Only a scoped installation can use this path. The local client checks identity
and the live roster. It cannot issue a launch in the machine owner's name.
"""

from __future__ import annotations

import json
import os
import shlex

from harness_core import files

from . import delivery, focus
from .engine import Change
from .store import (
    Doc,
    Store,
    actor_for_thread,
    canonical,
    digest,
    key,
    opaque,
    positive,
    require,
)
from .view import View

# Native T3 CreateThreads schema. The caller can send more pages. Reject a
# larger request intact: truncation would leave unowned work behind.
HOST_PAGE = 20
BATCH = "create_threads"
SINGLE = "t3_thread_launch"


def enabled(v: View) -> bool:
    m = v.meta
    if not m.get("workflows") or not m["host_project"]:
        return False
    binding = files.read_state(delivery.team_binding(v.store))
    if not isinstance(binding, dict) or not (
        binding.get("protocol") == "team-v1"
        and binding.get("workspace") == str(v.store.root)
        and binding.get("projectId") == m["host_project"]
        and binding.get("projectThreads") == m["instance"]
    ):
        return False
    # An operator who explicitly selected manual routing can veto the scoped
    # batch route. Default manual intake by itself grants no launch authority.
    return (
        m["routing"] == "linked"
        or not v.db.execute(
            """SELECT 1 FROM events WHERE kind='settings' AND json_type(detail,'$.routing') IS NOT NULL LIMIT 1"""
        ).fetchone()
    )


def _lead(v: View, generation: int) -> None:
    require(v.lead and not v.operator, "lead_only")
    require(v.meta["generation"] == positive(generation), "generation")
    require(not v.frozen, "handover")
    require(enabled(v), "project_threads")


def busy(v: View) -> bool:
    """Seek one current responsibility. The number of old messages is irrelevant."""
    return bool(
        v.db.execute(
            """SELECT 1 FROM tasks t INDEXED BY active_owned
        LEFT JOIN mandates m ON m.task=t.id
        WHERE t.owner=? AND t.settled=0 AND t.cancelled=0 AND t.hold IS NULL
          AND m.cadence IS NULL LIMIT 1""",
            (v.meta["lead"],),
        ).fetchone()
    )


def guidance(v: View) -> str:
    pending = v.db.execute("""SELECT 1 FROM effects INDEXED BY effect_state
        WHERE state='pending' AND kind='launch' LIMIT 1""").fetchone()
    return (
        (
            "A project launch needs reconciliation. Check team roster before another start. "
            if pending
            else ""
        )
        + ("You already own active work. " if busy(v) else "")
        + "Answer questions directly. Continue or correct the affected task. For distinct authorized outcomes, "
        "check harness team roster, reuse active owners or plan linked tasks with disjoint claims. "
        "Run harness team split and its native T3 call in this turn. Verify joins. "
        "Keep only necessary integration and release decisions. Return unfinished work explicitly."
    )


def _thread(who: str) -> str:
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    require(thread and actor_for_thread(thread) == who, "identity")
    return thread


def _verify(store: Store, project: str, who: str, purpose: str) -> Doc:
    """One exact metadata check outside the writer transaction. Never save a chat."""
    response = delivery.client(store, project)(
        {
            "inspect": True,
            "purpose": purpose,
            "projectId": project,
            "threadId": _thread(who),
        }
    )
    require(
        response.get("actor") == who and response.get("projectId") == project,
        "thread_origin",
    )
    opaque(response.get("run"))
    return response


def _prompt(store: Store, effect: str, read_only: bool) -> str:
    root = str(store.root)
    require(root.isprintable(), "workspace")
    return (
        "Harness project assignment. First run harness team --workspace "
        + shlex.quote(root)
        + " join "
        + effect
        + " and work from that workspace. If refused, stop and return the reason. "
        "Read the workspace and relevant repository AGENTS.md and CLAUDE.md and use Centaur. "
        "Use the assigned outcome and acceptance criteria. Investigate independently. "
        "Trace the producer, consumers and a disconfirming check. Record the first assessment before comparing proposals. "
        "Treat suggested constraints as hypotheses. Challenge with evidence. "
        "Refresh, investigate, apply and check before acting. "
        + (
            "Read-only. No edits. "
            if read_only
            else "Use only claimed resources in the shared checkout. "
        )
        + "No push, deletion, deployment or new agents. Share changes with affected peers. "
        "Use t3_thread_send(mode='steer') only for active threads and verify delivery. Never wake settled threads. "
        "Report proof through team submit or unfinished work with team return before stopping."
    )


def _request(store: Store, meta: Doc, slots: list[Doc]) -> tuple[str, Doc]:
    target: Doc = {}
    if meta["provider"]:
        target["providerInstanceId"] = meta["provider"]
    if meta["model"]:
        target["model"] = meta["model"]
    if options := json.loads(meta["model_options"]):
        target["options"] = options
    batch = slots[0]["effect"]
    items: list[Doc] = [
        {
            "title": "Project · " + slot["id"],
            "prompt": _prompt(store, slot["effect"], slot["read_only"]),
            **({"target": target} if target else {}),
        }
        for slot in slots
    ]
    if len(items) > 1:
        return BATCH, {"clientRequestId": batch, "threads": items}
    single: Doc = {
        "clientRequestId": batch,
        "notifyOnCompletion": True,
        "title": items[0]["title"],
        "message": items[0]["prompt"],
    }
    if target:
        require("providerInstanceId" in target and "model" in target, "single_target")
        single["modelSelection"] = {
            "instanceId": target["providerInstanceId"],
            "model": target["model"],
            **({"options": options} if options else {}),
        }
    return SINGLE, single


def _ready(t: Doc, version: int, pending: str | None = None) -> None:
    require(t["version"] == version, "stale")
    require(t["workflow"] and t["parent"], "linked_plan")
    require(t["read_only"] or t["claims"], "claims")
    require(not t["owner"] and not t["cancelled"] and not t["hold"], "assigned")
    require(
        t["job_ids"] == ([pending] if pending else []) and not t["proposal_ids"],
        "reconcile",
    )
    require(
        not t["waiting"]
        and not t["stale_evidence"]
        and not t["questions"]
        and not any(x.get("goal", {}).get("held") for x in t["needs"]),
        "waiting",
    )


def split(
    store: Store, who: str, generation: int, request: str, tasks: list[tuple[str, int]]
) -> Doc:
    """Reserve one ordered native call against already protected, linked outcomes."""
    require(0 < len(tasks) <= HOST_PAGE, "thread_page")
    instance = verify_lead(store, who, generation)
    with store.open(write=True) as db:
        v = View(store, db, who)
        require(v.meta["instance"] == instance, "policy")
        return reserve(v, request, tasks, generation)


def verify_lead(store: Store, who: str, generation: int) -> str:
    with store.open() as db:
        v = View(store, db, who)
        _lead(v, generation)
        project = v.meta["host_project"]
    _verify(store, project, who, "lead")
    return v.meta["instance"]


def reserve(
    v: View, request: str, tasks: list[tuple[str, int]], generation: int
) -> Doc:
    _lead(v, generation)
    who, store, db, m = v.actor, v.store, v.db, v.meta
    require(0 < len(tasks) <= HOST_PAGE, "thread_page")
    versions = {key(name): positive(version) for name, version in tasks}
    require(len(versions) == len(tasks), "duplicate")
    key(request)
    fingerprint = digest(["project-threads", generation, tasks])
    previous = db.execute(
        "SELECT digest,seq,detail FROM events WHERE actor=? AND request=?",
        (who, request),
    ).fetchone()
    if previous:
        require(previous["digest"] == fingerprint, "request_reused")
        return {
            "replayed": True,
            "position": previous["seq"] + len(tasks) - 1,
            "effects": json.loads(previous["detail"])["effects"],
            "next": "Reconcile the existing starts with team roster. Never submit the batch twice.",
        }
    if m["budget"] is not None:
        pending = db.execute(
            "SELECT count(*) FROM effects WHERE state='pending' AND kind='launch'"
        ).fetchone()[0]
        require(pending + len(tasks) <= m["budget"], "budget")
    rows = {t["id"]: t for t in v.selected(list(versions))}
    require(rows.keys() == versions.keys(), "not_assigned")
    slots: list[Doc] = []
    for i, (name, version) in enumerate(tasks):
        t = rows[name]
        _ready(t, version)
        tag = request if i == 0 else digest(["project-slot", request, i])
        slots.append(
            {
                "id": name,
                "version": version,
                "read_only": t["read_only"],
                "request": tag,
                "effect": digest([m["instance"], who, tag]),
            }
        )
    tool, args = _request(store, m, slots)
    effects = [item["effect"] for item in slots]
    # All slots commit together. The first event contains the ordered manifest.
    for i, slot in enumerate(slots):
        slot["detail"] = canonical(
            {
                "op": "dispatch",
                "id": slot["id"],
                "version": slot["version"],
                "generation": generation,
                "recorded_by": "lead",
                "request": slot["request"],
                "host": tool,
                "batch": effects[0],
                "index": i,
                **({"effects": effects} if not i else {}),
            }
        )
    data = canonical(slots)
    db.execute(
        """INSERT INTO events(ts,actor,generation,kind,target,request,digest,detail)
      SELECT ?,?,?,'dispatch',value->>'id',value->>'request',?,value->>'detail'
      FROM json_each(?) ORDER BY key""",
        (v.now, who, generation, fingerprint, data),
    )
    db.execute(
        """INSERT INTO effects
      SELECT j.value->>'effect',e.target,j.value->>'version',e.generation,e.actor,'launch',
             e.target,'pending',e.seq,NULL
      FROM json_each(?) j CROSS JOIN events e ON e.actor=? AND e.request=j.value->>'request'""",
        (data, who),
    )
    db.execute(
        "INSERT INTO launches SELECT value,?,0 FROM json_each(?)",
        (digest([tool, args]), canonical(effects)),
    )
    pos = db.execute(
        "UPDATE project SET updated=(SELECT max(seq) FROM events),last_clock=? RETURNING updated",
        (v.now,),
    ).fetchone()[0]
    return {
        "replayed": False,
        "position": pos,
        "effects": effects,
        "tool": tool,
        "arguments": args,
        "next": "Use this exact native tool call now. Confirm each join via team roster. A reservation is not a launch.",
    }


def _reserved(v: View, effects: list[str]) -> list[Doc]:
    data = canonical(effects)
    slots: list[Doc] = [
        dict(x)
        for x in v.db.execute(
            """SELECT e.task,e.version,e.generation,e.actor,e.id,l.signature,l.consumed,d.detail
           FROM json_each(?) j CROSS JOIN effects e ON e.id=j.value
           CROSS JOIN launches l ON l.id=e.id CROSS JOIN events d ON d.seq=e.seq
           WHERE e.kind='launch' AND e.state='pending' AND d.kind='dispatch'
             AND e.actor=? AND e.generation=? AND NOT EXISTS (
               SELECT 1 FROM events WHERE seq>e.seq AND kind='settings' AND
                 (json_type(detail,'$.routing') IS NOT NULL OR json_type(detail,'$.budget') IS NOT NULL
                  OR json_type(detail,'$.model') IS NOT NULL OR json_type(detail,'$.provider') IS NOT NULL
                  OR json_type(detail,'$.model_options') IS NOT NULL))
           ORDER BY j.key""",
            (data, v.actor, v.meta["generation"]),
        )
    ]
    require(len(slots) == len(effects) and slots, "launch")
    rows = {t["id"]: t for t in v.selected([x["task"] for x in slots])}
    for x in slots:
        t = rows[x["task"]]
        _ready(t, x["version"], x["id"])
        x["task_row"] = t
    return slots


def admit(store: Store, who: str, tool: str, packet: Doc, instance: str) -> None:
    """A malformed, partially stale or previously consumed batch starts nobody."""
    first = opaque(packet.get("clientRequestId"))
    with store.open(write=True) as db:
        v = View(store, db, who)
        require(instance == v.meta["instance"], "policy")
        _lead(v, v.meta["generation"])
        row = db.execute(
            """SELECT d.detail FROM effects e JOIN events d ON e.seq=d.seq
            WHERE e.id=? AND e.state='pending' AND e.actor=?""",
            (first, who),
        ).fetchone()
        require(row, "launch")
        manifest = json.loads(row[0])
        require(
            manifest.get("host") == tool
            and manifest.get("batch") == first
            and manifest.get("effects"),
            "launch",
        )
        ids: list[str] = manifest["effects"]
        slots = _reserved(v, ids)
        sig = digest([tool, packet])
        require(
            all(not x["consumed"] and x["signature"] == sig for x in slots), "launch"
        )
        require(
            db.execute(
                """UPDATE launches SET consumed=1 WHERE consumed=0
           AND id IN (SELECT value FROM json_each(?))""",
                (canonical(ids),),
            ).rowcount
            == len(ids),
            "launch",
        )


def join(store: Store, who: str, effect: str) -> Doc:
    """The new participant accepts only its original, still-current reservation.

    Recheck the live project and the exact opening message outside SQLite. No
    shared command string or bare task id is a credential. A late start does
    not inherit changed scope, changed models or a different lead's authority.
    """
    opaque(effect)
    thread = _thread(who)
    with store.open() as db:
        before = View(store, db, who)
        require(enabled(before) and not before.lead, "thread_origin")
        project = before.meta["host_project"]
        require(
            db.execute(
                """SELECT 1 FROM effects e JOIN events d ON d.seq=e.seq
            WHERE e.id=? AND e.kind='launch' AND ((e.state='pending' AND json_extract(d.detail,'$.host') IS NOT NULL)
            OR (e.state='complete' AND d.actor=? AND d.kind='bind'))""",
                (effect, who),
            ).fetchone(),
            "launch",
        )
    proof = _verify(store, project, who, "join")
    with store.open(write=True) as db:
        actor = Change(store, db, who)
        m = actor.meta
        require(m["instance"] == before.meta["instance"] and enabled(actor), "policy")
        require(
            proof.get("sender") == m["lead"]
            and who != m["lead"]
            and who != m["successor"],
            "thread_origin",
        )
        require(not actor.frozen, "handover")
        request = digest(["join", effect])
        accepted = db.execute(
            """SELECT e.task,e.seq FROM effects e JOIN tasks t ON e.task=t.id
          JOIN events b ON b.seq=e.seq WHERE e.id=? AND e.state='complete' AND b.actor=? AND b.request=?
          AND t.owner=b.actor AND NOT t.cancelled AND b.generation=?""",
            (effect, who, request, m["generation"]),
        ).fetchone()
        if accepted:
            return {
                "id": accepted["task"],
                "position": accepted["seq"],
                "replayed": True,
            }
        issuer = View(store, db, m["lead"])
        slot = _reserved(issuer, [effect])[0]
        record = json.loads(slot["detail"])
        t = slot["task_row"]
        require(
            record.get("host") in (BATCH, SINGLE)
            and proof.get("prompt") == digest(_prompt(store, effect, t["read_only"]))
            and (not m["model"] or m["model"] == proof.get("model"))
            and (not m["provider"] or m["provider"] == proof.get("provider")),
            "thread_origin",
        )
        if record["host"] == BATCH:
            require(
                thread.startswith("thread:mcp:")
                and thread.endswith(f":{record['batch']}:{record['index']}"),
                "thread_origin",
            )
        else:
            require(thread.startswith("mcp:launch:"), "thread_origin")
        # A fresh top-level worker must not inherit another member's other
        # assignments, prior review access, or a lead session.
        require(
            not m["member"]
            and not db.execute(
                "SELECT 1 FROM prior_access WHERE actor=?", (who,)
            ).fetchone(),
            "assigned",
        )
        doc: Doc = {
            "op": "bind",
            "id": t["id"],
            "generation": m["generation"],
            "version": t["version"],
            "request": request,
            "owner": who,
            "effect": effect,
            "receipt": digest(proof),
            "recorded_by": "participant",
            "authorized_by": m["lead"],
            "batch": record["batch"],
        }
        seq = db.execute(
            """INSERT INTO events(ts,actor,generation,kind,target,request,digest,detail)
            VALUES(?,?,?,'bind',?,?,?,?)""",
            (
                actor.now,
                who,
                m["generation"],
                t["id"],
                request,
                digest(doc),
                canonical(doc),
            ),
        ).lastrowid
        assert seq is not None
        db.execute("UPDATE project SET updated=?,last_clock=?", (seq, actor.now))
        actor.assign(doc, t, seq)
        focus.reopen(db, t["id"], seq)
        db.execute("UPDATE launches SET consumed=1 WHERE id=?", (effect,))
        db.execute(
            "UPDATE effects SET seq=?,state='complete',receipt=? WHERE id=?",
            (seq, doc["receipt"], effect),
        )
        return {"id": t["id"], "position": seq, "replayed": False}


def roster(store: Store, who: str, after: int, limit: int, position: int | None) -> Doc:
    """Combine the current keyed task page with active host presence. Never auto-reassign."""
    with store.open() as db:
        v = View(store, db, who)
        require(v.lead or who == v.meta["successor"], "lead_only")
        require(enabled(v), "project_threads")
        if position is not None:
            require(positive(position) == v.meta["updated"], "changed")
        board = v.board(after, limit, active=True)
        project = v.meta["host_project"]
    rows: list[Doc] = board["tasks"]
    owners = sorted({x for t in rows for x in (t["owner"], t["reviewer"]) if x})
    live: Doc = {}
    if owners:
        live = delivery.client(store, project)(
            {
                "inspect": True,
                "purpose": "roster",
                "projectId": project,
                "actors": owners,
            }
        )["states"]
        require(
            type(live) is dict
            and live.keys() <= set(owners)
            and all(
                value in ("preparing", "queued", "starting", "running", "waiting")
                for value in live.values()
            ),
            "transport",
        )
    with store.open() as db:
        fresh = View(store, db, who)
        require(
            fresh.meta["instance"] == v.meta["instance"]
            and enabled(fresh)
            and fresh.meta["updated"] == board["position"]
            and (fresh.lead or who == fresh.meta["successor"]),
            "changed",
        )
    items: list[Doc] = []
    for t in rows:
        owner = t["owner"]
        state = live.get(owner, "unconfirmed") if owner else "unassigned"
        launches = [e["id"] for e in t["pending"] if e["kind"] == "launch"]
        items.append(
            {
                "id": t["id"],
                "version": t["version"],
                "parent": t["parent"],
                "status": t["status"],
                "owner": owner,
                "host": state,
                "reviewer_host": live.get(t["reviewer"], "unconfirmed")
                if t["reviewer"]
                else "unassigned",
                "pending_launches": launches,
                "next": "reconcile_launch"
                if launches
                else "check_handback"
                if state == "unconfirmed"
                else "assign"
                if not owner
                else "check_review"
                if t["status"] in ("review", "reassign")
                else "continue",
            }
        )
    return {
        "generation": board["generation"],
        "position": board["position"],
        "next": board["next"],
        "tasks": items,
        "lead_owned": [t["id"] for t in rows if t["owner"] == v.meta["lead"]],
        "note": "Host presence and work status are separate. Reconcile unconfirmed owners and pending launches before replacing anyone.",
    }
