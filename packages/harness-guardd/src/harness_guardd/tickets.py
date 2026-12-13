"""A short-lived ticket worker for the user tier. No service is left running."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harness_core import leak, paths, project
from harness_core.errors import HarnessError
from harness_host.accounts.proc import http_request
from harness_host.accounts.sources.usage_cache import read_key
from harness_tickets.cli import PAGES, unique
from harness_tickets.contract import Document, Problem, features, plan

_HINTS = {
    "unconfigured": "Set up [tickets] in your private user.toml.",
    "invalid_settings": "Check the ticket service settings and file permissions.",
    "server_unavailable": "This server does not offer ticket contract 1. No credential was sent.",
    "unsupported_contract": "The server and client need the same ticket contract.",
    "invalid_response": "Check the service version and response format.",
    "key_unavailable": "Check the personal ticket key file and its owner-only permissions.",
    "workspace_mismatch": "Select a key for the configured workspace.",
    "personal_key_required": "Use a personal ticket key.",
    "feature_unavailable": "Check the server version, plan and the key's scopes.",
    "private_data": "Remove private data before sending the request.",
    "unreachable": "Check the connection. For a write, retry with the same request ID.",
    "invalid_input": "Check the command and input document.",
    "not_visible": "Check whether this key can read the requested project or issue.",
    "access_denied": "Ask a workspace administrator to check your role.",
    "key_refused": "Check or renew the personal ticket key.",
    "version_changed": "Read the current version and review the change before trying again.",
    "server_busy": "Wait before retrying with the same request ID.",
    "request_refused": "Review the request against the project's workflow and field rules.",
    "action_pending": "The service accepted a job. Completion has not been confirmed.",
    "preview_unavailable": "This project is absent or not visible. Review the preset with tk init. No project was created.",
    "request_too_large": "Reduce the service batch size or the submitted text before retrying.",
}
_STATUS = {
    401: "key_refused",
    403: "access_denied",
    404: "not_visible",
    412: "version_changed",
    413: "request_too_large",
    429: "server_busy",
}


def settings(loc: paths.HarnessPaths) -> Document:
    conf = project.regular(loc.user_toml, private=True)
    if conf is None:
        raise Problem("unconfigured")
    doc = tomllib.loads(conf.raw.decode("utf-8"))
    data: Document = doc.get("tickets", {})
    if type(data) is not dict or data.get("backend") != "service":
        raise Problem("unconfigured")
    if set(data) - {
        "backend",
        "base_url",
        "workspace",
        "agent_header",
        "key_file",
        "token_prefixes",
        "host_label",
        "batch_size",
    }:
        raise Problem("invalid_settings")
    for field in ("base_url", "workspace", "agent_header"):
        if type(data.get(field)) is not str or not data[field].strip():
            raise Problem("invalid_settings")
    if (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*-Agent", data["agent_header"])
        or data["agent_header"].lower() == "user-agent"
    ):
        raise Problem("invalid_settings")
    prefixes: list[Any] = data.get("token_prefixes", [])
    if "batch_size" in data and (
        type(data["batch_size"]) is not int or data["batch_size"] < 1
    ):
        raise Problem("invalid_settings")
    if type(prefixes) is not list or not all(type(p) is str and p for p in prefixes):
        raise Problem("invalid_settings")
    return data


def actor(settings: Document) -> str:
    """Use a stable opaque session label. The header never grants permissions."""
    provider = "human-cli"
    session = os.environ.get("T3CODE_THREAD_ID")
    for marker, name in (
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "gemini"),
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CLAUDECODE", "claude"),
    ):
        if os.environ.get(marker):
            provider = name
            session = session or os.environ.get(marker)
            break
    if not session:
        session = "terminal"
    elif provider == "human-cli":
        provider = "t3"
    opaque = hashlib.sha256(session.encode()).hexdigest()[:32]
    label = "t3" if os.environ.get("T3CODE_THREAD_ID") else "term"
    result = f'provider="{provider}", session="{label}:{opaque}", harness="agent-harness/0.0.0"'
    if "host_label" in settings:
        host = settings["host_label"]
        if type(host) is not str or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", host):
            raise Problem("invalid_settings")
        result += f', host="{host}"'
    return result


class Service:
    def __init__(self, url: str):
        origin = urlsplit(url)
        if (
            not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or any(ord(c) < 33 or ord(c) > 126 for c in url)
            or not (
                origin.scheme == "https"
                or (origin.scheme == "http" and origin.hostname in ("127.0.0.1", "::1"))
            )
        ):
            raise Problem("invalid_settings")
        self.host = origin.hostname
        self.tls = origin.scheme == "https"
        if origin.port == 0:
            raise Problem("invalid_settings")
        self.port = origin.port or (443 if self.tls else 80)
        self.headers: dict[str, str] = {"Accept": "application/json"}
        self.deadline = time.monotonic() + 90

    def send(
        self,
        route: str,
        *,
        method: str = "GET",
        body: Document | None = None,
        headers: dict[str, str] | None = None,
    ) -> Document:
        payload = None if body is None else json.dumps(body, allow_nan=False).encode()
        extra = {} if payload is None else {"Content-Type": "application/json"}
        response = http_request(
            self.host,
            self.port,
            method,
            "/api/v1" + route,
            headers=self.headers | extra | (headers or {}),
            body=payload,
            deadline=self.deadline,
            tls=self.tls,
            max_bytes=None,
        )
        status = response.status
        if status is None:
            raise Problem("unreachable")
        if status == 404 and route == "/capabilities":
            raise Problem("server_unavailable", status=status)
        if status == 202:
            raise Problem("action_pending", status=status)
        if status not in (200, 201):
            retry = response.retry_after or ""
            delay = int(retry) if retry.isascii() and retry.isdecimal() else None
            raise Problem(
                _STATUS.get(status, "request_refused"), status=status, retry=delay
            )
        try:
            data: Document = json.loads(response.body, object_pairs_hook=unique)
            if type(data) is not dict:
                raise Problem("invalid_response")
            credential = self.headers.get("Authorization")
            if credential and credential.removeprefix("Bearer ") in json.dumps(data):
                raise Problem("invalid_response")
        except ValueError, RecursionError:
            raise Problem("invalid_response") from None
        if response.replayed:
            data["replayed"] = True
        return data


def create_pages(
    service: Service, body: Document, headers: dict[str, str], size: int
) -> Document:
    """Keep each page atomic. A retry of the same input reuses each page's key."""
    rows: list[Document] = body["issues"]
    root = uuid.UUID(headers["Idempotency-Key"])
    results: list[Document] = []
    replays = 0
    for offset in range(0, len(rows), size):
        page = rows[offset : offset + size]
        request = root if offset == 0 else uuid.uuid5(root, str(offset))
        try:
            answer = service.send(
                "/issues",
                method="POST",
                body={"project": body["project"], "issues": page},
                headers=headers | {"Idempotency-Key": str(request)},
            )
            made: list[Document] = answer.get("issues", [])
            if type(made) is not list or len(made) != len(page):
                raise Problem("invalid_response")
            results.extend(made)
            replays += int(answer.get("replayed") is True)
        except Problem as exc:
            exc.completed = len(results)
            raise
    return {"issues": results, "replayed_pages": replays}


def execute(job: Document) -> Document:
    if job["action"] == "probe":
        offered = features(Service(job["origin"]).send("/capabilities"))
        return {"contract": "1", "features": sorted(offered), "authenticated": False}
    loc = paths.resolve()
    cfg = settings(loc)
    service = Service(cfg["base_url"])
    offered = features(service.send("/capabilities"))
    key_path = Path(cfg.get("key_file", loc.tickets_key)).expanduser()
    if not key_path.is_absolute() or key_path.resolve() != key_path:
        raise Problem("key_unavailable")
    key = read_key(key_path)
    if isinstance(key, str):
        raise Problem("key_unavailable")
    service.headers["Authorization"] = key.authorization()
    who = service.send("/whoami")
    workspace: Document = who.get("workspace", {})
    if cfg["workspace"] not in (workspace.get("id"), workspace.get("subdomain")):
        raise Problem("workspace_mismatch")
    if who.get("key", {}).get("personal") is not True:
        raise Problem("personal_key_required")
    available = features(who.get("tickets", {})).intersection(offered)
    if job["action"] == "doctor":
        if not available:
            raise Problem("feature_unavailable")
        return {
            "contract": "1",
            "workspace_verified": True,
            "key_isolation": "advisory",
            "features": sorted(available),
        }
    op = plan(job)
    required = set(op.features)
    if op.method != "GET":
        required.update(("idempotency", "leak_check", "agent.identity"))
    if not required <= available:
        raise Problem("feature_unavailable")
    tag = actor(cfg)
    # Check every field and the actual outgoing route. No service key is
    # supplied by the caller or included in the material sent for screening.
    private = (
        leak.Denylist.load(loc.leak_denylist)
        if loc.leak_denylist.exists() or loc.leak_denylist.is_symlink()
        else None
    )
    rules = leak.Ruleset.local(private)
    outgoing: Document = {"job": job, "agent": tag}
    if not leak.scan_fields(rules, outgoing).ok or any(
        p in json.dumps(outgoing) for p in cfg.get("token_prefixes", [])
    ):
        raise Problem("private_data")
    headers = {cfg["agent_header"]: tag}
    if op.method != "GET":
        headers["Idempotency-Key"] = str(uuid.UUID(job["request_id"]))
    if op.match:
        headers["If-Match"] = op.match
    if job["action"] == "create" and op.body and "issues" in op.body:
        # Contract 1 defaults to 500 issues per transaction. Deployments can
        # tune it. This is a page size, never a ceiling on the number submitted.
        return create_pages(service, op.body, headers, cfg.get("batch_size", 500))
    try:
        reply = service.send(op.route, method=op.method, body=op.body, headers=headers)
    except Problem as exc:
        if exc.status == 404 and job["action"] == "setup" and not job["apply"]:
            raise Problem("preview_unavailable", status=404) from None
        raise
    if op.expects not in reply:
        raise Problem("invalid_response")
    if job["action"] in PAGES:
        if (
            type(reply[op.expects]) is not list
            or "next" not in reply
            or (reply["next"] is not None and type(reply["next"]) is not str)
        ):
            raise Problem("invalid_response")
    return reply


def main() -> int:
    try:
        job: Document = json.load(sys.stdin, object_pairs_hook=unique)
        answer = execute(job)
        print(json.dumps(answer, allow_nan=False, sort_keys=True))
        return 0
    except Problem as exc:
        error: Document = {
            "code": "tickets_" + exc.code,
            "hint": _HINTS.get(exc.code, "Review the request and retry."),
        }
        if exc.status is not None:
            error["status"] = exc.status
        if exc.retry is not None:
            error["retry_after_seconds"] = exc.retry
        if exc.completed is not None:
            error["confirmed_issues"] = exc.completed
    except (
        OSError,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        RecursionError,
        HarnessError,
    ):
        error = {"code": "tickets_invalid_settings", "hint": _HINTS["invalid_settings"]}
    print(json.dumps(error), file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
