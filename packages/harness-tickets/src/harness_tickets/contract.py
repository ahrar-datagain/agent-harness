"""Contract 1 operations. The broker supplies the authenticated transport."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Never
from urllib.parse import quote, urlencode

from .cli import ISSUE, PAGES, PROJECT, PROJECT_COMMANDS, WRITES

type Document = dict[str, Any]


class Problem(ValueError):
    """Only predefined codes and retry hints may cross the command boundary."""

    def __init__(
        self, code: str, *, status: int | None = None, retry: int | None = None
    ):
        self.code, self.status, self.retry = code, status, retry
        self.completed: int | None = None
        self.confirmed: list[str] = []
        self.local: Document | None = None


# A contract-sized page of 200 comments at the 256 KiB text allowance
# measured 52,447,226 bytes. Two times that leaves room for metadata
# and escaping, while limiting memory held by a faulty service response.
PAGE_BYTES = 2 * 52_447_226


def invalid_number(_: str) -> Never:
    raise Problem("invalid_response")


@dataclass(frozen=True, repr=False)
class Operation:
    route: str
    expects: str
    features: tuple[str, ...]
    method: str = "GET"
    body: Document | None = None
    match: str | None = None


def features(document: Document) -> frozenset[str]:
    if document.get("contract") != "1":
        raise Problem("unsupported_contract")
    if "features" not in document:
        raise Problem("invalid_response")
    values: list[Any] = document["features"]
    if type(values) is not list or not all(type(v) is str for v in values):
        raise Problem("invalid_response")
    return frozenset(values)


def plan(job: Document) -> Operation:
    """Map one explicit command to one server operation. Never forward a caller URL."""
    action: str = job["action"]
    key: str = job.get("key", "")
    if action not in ("projects", "doctor"):
        project = action in PROJECT_COMMANDS
        if not re.fullmatch(PROJECT if project else ISSUE, key):
            raise Problem("invalid_input")
    query: dict[str, str] = {}
    if action in PAGES:
        # The service contract accepts keyset pages of 1..200. Pass next back
        # unchanged, so the caller can resume without repeating an earlier page.
        size = job.get("page_size", 200)
        if type(size) is not int or not 1 <= size <= 200:
            raise Problem("invalid_input")
        query["limit"] = str(size)
        if job.get("cursor") is not None:
            query["cursor"] = job["cursor"]
    if action == "projects":
        return Operation("/projects?" + urlencode(query), "projects", ("projects",))
    if action in ("project", "config"):
        suffix = "" if action == "project" else "/config"
        return Operation("/projects/" + key + suffix, "project", ("projects",))
    if action == "init":
        preset = quote(job["preset"], safe="@")
        if not re.fullmatch(r"[a-z][a-z0-9_-]*(@[1-9][0-9]*)?", preset):
            raise Problem("invalid_input")
        return Operation(
            "/presets/"
            + preset
            + "?"
            + urlencode({"key": key, "name": job.get("name") or key}),
            "project",
            ("presets",),
        )
    if action in ("list", "mine"):
        query["tql"] = f'project = "{key}"'
        if action == "mine":
            query["tql"] += " AND assignee.person = currentUser()"
        return Operation("/issues?" + urlencode(query), "issues", ("issues", "tql"))
    issue = "/issues/" + key
    if action == "view":
        return Operation(issue, "issue", ("issues",))
    if action in ("history", "comments", "links", "transitions"):
        suffix = "?" + urlencode(query) if query else ""
        required = (
            ("issues", action) if action in ("links", "transitions") else ("issues",)
        )
        return Operation(issue + "/" + action + suffix, action, required)
    if action not in WRITES:
        raise Problem("invalid_input")
    version: int = job.get("version", -1)
    if action in ("move", "edit", "setup") and (
        type(version) is not int or version < (0 if action == "setup" else 1)
    ):
        raise Problem("version_required")
    body: Document = job.get("body", {})
    if action == "setup":
        if type(job.get("apply")) is not bool or body["project"]["key"] != key:
            raise Problem("invalid_input")
        if "$schema" in body and type(body["$schema"]) is not str:
            raise Problem("invalid_input")
        # The service's optional editor hint is not part of the stored config.
        # Omit it from the request entirely. All actual fields are screened.
        request = {
            "config": {k: v for k, v in body.items() if k != "$schema"},
            "dry_run": not job["apply"],
            "create_if_missing": version == 0,
            "expected_version": version,
        }
        return Operation(
            "/projects/" + key + "/config",
            "version",
            ("config.apply", "config.dry_run_ops"),
            "POST",
            request,
        )
    if action == "create":
        if "project" in body:
            raise Problem("invalid_input")
        if "issues" in body:
            rows: list[Any] = body["issues"]
            if (
                set(body) != {"issues"}
                or type(rows) is not list
                or not rows
                or any(type(row) is not dict or "project" in row for row in rows)
            ):
                raise Problem("invalid_input")
        return Operation(
            "/issues",
            "issues" if "issues" in body else "issue",
            ("issues",),
            "POST",
            {"project": key, **body},
        )
    if action == "comment":
        return Operation(
            issue + "/comments", "comment", ("comments.kinds",), "POST", body
        )
    if action == "link":
        if not re.fullmatch(ISSUE, job["to"]):
            raise Problem("invalid_input")
        return Operation(
            issue + "/links",
            "link",
            ("links",),
            "POST",
            {"type": job["relation"], "to": job["to"]},
        )
    match = f'"v{version}"'
    if action == "move":
        if set(body) - {"comment", "fields"}:
            raise Problem("invalid_input")
        return Operation(
            issue + "/transitions",
            "issue",
            ("transitions", "if_match"),
            "POST",
            {"transition": job["transition"], **body},
            match,
        )
    return Operation(issue, "issue", ("issues", "if_match"), "PATCH", body, match)
