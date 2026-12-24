"""Clock boundaries, access changes and page costs for reading an issue."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from harness_guardd import ticket_context as ctx
from harness_guardd import ticket_gate as gate
from harness_guardd import ticket_share as share
from harness_guardd.ticket_reader import StdioReader
from harness_tickets.contract import Document, Problem


def uid(n: int) -> str:
    return str(UUID(int=n + 1))


class Pages(StdioReader):
    """The real stdio reader maps each page call to this instrumented endpoint."""

    def __init__(self, count: int, files: int, notes: int, history: int = 1):
        self.count, self.files, self.notes, self.history = count, files, notes, history
        self.calls: Counter[str] = Counter()
        self.summary: Document = {
            "artifacts_visible": True,
            "artifact_count": files,
            "issue_version": None,
            "updated_at": None,
            "visibility_hash": "fence" if files else None,
        }
        self.work: Document = {
            "todo_count": count,
            "criterion_count": 0,
            "missing_definition": True,
        }
        self.row: Document = {
            "key": "EX-1",
            "version": 10001,
            "project": "EX",
            "status_category": "in_progress",
            "status": "doing",
            "context_summary": self.summary,
            "work": self.work,
            "comments": {"items": [], "next": None, "total": 0},
            "assignee": {"person": {"id": "worker"}},
            "permissions": {"edit": True},
        }
        self.pin = "demo"
        self.actor = "worker"

    def call(self, tool: str, **args: Any) -> Document:
        self.calls[tool] += 1
        if tool == "whoami":
            return {
                "person": {"id": self.actor},
                "workspace": {"subdomain": self.pin, "id": uid(10)},
                "tickets": {
                    "contract": "1",
                    "features": [
                        "issues",
                        "projects",
                        "issues.context",
                        "issues.artifacts",
                        "issues.work",
                        "tql",
                    ],
                },
                "can_call": ["list_issue_work", "get_issue_context", "search_issues"],
            }
        limit = args["limit"]

        def window(which: str, size: int) -> tuple[range, str | None]:
            first = int(args.get(which, "0"))
            last = min(size, first + limit)
            return range(first, last), str(last) if last < size else None

        if tool == "search_issues":
            assert limit == 200 and args["fields"] == []
            items, after = window("cursor", self.count)
            return {
                "issues": [
                    {
                        "key": f"EX-{i + 1}",
                        "project": "EX",
                        "status_category": "todo",
                        "due": "2026-03-10",
                    }
                    for i in items
                ],
                "next": after,
            }
        assert args["key"] == "EX-1" and args["issue_version"] == 10001
        assert limit == 100
        base = {"key": "EX-1", "issue_version": 10001}
        if tool == "list_issue_work":
            items, after = window("cursor", self.count)
            return {
                **base,
                "work": self.work,
                "items": [
                    {
                        "kind": "todo",
                        "id": uid(i),
                        "state": "open",
                        "title": "Check totals",
                        "position": i,
                        "due": "2025-03-01T04:30:00Z",
                    }
                    for i in items
                ],
                "next": after,
            }
        assert tool == "get_issue_context"
        pins, after = window("cursor", self.files)
        discussion, following = window("feedback_cursor", self.notes)
        revisions, older = window("history_cursor", self.history)
        return {
            **base,
            "context": None,
            "summary": dict(self.summary, visibility_hash=None),
            "artifacts": [
                {
                    "id": uid(i),
                    "available": True,
                    "site_id": uid(i + 3),
                    "version_id": uid(i + 4),
                    "path": "index.html",
                    "open_url": "https://example.org/view",
                    "purpose": "Test plan",
                }
                for i in pins
            ],
            "next": after,
            "feedback": [
                {
                    "id": uid(i),
                    "artifact_id": uid(0),
                    "version_id": uid(4),
                    "body": "Discuss",
                    "kind": "comment",
                    "current": True,
                }
                for i in discussion
            ],
            "feedback_next": following,
            "history": [
                {"issue_version": 10000 - i, "context": None} for i in revisions
            ],
            "history_next": older,
        }


@pytest.mark.parametrize(
    "size,files,messages,history,full,requests",
    [
        (1, 1, 1, 1, True, (1, 1)),
        (1000, 1000, 1000, 1000, True, (10, 10)),
        (1, 1, 1000, 150, True, (1, 10)),
        (1, 1000, 0, 0, True, (1, 10)),
        (1000, 1000, 1000, 9000, False, (1, 1)),
        (1, 1, 1, 9000, False, (1, 1)),
    ],
)
def test_one_batch_per_page_even_with_skew(
    size: int,
    files: int,
    messages: int,
    history: int,
    full: bool,
    requests: tuple[int, int],
) -> None:
    reader = Pages(size, files, messages, history)
    offered = frozenset({"issues.context", "issues.artifacts", "issues.work"})
    counts = Counter(
        next(iter(event))
        for event in ctx.sections(reader, reader.row, offered, full, history=full)
    )
    assert counts["artifact"] == (files if full else min(100, files))
    assert counts["feedback"] == (messages if full else min(100, messages))
    assert counts["todo"] == (size if full else min(100, size))
    assert counts["previous_change"] == (history if full else 0)
    assert reader.calls == {
        "list_issue_work": requests[0],
        "get_issue_context": requests[1],
    }


@pytest.mark.parametrize("count,calls", [(1, 1), (1000, 5)])
def test_deadline_list_never_opens_each_ticket(
    count: int, calls: int, capsys: pytest.CaptureFixture[str]
) -> None:
    r = Pages(count, 0, 0)
    args = argparse.Namespace(
        key="EX", mine=False, within_hours=24, zone="UTC", include_unscheduled=False
    )
    share.deadlines(
        r, {"tenant": "demo", "project": "EX"}, args, datetime(2026, 3, 11, tzinfo=UTC)
    )
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[-1])["counts"] == {"overdue": count}
    assert r.calls == {"whoami": 1, "search_issues": calls}
    r.pin = "wrong"
    with pytest.raises(Problem, match="workspace_mismatch"):
        share.deadlines(
            r,
            {"tenant": "demo", "project": "EX"},
            args,
            datetime(2026, 3, 11, tzinfo=UTC),
        )
    assert r.calls["search_issues"] == calls


def test_dates_use_the_same_boundary_for_all_readers() -> None:
    day = {"due": "2026-03-10", "status_category": "in_progress"}
    exact = datetime(2026, 3, 10, 23, 59, 59, 999000, tzinfo=UTC)
    for zone in ("UTC", "Asia/Kolkata", "America/New_York"):
        at = exact.astimezone(ZoneInfo(zone))
        assert ctx.deadline(day, at)["state"] == "due_today"
        assert ctx.deadline(day, at + timedelta(milliseconds=1))["state"] == "overdue"
    timed = dict(day, due_at="2026-03-11T01:30:00+05:30")
    assert ctx.deadline(timed, exact)["instant"] == "2026-03-10T20:00:00+00:00"
    assert ctx.deadline(timed, exact)["state"] == "overdue"
    assert ctx.deadline(dict(timed, status_category="done"), exact)["state"] == "closed"
    assert ctx.deadline({}, exact)["state"] == "unscheduled"
    for invalid in ("2026-03-10T12:00:00", "2026-03-09T12:00:00Z", ""):
        with pytest.raises(ValueError):
            ctx.deadline(dict(day, due_at=invalid), exact)


def test_open_work_and_ticket_have_separate_warning_windows() -> None:
    now = datetime(2026, 3, 11, tzinfo=UTC)
    saved = {
        "scope": "ws",
        "key": "EX-1",
        "first_open_due": (now - timedelta(seconds=1)).isoformat(),
        "due_instant": (now + timedelta(hours=1)).isoformat(),
    }
    alerts = gate.reminders(saved, {"warning_zone": "Asia/Kolkata"}, now)
    assert len(alerts) == 2
    assert "06:30" in alerts[0][1] and "Asia/Kolkata" in alerts[0][1]
    assert "unfinished to-do" in alerts[1][1] and "Overdue" in alerts[1][1]


def test_empty_visibility_and_permitted_public_references_are_distinct() -> None:
    r = Pages(1, 0, 0)
    r.summary.update(artifacts_visible=False, artifact_count=None)
    assert list(ctx.section(r, r.row, "context", True)) == [
        {"context": None, "artifacts_visible": False, "activity_since_handoff": False}
    ]
    r.notes = 1
    with pytest.raises(Problem):
        list(ctx.section(r, r.row, "context", True))
    assert ctx.link("https://example.org/plan#page=24", anchor=True).endswith("24")
    for url in (
        "http://example.org/",
        "https://example.org/#token=example",
        "https://example.org/?sig=example",
        "https://agent@example.org/",
    ):
        with pytest.raises(Problem):
            ctx.link(url, anchor=True)


def test_step_identity_survives_reordering_and_has_workspace_and_issue_scope() -> None:
    def batch(workspace: str, key: str, nums: range, revision: int) -> dict[int, str]:
        r = share.steps(
            {
                "items": [
                    {
                        "ref": str(n),
                        "revision": revision,
                        "title": "Review",
                        "state": "done",
                    }
                    for n in nums
                ]
            }
        )
        share.bind_steps(r, workspace, key)
        return {n: item["id"] for n, item in zip(nums, r["items"], strict=True)}

    original = batch("ws", "EX-1", range(1000), 1)
    assert len(set(original.values())) == 1000
    assert original == batch("ws", "EX-1", range(999, -1, -1), 2)
    assert original[0] != batch("ws", "EX-2", range(1), 1)[0]
    assert original[0] != batch("other", "EX-1", range(1), 1)[0]


@pytest.mark.parametrize("mode", ["assigned", "inherited", "stale", "unassigned"])
def test_step_owner_and_display_zone_follow_current_assignment(mode: str) -> None:
    at = datetime(2026, 1, 1, 23, tzinfo=UTC).astimezone(ZoneInfo("Asia/Kolkata"))
    visible = ctx.work_item(
        {
            "title": "Check totals",
            "kind": "todo",
            "state": "open",
            "owner_mode": mode,
            "owner": "person",
            "owner_name": "Reviewer",
            "due": "2026-01-02T02:30:00Z",
            "conversation": {"thread_id": "private-thread"},
        },
        at,
    )
    assert visible["owner_mode"] == mode and "conversation" not in visible
    assert (
        ("owner" in visible)
        == ("owner_name" in visible)
        == (mode in ("assigned", "inherited"))
    )
    assert (
        visible["deadline"]["state"] == "due_today"
        and visible["deadline"]["display"] == "2026-01-02T08:00:00+05:30"
    )
