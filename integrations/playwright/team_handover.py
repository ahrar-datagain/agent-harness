"""Render a private demonstration with only synthetic project state, without network."""

from __future__ import annotations

import itertools
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from harness_core import clock, paths
from harness_core.coordination import board, commands, engine
from harness_core.coordination.store import Doc, Store, actor_for_thread
from harness_core.coordination.view import View


def sample(home: Path) -> str:
    root = home / "project"
    root.mkdir()
    start = 1_800_000_000_000_000_000
    timer = clock.ManualClock(start)
    store = Store(paths.resolve({"HOME": str(home)}), root, timer=timer)
    lead, successor, checker, viewer, person, recovery = map(
        actor_for_thread, ("lead", "night", "schedule", "audit", "operator", "restore")
    )
    commands.initialize(store, lead, name="Release desk · Example")
    ids = itertools.count()

    def send(op: str, task: str | None = None, who: str = lead, **fields: Any) -> Doc:
        d: Doc = {
            "generation": 1,
            "op": op,
            "request": f"example-{next(ids)}",
            **fields,
        }
        if task:
            d["id"] = task
        return engine.execute(store, who, d, operator=who == person)

    for identity, label in (
        (lead, "Day lead"),
        (successor, "Night lead"),
        (checker, "Scheduler"),
        (viewer, "Release review"),
        (recovery, "Recovery"),
    ):
        send("label", member=identity, label=label)
    fields = {
        "configuration": "immutable revision",
        "owner": "current deployment",
        "identity": "job ID",
        "status": "live reader",
    }
    send(
        "topic",
        "rollout",
        origin="interface",
        source="protocol-3",
        note="The job keeps its identity across a shift change.",
        version=0,
        contract=fields,
    )
    send(
        "topic",
        "shortcut",
        origin="proposal",
        source="lead note",
        note="Try reducing the observation period.",
        version=0,
    )
    task = "schedule"

    def prepare(name: str, who: str, version: int) -> None:
        engine.refresh(store, who, name)
        send(
            "investigate",
            name,
            who,
            version=version,
            note="An unfinished job can still be healthy.",
            exposure="fresh",
            counterexample="A healthy worker might be serving the old revision.",
            reconsider="Compare the reader to the requested revision.",
            trace={
                "producer": "release scheduler",
                "consumer": "recovery worker",
                "test": "read a job after dispatch",
            },
            evidence="timeline-8",
        )
        send(
            "apply",
            name,
            who,
            version=version,
            note="Track the job all the way to serving.",
            stance="retain",
            evidence="trace-8",
            interfaces={"rollout": fields},
        )

    grouped: Doc = {
        "workflow": "delivery",
        "source": "request-17",
        "needs": ["rollout", "shortcut"],
        "reviewer": viewer,
    }
    version = send(
        "plan",
        task,
        objective="Serve the tested revision",
        done_when="A second reader sees the requested revision in under 10 minutes.",
        metric={
            "name": "Time to serving",
            "unit": "seconds",
            "from": "Dispatch",
            "to": "Serving",
            "rule": "below",
            "target": 600,
        },
        due="2027-01-16T08:30:00Z",
        owner=checker,
        **grouped,
    )["version"]
    prepare(task, checker, version)
    job = send(
        "prepare",
        task,
        checker,
        version=version,
        action="deploy",
        target="test-cluster",
    )["effect"]
    send("approve", task, person, version=version, effect=job)
    send("begin", task, checker, version=version, effect=job)
    peer = send(
        "plan",
        "recover",
        objective="Resume an interrupted release",
        done_when="Every worker follows the same deployment.",
        parent=task,
        owner=recovery,
        due="2027-01-16T07:45:00Z",
        **grouped,
    )["version"]
    prepare("recover", recovery, peer)
    send(
        "challenge",
        "recover",
        recovery,
        version=peer,
        reason="The scheduler and the worker name different deployments.",
        evidence="Two reader observations, run 42",
        reconsider="The same immutable revision appears on both sides.",
    )
    report = send(
        "plan",
        "measure",
        workflow="journey",
        source="request-18",
        owner=lead,
        objective="Confirm the final customer view",
        done_when="A finance reviewer can open the saved record after a reload.",
        parent=task,
        after=[task, "recover"],
    )["version"]
    send(
        "return",
        "measure",
        reason="Only the preview was checked.",
        next_action="Verify the saved record from another account.",
        version=report,
        evidence="preview-9",
    )
    send(
        "plan",
        "inventory",
        workflow="cleanup",
        owner=recovery,
        reviewer=viewer,
        source="maintenance-policy",
        cadence_hours=24,
        objective="Review old release copies",
        done_when="Identify the producer and every live caller before proposing retirement.",
        due="2027-01-16T08:00:00Z",
    )
    with store.open() as db:
        position = View(store, db, lead).meta["updated"]
    send("settings", who=person, successor=successor, position=position)
    timer.set(start + 86400 * 10**9)
    with store.open() as db:
        return board.html(View(store, db, successor).board(complete=True))


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(sample(Path(directory)))
