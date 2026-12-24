"""Readable private snapshots. All untrusted fields are rendered as text nodes."""

from __future__ import annotations

from importlib.resources import files

from . import focus
from .store import Doc, canonical

STEPS = {
    "goal_held": "A shared outcome is on hold. Resolve it before advancing this part.",
    "investigate": "Trace the producer, affected consumers and a disconfirming test before comparing proposals.",
    "challenged": "Answer the open objection with evidence. Its author or the operator must resolve it.",
    "returned": "Revisit the next check, confirm ownership and resume explicitly.",
    "scheduled": "Review completed. Keep the next cleanup due date visible.",
    "cleanup_due": "Open the next read-only inventory with team renew. No files are removed.",
    "refresh": "Read the latest inputs.",
    "read": "Apply the change or challenge the premise.",
    "disputed": "Resolve the worker's objection.",
    "review": "Record an independent assessment, then check the evidence.",
    "awaiting_reviewer": "Evidence saved. Assign an independent reviewer to this submission.",
    "verified": "Current evidence accepted. Release is separate.",
    "reported": "Bind an independent reviewer before using this result as a prerequisite.",
    "changes_requested": "Address the finding and submit fresh evidence.",
    "paused": "A decision is holding this task.",
    "unassigned": "Check current owners. Assign an existing worker or start an authorized linked thread.",
    "waiting": "Wait for the required tasks to pass.",
    "evidence_changed": "Recheck the linked decision records.",
    "reconcile": "Inspect the outstanding action at its destination before retrying.",
    "working": "Continue with the current inputs.",
    "cancelled": "No further actions.",
    "reassign": "The earlier lead retired. Reassign this work.",
    "reclaim": "Reserve the resources again before continuing.",
}


def text(state: Doc) -> str:
    lines = [
        f"{state['workspace']}   ·   Lead {state['generation']}   ·   {state['state']}   ·   Due {state['due']}",
        f"Project position {state['position']}",
    ]
    for row in state["tasks"]:
        label = row["status"]
        parent = f"  ↳ {row['parent']} / " if row["parent"] else ""
        lines.append(
            f"{parent}{row['id']}  v{row['version']}  {label}  {row['objective']}"
        )
        lines.append("    " + STEPS[label] + (" Overdue." if row["overdue"] else ""))
        if row["hold"]:
            lines.append("    Hold · " + row["hold"])
        if row["active_failure"] and row["reason"]:
            lines.append("    Return for changes · " + row["reason"])
        if row["waiting"]:
            lines.append("    Waiting for · " + ", ".join(row["waiting"]))
        if row["status"] == "review":
            reviewer = row["reviewer_label"] or "Session " + row["reviewer"][:8]
            lines.append("    Reviewer · " + reviewer)
        if row["due"]:
            lines.append("    Due · " + row["due"])
    if not state["tasks"]:
        lines.append("No tasks on this page.")
    if state["next"] is not None:
        lines.append(f"Continue with harness team board --after {state['next']}")
    return "\n".join(lines)


def html(state: Doc) -> str:
    data = (
        canonical({"state": state, "steps": STEPS, "closed": focus.CLOSED})
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    page = files(__package__).joinpath("board.html").read_text(encoding="utf-8")
    return page.replace("__PROJECT_DATA__", data)
