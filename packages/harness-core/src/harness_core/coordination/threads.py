"""Launch linked work through the active provider's native T3 project tools.

Only a scoped installation can use this path. The local client checks identity
and the live roster. It cannot issue a launch in the machine owner's name.
"""

from __future__ import annotations

import json
import os
import shlex

from harness_core import catalog, files
from harness_core.errors import HarnessError

from . import delivery, focus, updates
from .store import (
    Doc,
    Store,
    actor_for_thread,
    canonical,
    claim_key,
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


def operator_allows(v: View) -> bool:
    return (
        v.meta["routing"] == "linked"
        or not v.db.execute(
            """SELECT 1 FROM events WHERE kind='settings' AND json_type(detail,'$.routing') IS NOT NULL LIMIT 1"""
        ).fetchone()
    )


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
    return operator_allows(v)


def _lead(v: View, generation: int) -> None:
    require(v.lead and not v.operator, "lead_only")
    require(v.meta["generation"] == positive(generation), "generation")
    require(not v.frozen, "handover")
    require(enabled(v), "project_threads")


def busy(v: View) -> bool:
    """Seek one current responsibility. The number of old messages is irrelevant."""
    # A current opt-out self-report remains open on the board, but it does
    # not require a retain reason. An input change ends that exemption.
    tasks, params = focus.open_tasks(v, owner=v.meta["lead"], exempt_reported=True)
    return bool(
        v.db.execute(
            f"""SELECT 1 FROM ({tasks}) a CROSS JOIN tasks t ON t.id=a.id
            LEFT JOIN mandates m ON m.task=t.id
            WHERE t.hold IS NULL AND m.cadence IS NULL LIMIT 1""",
            params,
        ).fetchone()
    )


def guidance(v: View) -> str:
    """Routing advice is independent of the optional lead workload check."""
    pending = v.db.execute("""SELECT 1 FROM effects INDEXED BY effect_state
        WHERE state='pending' AND kind='launch' LIMIT 1""").fetchone()
    return (
        (
            "A project launch needs reconciliation. Check team roster before another start. "
            if pending
            else ""
        )
        + "Answer questions directly. Continue or correct the affected task. For distinct authorized outcomes, "
        "check harness team roster, reuse active owners or plan linked tasks with disjoint claims. "
        "Run harness team split and its native T3 call in this turn. Verify joins. "
        "Record scope and findings before steering a peer. Keep only necessary integration and release decisions. Return unfinished work explicitly."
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


def _prompt(store: Store, effect: str, read_only: bool, role: str = "owner") -> str:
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
        + (
            "Read-only independent reviewer. Check the original outcome and primary sources before team assess. Use team review on the exact submission. "
            if role == "reviewer"
            else "Refresh, investigate, apply and check before acting. "
        )
        + (
            "Read-only. No edits. "
            if read_only
            else "Use only claimed resources in the shared checkout. "
        )
        + "No push, deletion, deployment or new agents. Share changes with affected peers. "
        "Use t3_thread_send(mode='steer') only for active threads and verify delivery. Never wake settled threads. "
        + (
            "If no submission exists, preserve an independent finding and notify the lead."
            if role == "reviewer"
            else "Report proof through team submit or unfinished work with team return before stopping."
        )
    )


def role_target(
    meta: Doc, role: str, writer_target: tuple[str | None, str | None] | None = None
) -> Doc:
    """Resolve provider/model/options respecting project role_policy and cross-provider review."""
    policy: Doc = json.loads(meta.get("role_policy") or "{}")
    allowed: list[Doc] = policy.get("allowed_models") or []
    role_models: Doc = policy.get("role_models") or {}
    cross = policy.get("cross_provider_review", True)

    def build_from(spec: Doc) -> Doc:
        out: Doc = {}
        if spec.get("provider"):
            out["providerInstanceId"] = spec["provider"]
        if spec.get("model"):
            out["model"] = spec["model"]
        if spec.get("options"):
            out["options"] = spec["options"]
        return out

    # Explicit role override in project role_policy takes precedence when allowed.
    if role in role_models:
        chosen = build_from(role_models[role])
        if role == "reviewer" and cross and writer_target and allowed:
            if (chosen.get("providerInstanceId"), chosen.get("model")) == writer_target:
                for alt in allowed:
                    if (alt.get("provider"), alt.get("model")) != writer_target:
                        return build_from(alt)
        if chosen:
            return chosen

    # Cross-provider reviewer selection from project allowed_models when available.
    if role == "reviewer" and cross and allowed and writer_target:
        for alt in allowed:
            if alt.get("provider") != writer_target[0]:
                return build_from(alt)
        for alt in allowed:
            if (alt.get("provider"), alt.get("model")) != writer_target:
                return build_from(alt)

    target: Doc = {}
    if meta["provider"]:
        target["providerInstanceId"] = meta["provider"]
    if meta["model"]:
        target["model"] = meta["model"]
    if options := json.loads(meta["model_options"]):
        target["options"] = options
    if not target and allowed:
        return build_from(allowed[0])
    return target


def _request(
    store: Store, meta: Doc, slots: list[Doc], host: Doc
) -> tuple[str, Doc, list[str]]:
    """The native call, and what whoever makes it has to know first."""
    batch = slots[0]["effect"]
    writer_spec = role_target(meta, "writer")
    writer_default = (
        writer_spec.get("providerInstanceId")
        or meta["provider"]
        or host.get("provider"),
        writer_spec.get("model") or meta["model"] or host.get("model"),
    )
    items: list[Doc] = []
    slot_targets: list[Doc] = []
    for slot in slots:
        target = role_target(
            meta,
            slot["role"],
            writer_target=slot.get("writer_target") or writer_default,
        )
        slot["expected_provider"] = target.get("providerInstanceId") or meta["provider"]
        slot["expected_model"] = target.get("model") or meta["model"]
        slot_targets.append(target)
        items.append(
            {
                "title": "Project · " + slot["id"] + " · " + slot["effect"][:16],
                "prompt": _prompt(
                    store, slot["effect"], slot["read_only"], slot["role"]
                ),
                **({"target": target} if target else {}),
            }
        )
    warnings: list[str] = []
    provider, copied = host.get("provider"), host.get("model")
    without = [
        (slot, target)
        for slot, target in zip(slots, slot_targets, strict=True)
        if target and "model" not in target
        if target.get("providerInstanceId", provider) == provider
    ]
    if without and provider and copied:
        # Copied from the launching thread, which may still run an earlier version.
        snapshot = catalog.Catalog()
        try:
            copied = snapshot.current(provider, copied)
        except HarnessError:
            # The record knows this line, and none of its versions can be used. The
            # copied one may be the very version that a person left.
            raise HarnessError("team_model_refused") from None
        for slot, target in without:
            target |= {"providerInstanceId": provider, "model": copied}
            slot["expected_provider"], slot["expected_model"] = provider, copied
        warnings = snapshot.record.notes()
    if len(items) > 1:
        return BATCH, {"clientRequestId": batch, "threads": items}, warnings
    target = dict(slot_targets[0])
    single: Doc = {
        "clientRequestId": batch,
        "notifyOnCompletion": True,
        "title": items[0]["title"],
        "message": items[0]["prompt"],
    }
    if target:
        options = target.get("options")
        target.setdefault("providerInstanceId", provider)
        require(
            target.get("providerInstanceId") and target.get("model"), "single_target"
        )
        slots[0]["expected_provider"] = target.get("providerInstanceId")
        slots[0]["expected_model"] = target.get("model")
        single["modelSelection"] = {
            "instanceId": target["providerInstanceId"],
            "model": target["model"],
            **({"options": options} if options else {}),
        }
    return SINGLE, single, warnings


def _ready(
    t: Doc, version: int, role: str, meta: Doc, pending: str | None = None
) -> None:
    require(t["version"] == version, "stale")
    require(
        role == "reviewer" or (t["workflow"] and (t["parent"] or role != "owner")),
        "linked_plan",
    )
    require(not t["cancelled"], "cancelled")
    require(
        t["job_ids"] == ([pending] if pending else []) and not t["proposal_ids"],
        "reconcile",
    )
    require(not t["stale_evidence"], "waiting")
    if role == "reviewer":
        require(
            t["owner"]
            and not t["owner_retired"]
            and not t["hold"]
            and not t.get("next_due")
            and not (t["current_proof"] and t["verdict"] == "pass"),
            "thread_role",
        )
        require(
            t["reviewer"] in (None, meta["lead"], meta["successor"])
            or t["judge_retired"]
            or t["review_exposure"] == "informed",
            "role_changed",
        )
        require(
            not any(
                q.get("author") == t["reviewer"]
                for q in t["questions"]
                if t["reviewer"]
            ),
            "unresolved",
        )
        return
    require(t["read_only"] or t["claims"], "claims")
    if role == "replace":
        # A missing host observation alone cannot authorize overlapping writers.
        require(
            t["owner"]
            and (t.get("handback") or (t["owner_retired"] and not t["hold"]))
            and not t["lead_duty"]
            and not t["current_proof"],
            "thread_role",
        )
    else:
        require(role == "owner" and not t["owner"] and not t["hold"], "assigned")
    require(
        not t["waiting"]
        and not t["questions"]
        and not any(x.get("goal", {}).get("held") for x in t["needs"]),
        "waiting",
    )


def split(
    store: Store,
    who: str,
    generation: int,
    request: str,
    tasks: list[tuple[str, int]],
    *,
    roles: dict[str, str] | None = None,
) -> Doc:
    """Reserve one ordered native call against already protected, linked outcomes."""
    require(0 < len(tasks) <= HOST_PAGE, "thread_page")
    instance, host = verify_lead(store, who, generation)
    with store.open(write=True) as db:
        v = View(store, db, who)
        require(v.meta["instance"] == instance, "policy")
        return reserve(v, request, tasks, generation, roles=roles, host=host)


def verify_lead(store: Store, who: str, generation: int) -> tuple[str, Doc]:
    with store.open() as db:
        v = View(store, db, who)
        _lead(v, generation)
        project = v.meta["host_project"]
    return v.meta["instance"], _verify(store, project, who, "lead")


def reserve(
    v: View,
    request: str,
    tasks: list[tuple[str, int]],
    generation: int,
    *,
    roles: dict[str, str] | None = None,
    host: Doc | None = None,
) -> Doc:
    _lead(v, generation)
    who, store, db, m = v.actor, v.store, v.db, v.meta
    require(0 < len(tasks) <= HOST_PAGE, "thread_page")
    versions = {key(name): positive(version) for name, version in tasks}
    require(len(versions) == len(tasks), "duplicate")
    key(request)
    roles = roles or {}
    require(
        roles.keys() <= versions.keys()
        and set(roles.values()) <= {"reviewer", "replace"},
        "thread_role",
    )
    fingerprint = digest(["project-threads", generation, tasks, roles])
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
        role = roles.get(name, "owner")
        _ready(t, version, role, m)
        tag = request if i == 0 else digest(["project-slot", request, i])
        slots.append(
            {
                "id": name,
                "version": version,
                "read_only": t["read_only"] or role == "reviewer",
                "role": role,
                "destination": "@reviewer" if role == "reviewer" else name,
                "request": tag,
                "effect": digest([m["instance"], who, tag]),
            }
        )
    tool, args, warnings = _request(store, m, slots, host or {})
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
                "role": slot["role"],
                "batch": effects[0],
                "index": i,
                **(
                    {"expected_provider": slot["expected_provider"]}
                    if slot.get("expected_provider")
                    else {}
                ),
                **(
                    {"expected_model": slot["expected_model"]}
                    if slot.get("expected_model")
                    else {}
                ),
                **({"effects": effects} if not i else {}),
            }
        )
    updates.register(v, _thread(who))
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
             j.value->>'destination','pending',e.seq,NULL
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
        **({"warnings": warnings} if warnings else {}),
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
        _ready(
            t,
            x["version"],
            json.loads(x["detail"]).get("role", "owner"),
            v.meta,
            x["id"],
        )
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
    from .engine import Change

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
        request = digest(["join", effect])
        accepted = db.execute(
            """SELECT e.task,e.seq,b.detail FROM effects e JOIN tasks t ON e.task=t.id
          JOIN events b ON b.seq=e.seq WHERE e.id=? AND e.state='complete' AND b.actor=? AND b.request=?
          AND (t.owner=b.actor OR t.reviewer=b.actor) AND NOT t.cancelled
          AND NOT EXISTS(SELECT 1 FROM retired r WHERE r.actor=b.actor)""",
            (effect, who, request),
        ).fetchone()
        if accepted:
            return {
                "id": accepted["task"],
                "position": accepted["seq"],
                "role": json.loads(accepted["detail"]).get("role", "owner"),
                "replayed": True,
            }
        require(
            proof.get("sender") == m["lead"]
            and who != m["lead"]
            and who != m["successor"],
            "thread_origin",
        )
        issuer = View(store, db, m["lead"])
        slot = _reserved(issuer, [effect])[0]
        record = json.loads(slot["detail"])
        t = slot["task_row"]
        role = record.get("role", "owner")
        if "expected_provider" in record or "expected_model" in record:
            exp_provider = record.get("expected_provider")
            exp_model = record.get("expected_model")
        else:
            expected_target = role_target(m, role)
            exp_model = expected_target.get("model") or m["model"]
            exp_provider = expected_target.get("providerInstanceId") or m["provider"]
        require(
            record.get("host") in (BATCH, SINGLE)
            and proof.get("prompt")
            == digest(
                _prompt(store, effect, t["read_only"] or role == "reviewer", role)
            )
            and (not exp_model or exp_model == proof.get("model"))
            and (not exp_provider or exp_provider == proof.get("provider")),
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
            "owner": t["owner"] if role == "reviewer" else who,
            **(
                {"reviewer": who, "previous_reviewer": t["reviewer"]}
                if role == "reviewer"
                else {}
            ),
            "role": role,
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
        if role != "reviewer":
            focus.reopen(db, t["id"], seq)
            if role == "replace" and t.get("handback"):
                from . import workflows

                db.execute(
                    "UPDATE tasks SET hold=NULL,handback=NULL WHERE id=?", (t["id"],)
                )
                workflows.publish_goal(issuer, t["id"], seq)
        updates.register(actor, thread, joined=seq)
        db.execute("UPDATE launches SET consumed=1 WHERE id=?", (effect,))
        db.execute(
            "UPDATE effects SET seq=?,state='complete',receipt=? WHERE id=?",
            (seq, doc["receipt"], effect),
        )
        return {"id": t["id"], "role": role, "position": seq, "replayed": False}


def _launches(v: View, rows: list[Doc]) -> dict[str, Doc]:
    page = canonical([t["id"] for t in rows if t["job_ids"]])
    if page == "[]":
        return {}
    return {
        e["task"]: dict(e)
        for e in v.db.execute(
            """SELECT e.task,e.id effect, d.ts, json_extract(d.detail,'$.host') tool,
          json_extract(d.detail,'$.batch') batch,json_extract(d.detail,'$.index') slot,
          json_extract(d.detail,'$.role') role
          FROM json_each(?) j CROSS JOIN effects e INDEXED BY outstanding ON e.task=j.value AND e.state='pending'
          CROSS JOIN events d ON d.seq=e.seq WHERE e.kind='launch'""",
            (page,),
        )
    }


def _next(t: Doc, state: str, launch: Doc | None) -> str:
    if launch:
        return "reconcile_launch"
    stage = t["status"]
    if stage in ("review", "reported", "awaiting_reviewer"):
        return "check_review"
    if stage == "reassign":
        return "check_handback" if t["owner_retired"] else "check_review"
    if stage in (
        "returned",
        "scheduled",
        "waiting",
        "challenged",
        "paused",
        "goal_held",
        "reconcile",
        "cleanup_due",
        "evidence_changed",
    ):
        return stage
    if not t["owner"]:
        return "assign"
    return "check_handback" if state == "unconfirmed" else "continue"


def roster(store: Store, who: str, after: int, limit: int, position: int | None) -> Doc:
    """One host sample, then a fresh scoped read. Never retry under a writer lock."""
    with store.open() as db:
        v = View(store, db, who)
        require(v.lead or who == v.meta["successor"], "lead_only")
        require(enabled(v), "project_threads")
        if position is not None:
            require(positive(position) == v.meta["updated"], "changed")
        board = v.board(after, limit, active=True)
        project = v.meta["host_project"]
        initial = _launches(v, board["tasks"])
    owners = sorted(
        {x for t in board["tasks"] for x in (t["owner"], t["reviewer"]) if x}
    )
    requests = {
        row["effect"]: {k: row[k] for k in ("batch", "slot", "tool")}
        for row in initial.values()
        if row["tool"] in (BATCH, SINGLE)
    }
    states: Doc = {}
    probes: Doc = {}
    if owners or requests:
        packet = delivery.client(store, project)(
            {
                "inspect": True,
                "purpose": "roster",
                "projectId": project,
                "actors": owners,
                **({"starts": requests} if requests else {}),
            }
        )
        states = packet["states"]
        probes = packet.get("starts", {})
        current = ("preparing", "queued", "starting", "running", "waiting")
        require(
            type(states) is dict
            and states.keys() <= set(owners)
            and all(t in current for t in states.values()),
            "transport",
        )
        require(
            type(probes) is dict
            and probes.keys() <= requests.keys()
            and all(t in current for t in probes.values()),
            "transport",
        )
    with store.open() as db:
        fresh = View(store, db, who)
        require(
            fresh.meta["instance"] == v.meta["instance"]
            and enabled(fresh)
            and fresh.meta["generation"] == v.meta["generation"]
            and (fresh.lead or who == fresh.meta["successor"]),
            "changed",
        )
        original = board["position"]
        changed = fresh.meta["updated"] != original
        if changed:
            # Progress, joins and unrelated writes must not starve the lead.
            # Discard stale associations. Unseen owners remain unconfirmed.
            board = fresh.board(after, limit, active=True)
        rows: list[Doc] = board["tasks"]
        pending = _launches(fresh, rows) if changed else initial
        visible = sorted({x for t in rows for x in (t["owner"], t["reviewer"]) if x})
        routes = {
            x["actor"]: x["thread"]
            for x in db.execute(
                """SELECT r.actor,r.thread FROM
            json_each(?) j CROSS JOIN routes r ON r.actor=j.value
            WHERE NOT EXISTS(SELECT 1 FROM retired o WHERE o.actor=r.actor)""",
                (canonical(visible),),
            )
        }
    items: list[Doc] = []
    for t in rows:
        owner = t["owner"]
        state = states.get(owner, "unconfirmed") if owner else "unassigned"
        launch = pending.get(t["id"])
        pending_state = None
        if launch:
            pending_state = probes.get(launch["effect"], "unconfirmed")
        items.append(
            {
                "id": t["id"],
                "version": t["version"],
                "parent": t["parent"],
                "status": t["status"],
                "owner": owner,
                "host": state,
                "reviewer_host": states.get(t["reviewer"], "unconfirmed")
                if t["reviewer"]
                else "unassigned",
                **({"owner_thread": routes[owner]} if owner in routes else {}),
                **(
                    {"reviewer_thread": routes[t["reviewer"]]}
                    if t["reviewer"] in routes
                    else {}
                ),
                "pending_launches": [launch["effect"]] if launch else [],
                **(
                    {
                        "pending_role": launch["role"],
                        "pending_host": pending_state,
                        "pending_seconds": max(0, fresh.now - launch["ts"]),
                    }
                    if launch
                    else {}
                ),
                "next": _next(t, state, launch),
            }
        )
    return {
        "generation": board["generation"],
        "position": board["position"],
        "next": board["next"],
        "observed_from": original,
        "changed_during_probe": changed,
        "tasks": items,
        "lead_owned": [t["id"] for t in rows if t["owner"] == v.meta["lead"]],
        "note": "Host presence and task status are separate. Pending host matches are hints only. Verify an original attempt before replacing anyone.",
    }


def take(
    store: Store,
    who: str,
    objective: str,
    done_when: str,
    claims: list[str],
    workflow: str,
) -> Doc:
    """Start work in a human-created thread without impersonating the project lead.

    Prove the actor and source independently of tool input. Do not copy any
    prompt. A worker already under an assignment cannot discard its limits.
    """
    from .commands import check_fields
    from .engine import Change

    require(workflow in ("change", "journey", "diagnosis"), "workflow")
    require((workflow == "diagnosis") == (not claims), "claims")
    with store.open() as db:
        initial = View(store, db, who)
        require(not initial.wide and enabled(initial), "thread_origin")
        project = initial.meta["host_project"]
    proof = _verify(store, project, who, "direct")
    source = opaque(proof.get("direct"))
    tag = digest(["direct", initial.meta["instance"], who, source])
    name = "direct-" + tag[:20]
    with store.open(write=True) as db:
        v = Change(store, db, who)
        require(
            not v.wide
            and enabled(v)
            and v.meta["instance"] == initial.meta["instance"]
            and v.meta["generation"] == initial.meta["generation"],
            "changed",
        )
        doc: Doc = {
            "op": "plan",
            "workflow": workflow,
            "generation": v.meta["generation"],
            "source": "T3 user request " + source[:20],
            "id": name,
            "request": tag,
            "objective": objective,
            "done_when": done_when,
            "owner": "self",
            "claims": sorted({claim_key(c) for c in claims}),
        }
        check_fields(doc)
        if v.meta["member"]:
            prior = db.execute(
                """SELECT 1 FROM tasks t JOIN events e ON e.seq=t.created
                WHERE t.id=? AND t.owner=? AND e.actor=? AND e.request=? AND NOT t.cancelled""",
                (name, who, who, tag),
            ).fetchone()
            if not prior:
                # Independent user work proceeds even when an earlier assigned or direct
                # task awaits a reviewer or holds disjoint claims. Only block if the same
                # thread has an unresolved external effect on an active task.
                require(
                    not db.execute(
                        """SELECT 1 FROM tasks t JOIN effects e ON e.task=t.id
                        WHERE t.owner=? AND t.cancelled=0 AND e.state='pending' AND e.kind!='launch'
                        LIMIT 1""",
                        (who,),
                    ).fetchone(),
                    "reconcile",
                )
        result = v.execute(doc, "plan", direct=True)
        # Mark direct user work immediately read and applied so independent requests
        # proceed without mandatory pre-edit ceremony, while preserving review & claim gates.
        version = result["position"]
        if not result["replayed"]:
            db.execute(
                """INSERT INTO seen(actor,task,version,applied,disposition) VALUES(?,?,?,1,'direct')
                ON CONFLICT(actor,task) DO UPDATE SET version=excluded.version,applied=1,disposition='direct'""",
                (who, name, version),
            )
            db.execute(
                """INSERT INTO sessions(actor,task) VALUES(?,?)
                ON CONFLICT(actor) DO UPDATE SET task=excluded.task""",
                (who, name),
            )
        updates.register(v, _thread(who))
        return {**result, "id": name, "generation": v.meta["generation"]}
