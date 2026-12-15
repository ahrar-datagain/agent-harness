"""Read-only ticket guard transports. One bounded client per check or refresh."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlencode

from harness_core import paths
from harness_tickets.cli import unique
from harness_tickets.contract import PAGE_BYTES, Document, Problem, invalid_number


class Reader(Protocol):
    def who(self) -> Document: ...
    def snapshot(
        self, project: str, key: str, etag: str | None
    ) -> tuple[Document, Document | None, str | None]: ...
    def issue(
        self, key: str, etag: str | None = None
    ) -> tuple[Document | None, str | None]: ...
    def page(self, kind: str, key: str, cursor: str | None) -> Document: ...


def obj(value: Any) -> Document:
    if type(value) is not dict:
        raise Problem("invalid_response")
    return cast(Document, value)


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

    def page(self, kind: str, key: str, cursor: str | None) -> Document:
        query = {"limit": "100"}
        if cursor:
            query["cursor"] = cursor
        if kind == "decisions":
            query["issue"] = key
            path = "/decisions"
        else:
            path = "/issues/" + key + "/comments"
        return self.service.send(path + "?" + urlencode(query))


class StdioReader:
    """Only the fixed read methods below reach the approved local MCP process."""

    def __init__(self, child: subprocess.Popen[bytes], deadline: float):
        self.child = child
        self.deadline = deadline
        self.index = 0
        self.buffer = bytearray()
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "harness-ticket-guard", "version": "1"},
            },
        )
        self.rpc("notifications/initialized", {}, notify=True)

    def send(self, method: str, params: Document, *, notify: bool = False) -> int:
        child = self.child
        assert child.stdout and child.stdin
        self.index += 1
        request: Document = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            request["id"] = self.index
        child.stdin.write(json.dumps(request).encode() + b"\n")
        child.stdin.flush()
        return self.index

    def rpc(self, method: str, params: Document, *, notify: bool = False) -> Document:
        request = self.send(method, params, notify=notify)
        return {} if notify else self.collect({request})[request]

    def collect(self, waiting: set[int]) -> dict[int, Document]:
        child = self.child
        assert child.stdout
        responses: dict[int, Document] = {}
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            start = 0
            while (remaining := self.deadline - time.monotonic()) > 0:
                end = self.buffer.find(b"\n", start)
                if end < 0:
                    if not selector.select(remaining):
                        break
                    start = len(self.buffer)
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    self.buffer.extend(chunk)
                    if len(self.buffer) > PAGE_BYTES:
                        raise Problem("response_too_large")
                    continue
                reply = obj(
                    json.loads(
                        self.buffer[:end],
                        object_pairs_hook=unique,
                        parse_constant=invalid_number,
                    )
                )
                del self.buffer[: end + 1]
                start = 0
                if "id" not in reply:
                    continue
                request = reply["id"]
                if (
                    type(request) is not int
                    or request not in waiting
                    or "error" in reply
                ):
                    raise Problem("request_refused")
                responses[request] = obj(reply["result"])
                waiting.remove(request)
                if not waiting:
                    return responses
        raise Problem("unreachable")

    def call(self, name: str, **args: object) -> Document:
        return self.decode(self.rpc("tools/call", {"name": name, "arguments": args}))

    @staticmethod
    def decode(result: Document) -> Document:
        if result.get("isError"):
            raise Problem("request_refused")
        if result.get("structuredContent") is not None:
            return obj(result["structuredContent"])
        return obj(
            json.loads(
                result["content"][0]["text"],
                object_pairs_hook=unique,
                parse_constant=invalid_number,
            )
        )

    def who(self) -> Document:
        return self.call("whoami")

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

    def page(self, kind: str, key: str, cursor: str | None) -> Document:
        args: Document = {"limit": 100}
        if cursor:
            args["cursor"] = cursor
        if kind == "decisions":
            return self.call("list_decisions", issue=key, **args)
        return self.call("list_issue_comments", key=key, **args)


@contextmanager
def connect(
    config: paths.HarnessPaths, policy: Document, deadline: float
) -> Generator[Reader]:
    tenant = policy["tenant"]
    if not policy["client"]:
        yield HttpReader(config, tenant, deadline)
        return
    binary = Path(policy["client"])
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != policy["client_digest"]:
            raise Problem("client_changed")
    env = {
        k: os.environ[k]
        for k in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "LANG")
        if k in os.environ
    }
    env["PATH"] = policy["path"]
    with subprocess.Popen(
        [str(binary), "mcp", "--workspace", tenant],
        env=env,
        cwd=config.home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            yield StdioReader(child, deadline)
        finally:
            # Close only our client and its helpers, including a stalled process.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=2)
