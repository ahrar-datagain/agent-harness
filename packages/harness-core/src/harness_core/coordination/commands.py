"""Validate explicit intents. Free-form notes, prompts and evidence cannot become commands."""

from __future__ import annotations

import json
import re
import secrets
from datetime import UTC, date, datetime, time
from typing import cast

from harness_core import decisions, leak
from harness_core.checks import assignment

from .store import (
    Doc,
    Store,
    canonical,
    claim_key,
    clean,
    digest,
    identity,
    key,
    opaque,
    positive,
    require,
)

# Required fields, optional fields. The action and request are bound together,
# not parsed out of a natural language message or an untrusted artifact.
OPS: dict[str, tuple[str, str]] = {
    "label": ("member label", ""),
    "topic": ("id version note source", "origin editor contract evidence reconsider"),
    "work": (
        "id objective done_when",
        "parent needs after owner reviewer claims ticket due pins retain_reason",
    ),
    "plan": (
        "id objective done_when workflow source",
        "parent needs after owner reviewer claims ticket due pins cadence_hours metric contributes retain_reason",
    ),
    "protect": ("id version workflow source", "cadence_hours metric"),
    "reference": ("id version reference", ""),
    "challenge": ("id version reason evidence reconsider", ""),
    "examine": ("id version note evidence counterexample reconsider exposure", ""),
    "answer": ("id version challenge note evidence", ""),
    "resolve": ("id version challenge reply reason evidence", ""),
    "return": ("id version reason evidence next_action", ""),
    "renew": ("id version last_pass", ""),
    "correct": (
        "id version reason",
        "objective done_when needs after claims due ticket pins",
    ),
    "assign": ("id version owner", "reviewer previous_reviewer retain_reason"),
    "pause": ("id version reason", ""),
    "resume": ("id version reason", ""),
    "cancel": ("id version reason", ""),
    "apply": ("id version note", "stance evidence interfaces"),
    "dispute": ("id version note", ""),
    "investigate": (
        "id version note evidence counterexample reconsider",
        "trace exposure",
    ),
    "progress": ("id version note", "evidence stage revision"),
    "measure": ("id version revision environment evidence timing", ""),
    "submit": (
        "id version evidence result",
        "counts outcome_proof integration measurement",
    ),
    "assess": (
        "id version submission note counterexample reconsider",
        "exposure evidence",
    ),
    "review": ("id version submission verdict reason", "stance evidence"),
    "prepare": ("id version action target", ""),
    "approve": ("id version effect", ""),
    "withdraw": ("id version effect reason", ""),
    "release": ("id version", ""),
    "begin": ("id version effect", ""),
    "finish": ("id effect receipt outcome", ""),
    "dispatch": ("id version", ""),
    "bind": ("id version effect owner receipt", "reviewer"),
    "handover": ("position successor", ""),
    "accept": ("position", "cut note counterexample"),
    "settings": (
        "position",
        "term_hours notice_hours routing model provider model_options budget review delivery successor role_policy",
    ),
    "extend": ("position reason", ""),
}


def actor(value: object, me: str) -> str:
    return me if value == "self" else opaque(value)


def screen(data: Doc) -> None:
    # Private summaries may name the project. Apply built-in credential and
    # personal data checks; no project text is sent by the active relay.
    require(leak.scan_fields(leak.Ruleset.local(), data).ok, "private")
    require(not re.search(r"https?://[^\s]+(?:[?]|@)", canonical(data)), "private")


def check_fields(doc: Doc) -> str:
    mode = key(doc.get("op"))
    require(mode in OPS, "operation")
    required, optional = (set(s.split()) for s in OPS[mode])
    require(
        required <= doc.keys()
        and doc.keys() <= required | optional | {"op", "request", "generation"},
        "fields",
    )
    key(doc.get("request"))
    positive(doc.get("generation"))
    if "id" in doc:
        key(doc["id"])
    if "version" in doc:
        positive(doc["version"], zero=mode == "topic")
    for x in (
        "position",
        "submission",
        "challenge",
        "reply",
        "last_pass",
        "cadence_hours",
        "measurement",
    ):
        if x in doc:
            positive(doc[x])
    for x in (
        "note",
        "objective",
        "done_when",
        "source",
        "reason",
        "counterexample",
        "reconsider",
        "evidence",
        "target",
        "receipt",
        "result",
        "next_action",
        "retain_reason",
        "environment",
        "revision",
    ):
        if x in doc:
            clean(doc[x])
    for x in ("action", "effect", "outcome", "verdict"):
        if x in doc:
            key(doc[x])
    if "exposure" in doc:
        require(doc["exposure"] in ("fresh", "informed"), "exposure")
    if "stance" in doc:
        require(doc["stance"] in ("retain", "revise"), "stance")
    if "cut" in doc:
        opaque(doc["cut"])
    if "contributes" in doc:
        require(type(doc["contributes"]) is bool, "fields")
    if "stage" in doc or mode == "progress" and "revision" in doc:
        require(
            doc.get("stage")
            in (
                "prototype",
                "source",
                "tested",
                "integrated",
                "deployed",
                "observed",
                "certified",
            )
            and doc.get("evidence")
            and doc.get("revision"),
            "stage",
        )
    screen(doc)
    return mode


def term_seconds(hours: object, now: int) -> int:
    seconds = positive(hours) * 3600
    require(now + seconds <= 253402300799, "term")
    return seconds


def deadline(value: object) -> int | None:
    if value is None:
        return None
    d = clean(value)
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", d):
        target = datetime.combine(date.fromisoformat(d), time(23, 59, 59), UTC)
    else:
        target = datetime.fromisoformat(d)
        require(target.tzinfo is not None, "due")
    return int(target.timestamp())


def names(raw: object) -> list[str]:
    require(type(raw) is list, "list")
    result = [key(x) for x in cast(list[object], raw)]
    require(len(result) == len(set(result)), "duplicate")
    return sorted(result)


def pins(raw: object, meta: Doc) -> list[object]:
    """Keep the first occurrence of each scoped team input version."""
    require(type(raw) is list, "pins")
    unique: dict[decisions.VersionRef, object] = {}
    for p in cast(list[object], raw):
        version = decisions.VersionRef.from_dict(p)
        ref = version.ref.key
        require(
            (ref.tenant, ref.project) == (meta["tenant"], meta["project_key"]), "pins"
        )
        unique.setdefault(version, p)
    return list(unique.values())


def resources(meta: Doc, task: str, seq: int, items: object) -> list[str]:
    # The same resource ID represents a function, file, interface or migration.
    # Shared scopes must use the same resource ID, regardless of checkout path.
    require(type(items) is list, "list")
    result = [claim_key(x) for x in cast(list[object], items)]
    require(len(result) == len(set(result)), "duplicate")
    result = sorted(result)
    if not result:
        return result
    tenant = meta["tenant"] or meta["root"]
    project = meta["project_key"] or meta["instance"]
    unit = digest(task)
    claims = assignment.Claims(
        tenant,
        project,
        unit,
        unit,
        seq,
        tuple(
            assignment.Resource(digest(name), tenant, project, unit) for name in result
        ),
    )
    require(assignment.check_claims(claims).verdict == "allow", "claims")
    return result


def check_counts(counts: object) -> None:
    require(type(counts) is dict, "counts")
    values = cast(Doc, counts)
    require(set(values) == {"total", "passed", "failed", "skipped", "errors"}, "counts")
    require(
        positive(values["total"])
        == sum(positive(v, zero=True) for k, v in values.items() if k != "total"),
        "counts",
    )
    require(values["passed"] == values["total"], "incomplete_checks")


def initialize(
    store: Store,
    lead: str,
    *,
    name: str,
    term_hours: int = 24,
    host_project: str | None = None,
    tenant: str | None = None,
    project_key: str | None = None,
) -> Doc:
    opaque(lead)
    clean(name)
    if host_project is not None:
        clean(host_project)
    if tenant is not None or project_key is not None:
        opaque(tenant)
        opaque(project_key)
    screen({"name": name})
    with store.initialize() as db:
        now = store.now()
        instance = secrets.token_hex(32)
        db.execute(
            """INSERT INTO project VALUES
          (1,?,?,?,?,1,?,?,NULL,0,1,?,'manual',NULL,NULL,1,0,?,?,?)""",
            (
                identity(store.root),
                instance,
                name,
                lead,
                now,
                term_seconds(term_hours, now),
                now,
                host_project,
                tenant,
                project_key,
            ),
        )
        db.execute(
            "INSERT INTO events VALUES(1,?,?,1,'init','project','init',?,'{}')",
            (now, lead, digest(instance)),
        )
    return {"generation": 1, "lead": lead, "position": 1, "term_hours": term_hours}


def decode(raw: str) -> Doc:
    from .store import unique

    value = json.loads(raw, object_pairs_hook=unique)
    require(type(value) is dict, "fields")
    return cast(Doc, value)
