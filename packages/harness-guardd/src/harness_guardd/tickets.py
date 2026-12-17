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
from harness_host.accounts.sources.usage_doc import MAX_DOCUMENT_BYTES
from harness_tickets.cli import ISSUE, PAGES, unique
from harness_tickets.contract import (
    PAGE_BYTES,
    Document,
    Operation,
    Problem,
    features,
    invalid_number,
    plan,
)

from .ticket_files import TicketFiles

HINTS = {
    "request_pending": "Another worker is handling this request. Wait for its result before retrying with the same ID.",
    "unconfigured": "Set up [tickets] in your private user.toml. Without a service, tk create saves private text locally.",
    "local_storage": "Could not verify the local ticket file. Check private storage permissions and free space. Retain the request ID.",
    "local_missing": "No such local ticket in this workspace. Use --local offline for tickets saved before setup.",
    "local_only": "Saved locally by request.",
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
    "outcome_unknown": "The service could not confirm the result. Check it first. Retry an unchanged write with the same request ID.",
    "human_required": "This transition needs a person in the ticket dashboard.",
    "condition_failed": "Read the available transitions and satisfy their conditions.",
    "request_changed": "This request ID already belongs to a different operation. Reconcile the original before starting a new one.",
    "mapping_required": "Existing issues need a mapping. Review the project before applying.",
    "response_too_large": "Request a smaller page or review the response budget. For a write, verify the result before retrying with the same request ID.",
    "bad_cursor": "Refresh the list from its first page.",
    "client_ref_exists": "An issue already uses this reference. Check it before retrying.",
    "partial_rejection": "Earlier pages were saved. Reconcile them, then send only the unconfirmed rows in smaller pages with a new request ID.",
}
_REFUSALS = {
    (403, "human_required"): "human_required",
    (409, "transition_unavailable"): "condition_failed",
    (409, "idempotency_in_progress"): "server_busy",
    (409, "mapping_required"): "mapping_required",
    (409, "client_ref_exists"): "client_ref_exists",
    (422, "idempotency_key_reused"): "request_changed",
    (422, "leak_detected"): "private_data",
    (422, "bad_cursor"): "bad_cursor",
    (422, "feature_unavailable"): "feature_unavailable",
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
    if "tickets" not in doc:
        raise Problem("unconfigured")
    data: Document = doc["tickets"]
    if type(data) is not dict or data.get("backend") != "service":
        raise Problem("invalid_settings")
    if set(data) - {
        "backend",
        "base_url",
        "workspace",
        "agent_header",
        "key_file",
        "token_prefixes",
        "host_label",
        "batch_size",
        "response_bytes",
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
    for field in ("batch_size", "response_bytes"):
        if field in data and (type(data[field]) is not int or data[field] < 1):
            raise Problem("invalid_settings")
    if type(prefixes) is not list or not all(type(p) is str and p for p in prefixes):
        raise Problem("invalid_settings")
    return data


def agent_identity(settings: Document) -> dict[str, str]:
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
    result = {
        "provider": provider,
        "session": f"{label}:{opaque}",
        "harness": "agent-harness/0.0.0",
    }
    if "host_label" in settings:
        host = settings["host_label"]
        if type(host) is not str or not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", host):
            raise Problem("invalid_settings")
        result["host"] = host
    return result


def actor(settings: Document) -> str:
    return ", ".join(
        f'{key}="{value}"' for key, value in agent_identity(settings).items()
    )


class Service:
    def __init__(self, url: str, response_bytes: int = PAGE_BYTES):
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
        self.response_bytes = response_bytes
        self.write_started = False
        self.etag: str | None = None
        self.not_modified = False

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
        budget = (
            MAX_DOCUMENT_BYTES
            if route in ("/capabilities", "/whoami")
            else self.response_bytes
        )
        if method != "GET":
            self.write_started = True
        response = http_request(
            self.host,
            self.port,
            method,
            "/api/v1" + route,
            headers=self.headers | extra | (headers or {}),
            body=payload,
            deadline=self.deadline,
            tls=self.tls,
            max_bytes=budget,
        )
        status = response.status
        if response.error == "oversize":
            raise Problem("response_too_large")
        if status is None:
            raise Problem("unreachable")
        if len(response.body) * 5 >= budget * 4:
            print(
                json.dumps(
                    {
                        "notice": "tickets_near_response_limit",
                        "bytes": len(response.body),
                        "budget": budget,
                    }
                ),
                file=sys.stderr,
            )
        self.etag = response.etag
        self.not_modified = False
        if (
            status == 304
            and method == "GET"
            and headers
            and headers.get("If-None-Match") == self.etag
            and self.etag
        ):
            self.not_modified = True
            return {}
        if status == 404 and route == "/capabilities":
            raise Problem("server_unavailable", status=status)
        if status == 202:
            raise Problem("action_pending", status=status)
        if 200 <= status < 300 and status not in (200, 201):
            raise Problem("invalid_response", status=status)
        if status not in (200, 201):
            retry = response.retry_after or ""
            delay = int(retry) if retry.isascii() and retry.isdecimal() else None
            reason = (
                "outcome_unknown"
                if status >= 500
                else _STATUS.get(status, "request_refused")
            )
            try:
                body_error: Document = json.loads(
                    response.body, object_pairs_hook=unique
                )
                code = body_error.get("code")
                if type(code) is str:
                    reason = _REFUSALS.get((status, code), reason)
            except ValueError, AttributeError, RecursionError:
                pass  # The HTTP status still determines retry safety.
            raise Problem(reason, status=status, retry=delay)
        try:
            data: Document = json.loads(
                response.body, object_pairs_hook=unique, parse_constant=invalid_number
            )
            if type(data) is not dict:
                raise Problem("invalid_response")
            credential = self.headers.get("Authorization")
            if credential:
                secret = credential.removeprefix("Bearer ")
                if secret.encode() in response.body or any(
                    secret in part for part in json.JSONEncoder().iterencode(data)
                ):
                    raise Problem("invalid_response")
        except ValueError, RecursionError:
            raise Problem("invalid_response") from None
        if response.replayed:
            data["replayed"] = True
        return data


def confirmed_key(issue: Document, project_key: str) -> str:
    """Only an issue key in the requested project proves a creation."""
    key = issue.get("key")
    if (
        type(key) is not str
        or not re.fullmatch(ISSUE, key)
        or key.partition("-")[0] != project_key
        or issue.get("project", project_key) != project_key
    ):
        raise Problem("invalid_response")
    return key


def create_pages(
    service: Service, body: Document, headers: dict[str, str], size: int
) -> Document:
    """Keep each page atomic. A retry of the same input reuses each page's key."""
    rows: list[Document] = body["issues"]
    root = uuid.UUID(headers["Idempotency-Key"])
    results: list[Document] = []
    confirmed: set[str] = set()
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
            if (
                type(made) is not list
                or len(made) != len(page)
                or any(type(row) is not dict for row in made)
            ):
                raise Problem("invalid_response")
            keys = {confirmed_key(row, body["project"]) for row in made}
            if len(keys) != len(page) or not confirmed.isdisjoint(keys):
                raise Problem("invalid_response")
            confirmed.update(keys)
            results.extend(made)
            replays += int(answer.get("replayed") is True)
        except Problem as exc:
            exc.completed = len(results)
            exc.confirmed = [row["key"] for row in results]
            if exc.completed and exc.status == 413:
                exc.code = "partial_rejection"
            raise
    return {"issues": results, "replayed_pages": replays}


def check_outgoing(
    loc: paths.HarnessPaths, cfg: Document, text: Document, cursor: str = ""
) -> None:
    """Use one local disclosure check for ticket operations and shared handoffs."""
    if loc.leak_denylist.is_symlink():
        raise Problem("invalid_settings")
    private = (
        leak.Denylist.load(loc.leak_denylist) if loc.leak_denylist.exists() else None
    )
    prefixes = cfg.get("token_prefixes", [])
    encoded = json.dumps(text, ensure_ascii=False) if prefixes else ""
    if (
        not leak.scan_fields(leak.Ruleset.local(private), text).ok
        or not leak.scan_fields(leak.Ruleset.local(), cursor).ok
        or any(p in encoded for p in prefixes)
    ):
        raise Problem("private_data")


def execute(job: Document) -> Document:
    if job["action"] == "probe":
        try:
            target = Service(job["origin"])
        except ValueError, TypeError:
            raise Problem("invalid_input") from None
        offered = features(target.send("/capabilities"))
        return {"contract": "1", "features": sorted(offered), "authenticated": False}
    loc = paths.resolve()
    action = job["action"]
    local = job.get("local")
    create = action == "create" and not job.get("require_service")
    try:
        cfg = settings(loc)
    except Problem as exc:
        if exc.code != "unconfigured" or not (
            create or action == "list" or local and action in ("view", "projects")
        ):
            raise
        cfg = {}
    if action == "projects" and local:
        return TicketFiles(loc, cfg, job).projects()
    if action == "list" and (local or not cfg):
        return TicketFiles(loc, cfg, job).listing()
    if action == "view" and local:
        return TicketFiles(loc, cfg, job).view()
    tag = actor(cfg)
    op = None if action == "doctor" else plan(job)
    headers: dict[str, str] = {}
    if op is not None:
        # Project/issue identifiers and cursors have a defined wire format.
        # Apply the private text policy to labels and content, not protocol words.
        if op.method != "GET":
            headers["Idempotency-Key"] = str(uuid.UUID(job["request_id"]))
        if op.match:
            headers["If-Match"] = op.match
        text: Document = {"agent": tag}
        if op.body is not None:
            text["input"] = op.body
        if job.get("name"):
            text["name"] = job["name"]
        check_outgoing(loc, cfg, text, job.get("cursor", ""))
    # The same input screening above applies even with no configured service.
    # An existing record is a local receipt, never permission to upload it.
    fallback = TicketFiles(loc, cfg, job) if create else None
    if fallback and cfg:
        with fallback.attempt() as interrupted:
            if interrupted:
                recovered = fallback.create(tag, Problem("outcome_unknown"), sent=True)
                assert recovered is not None
                return recovered
            return submit(job, loc, cfg, op, headers, tag, fallback)
    return submit(job, loc, cfg, op, headers, tag, fallback)


def submit(
    job: Document,
    loc: paths.HarnessPaths,
    cfg: Document,
    op: Operation | None,
    headers: dict[str, str],
    tag: str,
    fallback: TicketFiles | None,
) -> Document:
    local = job.get("local")
    if fallback:
        reason = (
            Problem("local_only") if local else None if cfg else Problem("unconfigured")
        )
        saved = fallback.create(tag, reason)
        if saved is not None:
            return saved
    service = Service(cfg["base_url"], cfg.get("response_bytes", PAGE_BYTES))
    headers[cfg["agent_header"]] = tag
    try:
        return remote(job, loc, cfg, op, headers, service)
    except Problem as exc:
        if not fallback or not (
            exc.code
            in (
                "server_unavailable",
                "unsupported_contract",
                "unreachable",
                "server_busy",
                "outcome_unknown",
                "action_pending",
            )
            or service.write_started
            and exc.code in ("response_too_large", "invalid_response")
        ):
            raise
        try:
            saved = fallback.create(tag, exc, sent=service.write_started)
        except Problem as local_error:
            if local_error.code == "local_storage":
                # Losing the local copy cannot undo a confirmed remote page.
                local_error.completed = exc.completed
                local_error.confirmed = exc.confirmed
            raise
        assert saved is not None
        return saved


def identify(
    loc: paths.HarnessPaths, cfg: Document, service: Service
) -> tuple[Document, frozenset[str]]:
    """Negotiate the public contract before opening the user's configured personal key."""
    offered = features(service.send("/capabilities"))
    key_path = Path(cfg.get("key_file", loc.tickets_key)).expanduser()
    if not key_path.is_absolute() or key_path.resolve() != key_path:
        raise Problem("key_unavailable")
    key = read_key(key_path)
    if isinstance(key, str):
        raise Problem("key_unavailable")
    service.headers["Authorization"] = key.authorization()
    who = service.send("/whoami")
    if any(
        type(who.get(field)) is not dict for field in ("workspace", "tickets", "key")
    ):
        raise Problem("invalid_response")
    workspace: Document = who["workspace"]
    if cfg["workspace"] not in (workspace.get("id"), workspace.get("subdomain")):
        raise Problem("workspace_mismatch")
    if who.get("key", {}).get("personal") is not True:
        raise Problem("personal_key_required")
    available = features(who.get("tickets", {})).intersection(offered)
    return who, available


def remote(
    job: Document,
    loc: paths.HarnessPaths,
    cfg: Document,
    op: Operation | None,
    headers: dict[str, str],
    service: Service,
) -> Document:
    _, available = identify(loc, cfg, service)
    if op is None:
        if not available:
            raise Problem("feature_unavailable")
        return {
            "contract": "1",
            "workspace_verified": True,
            "key_isolation": "advisory",
            "features": sorted(available),
        }
    required = set(op.features)
    if op.method != "GET":
        required.update(("idempotency", "leak_check", "agent.identity"))
    if not required <= available:
        raise Problem("feature_unavailable")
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
    if op.expects == "version":
        if type(reply["version"]) is not int or reply["version"] < 0:
            raise Problem("invalid_response")
        if not job["apply"] and reply.get("dry_run") is not True:
            raise Problem("invalid_response")
    elif op.expects == "transitions":
        if type(reply[op.expects]) is not list:
            raise Problem("invalid_response")
    elif job["action"] not in PAGES and type(reply[op.expects]) is not dict:
        raise Problem("invalid_response")
    if job["action"] == "create":
        confirmed_key(reply["issue"], job["key"])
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
            "hint": HINTS.get(exc.code, "Review the request and retry."),
        }
        if exc.status is not None:
            error["status"] = exc.status
        if exc.retry is not None:
            error["retry_after_seconds"] = exc.retry
        result: Document = {}
        if exc.completed is not None:
            error["confirmed_issues"] = exc.completed
            if exc.confirmed:
                result["confirmed_keys"] = exc.confirmed
        if exc.local is not None:
            result["local"] = exc.local
            error["hint"] = (
                "Unconfirmed rows saved locally. Check the remote outcome before retrying an unchanged request with the same ID."
            )
        if result:
            print(json.dumps(result, allow_nan=False), flush=True)
        if exc.code == "invalid_input":
            print(json.dumps(error), file=sys.stderr)
            return 2
    except (
        OSError,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        RecursionError,
        HarnessError,
    ):
        error = {"code": "tickets_invalid_settings", "hint": HINTS["invalid_settings"]}
    print(json.dumps(error), file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
