"""Forward a private wake-up hint via the existing pinned T3 delivery client.

No conversation text or task data crosses the boundary. Relays reserve a stable
batch before transport. An interrupted or uncertain submission awaits the
recipient's durable catch-up, never another launch or a blind repeat.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
from collections.abc import Callable

from harness_core import files, inbox
from harness_core.errors import HarnessError

from .store import (
    Doc,
    Store,
    actor_for_thread,
    canonical,
    clean,
    digest,
    opaque,
    positive,
    require,
    unique,
)
from .updates import prepare_outbox
from .view import View

NOTICE = "A shared Harness input changed. Run harness team inbox and harness team brief. Recheck affected work before acting. A notice grants no authority."
type Transport = Callable[[Doc], Doc]


def invoke_client(command: list[str], payload: bytes = b"") -> bytes:
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd="/",
        env={
            k: os.environ[k]
            for k in (
                "PATH",
                "HOME",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
                "XDG_DATA_HOME",
                "XDG_RUNTIME_DIR",
                "T3CODE_HOME",
                "T3CODE_ENVIRONMENT_ID",
            )
            if k in os.environ
        },
    ) as child:
        try:
            output, _ = child.communicate(payload, timeout=30)
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
        require(child.returncode == 0, "transport")
        return output.strip()


def client(store: Store, project: str) -> Transport:
    config = store.config
    binding_path = config.config / "delivery" / (inbox.identity(store.root) + ".json")
    binding = files.read_state(binding_path)
    if not isinstance(binding, dict):
        raise HarnessError("team_binding")
    require(
        binding.get("workspace") == str(store.root)
        and binding.get("projectId") == project,
        "binding",
    )
    bundle = opaque(binding.get("digest"))
    version = clean(binding.get("version"))
    target = config.data / "t3-client" / bundle / "deliver.mjs"
    require(hashlib.sha256(inbox.read_source(target)).hexdigest() == bundle, "bundle")
    require(invoke_client(["t3", "--version"]) == f"t3 v{version}".encode(), "version")

    def send(data: Doc) -> Doc:
        reply = json.loads(
            invoke_client(
                ["node", "--no-warnings", str(target)], canonical(data).encode()
            ),
            object_pairs_hook=unique,
        )
        require(type(reply) is dict, "transport")
        return reply

    return send


def _ready(
    store: Store, who: str, limit: int, operator: bool
) -> tuple[str, list[Doc], int]:
    with store.open(write=True) as db:
        v = View(store, db, who, operator=operator)
        v.allowed()
        require(v.meta["delivery"] and v.meta["host_project"], "delivery_disabled")
        pos = prepare_outbox(v, limit)
        items = [
            dict(row)
            for row in db.execute(
                """SELECT b.actor,b.upto,r.thread FROM outbox b
            JOIN routes r ON r.actor=b.actor WHERE b.status IN ('ready','deferred')
            AND b.actor NOT IN (SELECT actor FROM retired)
            AND (b.actor IN (SELECT lead FROM project UNION SELECT successor FROM project)
              OR EXISTS(SELECT 1 FROM tasks WHERE owner=b.actor OR reviewer=b.actor)
              OR EXISTS(SELECT 1 FROM topics WHERE editor=b.actor))
            ORDER BY b.status DESC,b.upto,b.actor LIMIT ?""",
                (limit,),
            )
        ]
        return v.meta["host_project"], items, pos


def _reserve(store: Store, project: str, entries: list[Doc]) -> list[Doc]:
    """Reserve one page after the preflight. A new revocation wins the race."""
    with store.open(write=True) as db:
        state = db.execute("SELECT delivery,host_project FROM project").fetchone()
        if not state["delivery"] or state["host_project"] != project:
            return []
        wanted = canonical(entries)
        # Recheck both membership and the exact outstanding position. A
        # transport response cannot create a new destination or a grant.
        rows = db.execute(
            """WITH
          candidates AS MATERIALIZED (
             SELECT j.value->>'actor' actor,j.value->>'thread' thread,
                 j.value->>'upto' upto,j.value->>'batch' batch,j.value->>'active' active FROM json_each(?) j
          ), eligible AS (
             SELECT c.* FROM candidates c JOIN routes r ON r.actor=c.actor AND r.thread=c.thread
             WHERE c.actor NOT IN (SELECT actor FROM retired)
               AND (c.actor IN (SELECT lead FROM project UNION SELECT successor FROM project)
                OR EXISTS (SELECT 1 FROM tasks WHERE owner=c.actor OR reviewer=c.actor)
                OR EXISTS (SELECT 1 FROM topics WHERE editor=c.actor))
          )
          UPDATE outbox SET status=CASE WHEN e.active THEN 'uncertain' ELSE 'deferred' END,
            through=e.upto,batch=e.batch
          FROM eligible e WHERE outbox.actor=e.actor AND outbox.upto=e.upto
            AND outbox.status IN ('ready','deferred')
          RETURNING actor,status""",
            (wanted,),
        )
        active = {r["actor"] for r in rows if r["status"] == "uncertain"}
        return [r for r in entries if r["actor"] in active]


def _page(
    send: Transport, project: str, entries: list[Doc], *, inspect: bool
) -> list[Doc]:
    notices = [
        {"threadId": e["thread"], **({} if inspect else {"batch": e["batch"]})}
        for e in entries
    ]
    payload: Doc = {"projectId": project, "inspect": inspect, "notices": notices}
    if not inspect:
        payload["text"] = NOTICE
    try:
        replies: list[Doc] = send(payload)["items"]
        require(type(replies) is list and len(replies) == len(entries), "transport")
        require(
            all(
                type(reply) is dict and reply.get("threadId") == row["thread"]
                for row, reply in zip(entries, replies, strict=True)
            ),
            "receipt",
        )
        return replies
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        HarnessError,
        subprocess.SubprocessError,
    ):
        if inspect:
            raise HarnessError("team_transport") from None
        return [{} for _ in entries]


def relay(
    store: Store,
    who: str,
    *,
    limit: int = 50,
    operator: bool = False,
    transport: Transport | None = None,
) -> Doc:
    project, items, pos = _ready(store, who, positive(limit), operator)
    summary: Doc = {
        "through": pos,
        "steered": 0,
        "queued": 0,
        "uncertain": 0,
        "deferred": 0,
    }
    if not items:
        return summary
    send = transport or client(store, project)
    for entry in items:
        require(actor_for_thread(entry["thread"]) == entry["actor"], "identity")
        entry["batch"] = digest([project, entry["actor"], entry["upto"]])
    seen = _page(send, project, items, inspect=True)
    for entry, record in zip(items, seen, strict=True):
        entry["active"] = (
            record.get("verified") is True and record.get("status") == "running"
        )
    ready = _reserve(store, project, items)
    summary["deferred"] = len(items) - len(ready)
    if not ready:
        return summary
    delivered = _page(send, project, ready, inspect=False)
    confirmed: list[Doc] = []
    for entry, reply in zip(ready, delivered, strict=True):
        try:
            require(reply["delivery"] in ("queued", "steered"), "receipt")
            receipt = digest([clean(reply["runId"]), clean(reply["messageId"])])
        except KeyError, TypeError, ValueError, HarnessError:
            summary["uncertain"] += 1
            continue
        confirmed.append(
            {
                "status": reply["delivery"],
                "receipt": receipt,
                "actor": entry["actor"],
                "batch": entry["batch"],
            }
        )
        summary[reply["delivery"]] += 1
    if confirmed:
        with store.open(write=True) as db:
            db.execute(
                """UPDATE outbox SET status=j.value->>'status',receipt=j.value->>'receipt'
                FROM json_each(?) j WHERE actor=j.value->>'actor' AND batch=j.value->>'batch'
                AND status='uncertain'""",
                (canonical(confirmed),),
            )
    return summary
