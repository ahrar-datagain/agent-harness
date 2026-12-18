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


def _call(command: list[str], payload: bytes = b"") -> bytes:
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
    require(_call(["t3", "--version"]) == f"t3 v{version}".encode(), "version")

    def send(data: Doc) -> Doc:
        reply = json.loads(
            _call(["node", "--no-warnings", str(target)], canonical(data).encode()),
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
            JOIN routes r ON r.actor=b.actor WHERE b.status='ready' ORDER BY b.upto,b.actor LIMIT ?""",
                (limit,),
            )
        ]
        return v.meta["host_project"], items, pos


def _reserve(store: Store, entry: Doc, project: str, batch: str) -> bool:
    with store.open(write=True) as db:
        v = View(store, db, entry["actor"])
        try:
            v.allowed()
        except HarnessError:
            db.execute("DELETE FROM outbox WHERE actor=?", (v.actor,))
            return False
        if not v.meta["delivery"] or v.meta["host_project"] != project:
            return False
        return (
            db.execute(
                """UPDATE outbox SET status='uncertain',through=upto,batch=?
          WHERE actor=? AND status='ready' AND upto=? AND actor NOT IN (SELECT actor FROM retired)
          AND EXISTS(SELECT 1 FROM routes WHERE actor=? AND thread=?)""",
                (batch, v.actor, entry["upto"], v.actor, entry["thread"]),
            ).rowcount
            == 1
        )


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
        thread = entry["thread"]
        require(actor_for_thread(thread) == entry["actor"], "identity")
        request = {"threadId": thread, "projectId": project}
        try:
            if send({**request, "inspect": True}) != {
                "verified": True,
                "status": "running",
            }:
                summary["deferred"] += 1
                continue
        except OSError, ValueError, HarnessError, subprocess.SubprocessError:
            summary["deferred"] += 1
            continue
        batch = digest([project, entry["actor"], entry["upto"]])
        if not _reserve(store, entry, project, batch):
            summary["deferred"] += 1
            continue
        try:
            reply = send({**request, "batch": batch, "text": NOTICE})
            require(
                reply["threadId"] == thread
                and reply["delivery"] in ("steered", "queued"),
                "receipt",
            )
            receipt = digest([clean(reply["runId"]), clean(reply["messageId"])])
        except (
            KeyError,
            TypeError,
            OSError,
            ValueError,
            HarnessError,
            subprocess.SubprocessError,
        ):
            summary["uncertain"] += 1
            continue
        with store.open(write=True) as db:
            db.execute(
                "UPDATE outbox SET status=?,receipt=? WHERE actor=? AND batch=? AND status='uncertain'",
                (reply["delivery"], receipt, entry["actor"], batch),
            )
        summary[reply["delivery"]] += 1
    return summary
