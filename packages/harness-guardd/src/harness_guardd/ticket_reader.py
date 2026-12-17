"""Read-only ticket guard transports. One bounded client per check or refresh."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Protocol
from urllib.parse import urlencode

from harness_core import paths
from harness_tickets.contract import PAGE_BYTES, Document, Problem

from . import mcp
from .mcp import obj as obj


class Reader(Protocol):
    def who(self) -> Document: ...
    def search(self, query: str, cursor: str | None) -> Document: ...
    def snapshot(
        self, project: str, key: str, etag: str | None
    ) -> tuple[Document, Document | None, str | None]: ...
    def issue(
        self, key: str, etag: str | None = None
    ) -> tuple[Document | None, str | None]: ...
    def page(
        self,
        kind: str,
        key: str,
        cursor: str | None,
        *,
        version: int | None = None,
        feedback_cursor: str | None = None,
        history_cursor: str | None = None,
    ) -> Document: ...


def require(ok: object) -> None:
    if not ok:
        raise Problem("invalid_response")


def stamp(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


class HttpReader:
    def __init__(self, config: paths.HarnessPaths, tenant: str, deadline: float):
        # Only the key-backed transport needs the HTTP worker and its policy dependencies.
        from . import tickets

        cfg = tickets.settings(config)
        if cfg["workspace"] != tenant:
            raise Problem("workspace_mismatch")
        self.service = tickets.Service(
            cfg["base_url"], cfg.get("response_bytes", PAGE_BYTES)
        )
        self.service.deadline = deadline
        self.identity, features = tickets.identify(config, cfg, self.service)
        if not {"issues", "projects"} <= features:
            raise Problem("feature_unavailable")

    def who(self) -> Document:
        return self.identity

    def search(self, query: str, cursor: str | None) -> Document:
        params = {"tql": query, "limit": "200"}
        if cursor:
            params["cursor"] = cursor
        return self.service.send("/issues?" + urlencode(params))

    def snapshot(
        self, project: str, key: str, etag: str | None
    ) -> tuple[Document, Document | None, str | None]:
        current = obj(self.service.send("/projects/" + project)["project"])
        issue, tag = self.issue(key, etag)
        return current, issue, tag

    def issue(
        self, key: str, etag: str | None = None
    ) -> tuple[Document | None, str | None]:
        reply = self.service.send(
            "/issues/" + key, headers={"If-None-Match": etag} if etag else None
        )
        if etag and self.service.not_modified and self.service.etag == etag:
            return None, etag
        row = obj(reply["issue"])
        tag = self.service.etag
        # A weak validator cannot stand in for the exact representation.
        if tag and not re.fullmatch(r'"v[1-9][0-9]*-[A-Za-z0-9_-]+"', tag):
            tag = None
        if tag and not tag.startswith(f'"v{row["version"]}-'):
            raise Problem("invalid_response")
        return row, tag

    def page(
        self,
        kind: str,
        key: str,
        cursor: str | None,
        *,
        version: int | None = None,
        feedback_cursor: str | None = None,
        history_cursor: str | None = None,
    ) -> Document:
        query = {"limit": "100"}
        if cursor:
            query["cursor"] = cursor
        if kind == "decisions":
            query["issue"] = key
            path = "/decisions"
        elif kind in ("context", "work"):
            require(type(version) is int and version > 0)
            if feedback_cursor:
                query["feedback_cursor"] = feedback_cursor
            if history_cursor:
                query["history_cursor"] = history_cursor
            query["issue_version"] = str(version)
            path = f"/issues/{key}/{kind}"
        else:
            require(kind == "comments")
            path = "/issues/" + key + "/comments"
        return self.service.send(path + "?" + urlencode(query))


class StdioReader(mcp.Client):
    """Fixed read methods used by the ticket guard."""

    def who(self) -> Document:
        return self.call("whoami")

    def search(self, query: str, cursor: str | None) -> Document:
        return self.call(
            "search_issues",
            tql=query,
            limit=200,
            fields=[],
            **({"cursor": cursor} if cursor else {}),
        )

    def snapshot(
        self, project: str, key: str, etag: str | None
    ) -> tuple[Document, Document | None, str | None]:
        # Only after whoami has verified the pin. Accept either reply order.
        p = self.send(
            "tools/call", {"name": "get_project", "arguments": {"key": project}}
        )
        i = self.send("tools/call", {"name": "get_issue", "arguments": {"key": key}})
        results = self.collect({p, i})
        return self.decode(results[p]), self.decode(results[i]), None

    def issue(
        self, key: str, etag: str | None = None
    ) -> tuple[Document | None, str | None]:
        # MCP has no conditional GET. Compare the entire visible projection.
        return self.call("get_issue", key=key), None

    def page(
        self,
        kind: str,
        key: str,
        cursor: str | None,
        *,
        version: int | None = None,
        feedback_cursor: str | None = None,
        history_cursor: str | None = None,
    ) -> Document:
        args: Document = {"limit": 100}
        if cursor:
            args["cursor"] = cursor
        if kind == "decisions":
            return self.call("list_decisions", issue=key, **args)
        if kind in ("context", "work"):
            require(type(version) is int and version > 0)
            if feedback_cursor:
                args["feedback_cursor"] = feedback_cursor
            if history_cursor:
                args["history_cursor"] = history_cursor
            tool = "get_issue_context" if kind == "context" else "list_issue_work"
            return self.call(tool, key=key, issue_version=version, **args)
        require(kind == "comments")
        return self.call("list_issue_comments", key=key, **args)


@contextmanager
def connect(
    config: paths.HarnessPaths, policy: Document, deadline: float
) -> Generator[Reader]:
    tenant = policy["tenant"]
    if not policy["client"]:
        yield HttpReader(config, tenant, deadline)
        return
    with mcp.process(config, policy) as child:
        yield StdioReader(child, deadline)
