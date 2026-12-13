"""Private wire checks through the installed command and its isolated worker."""

import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from harness_guardd.tickets import Service, execute
from harness_tickets.contract import Document, Problem

FEATURES = [
    "projects",
    "presets",
    "config.apply",
    "config.dry_run_ops",
    "issues",
    "comments.kinds",
    "links",
    "tql",
    "transitions",
    "agent.identity",
    "if_match",
    "idempotency",
    "leak_check",
]
SECRET = "example-test-value-for-private-fixtures"
REQUEST = str(uuid.UUID(int=101))


@dataclass
class Fixture:
    home: Path
    url: str
    config: Path
    key: Path
    requests: list[tuple[str, str, dict[str, str], Document]] = field(
        default_factory=list[tuple[str, str, dict[str, str], Document]]
    )
    public_status: int = 200
    user_status: int = 200
    workspace: str = "demo"
    personal: bool = True
    permissions: list[str] = field(default_factory=FEATURES.copy)
    result: Document = field(
        default_factory=lambda: {"issue": {"key": "EX-1", "version": 8}}
    )
    status: int = 200
    replayed: bool = False
    fail_page: int = 0
    fail_status: int = 429
    error_code: str = "server_problem"
    extra: str = ""

    def cli(self, *args: str, data: str = "", expected: int = 0) -> str:
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config.parent.parent),
            "PATH": os.defpath,
            "CODEX_THREAD_ID": "example-native",
            "T3CODE_THREAD_ID": "example-thread",
        }
        with subprocess.Popen(
            [sys.executable, "-m", "harness_cli", *args],
            env=env,
            cwd=self.home,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as p:
            try:
                raw, _ = p.communicate(data.encode(), timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
                raise
            output = raw.decode()
            assert (
                SECRET not in output
                and "example-thread" not in output
                and "sensitive-detail" not in output
            )
            assert p.returncode == expected, output
            return output


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Fixture]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def respond(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            headers = {k.lower(): v for k, v in self.headers.items()}
            fixture.requests.append(
                (self.command, self.path, headers, json.loads(raw or b"{}"))
            )
            if self.path == "/api/v1/capabilities":
                status = fixture.public_status
                body: Document = {
                    "contract": "1",
                    "features": FEATURES,
                    "extra": fixture.extra,
                }
            elif self.path == "/api/v1/whoami":
                status = fixture.user_status
                body = {
                    "workspace": {"id": "tenant-id", "subdomain": fixture.workspace},
                    "key": {"personal": fixture.personal},
                    "tickets": {"contract": "1", "features": fixture.permissions},
                }
            elif self.path == "/api/v1/issues" and "issues" in fixture.requests[-1][3]:
                page = len(fixture.requests) - 2
                status = fixture.fail_status if fixture.fail_page == page else 201
                body = {"issues": fixture.requests[-1][3]["issues"]}
            else:
                status = fixture.status
                body = fixture.result
            if status >= 300:
                body = {"code": fixture.error_code, "error": "sensitive-detail"}
            self.send_response(status)
            if fixture.replayed and self.path.startswith("/api/v1/issues"):
                self.send_header("Idempotent-Replay", "true")
            if status in (409, 429):
                self.send_header("Retry-After", "17")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        do_GET = do_POST = do_PATCH = respond

    config = tmp_path / "cfg/agent-harness"
    config.mkdir(parents=True, mode=0o700)
    key = config / "keys/tickets-agent"
    key.parent.mkdir(mode=0o700)
    key.write_text(SECRET)
    key.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
    monkeypatch.setenv("CODEX_THREAD_ID", "example-native")
    monkeypatch.setenv("T3CODE_THREAD_ID", "example-thread")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        cfg = config / "user.toml"
        cfg.write_text(
            f'[tickets]\nbackend="service"\nbase_url="{url}"\nworkspace="demo"\nagent_header="Example-Agent"\n'
        )
        cfg.chmod(0o600)
        fixture = Fixture(tmp_path, url, cfg, key)
        thread = threading.Thread(
            target=server.serve_forever, args=(0.02,), daemon=True
        )
        thread.start()
        try:
            yield fixture
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_server_check_does_not_send_credentials(service: Fixture) -> None:
    service.key.unlink()
    assert json.loads(service.cli("tk", "probe", service.url))["authenticated"] is False
    service.public_status = 404
    assert "tickets_server_unavailable" in service.cli("tk", "doctor", expected=3)
    assert all(
        "authorization" not in h and "example-agent" not in h
        for _, _, h, _ in service.requests
    )
    assert len(service.requests) == 2


def test_setup_previews_and_requires_explicit_apply(service: Fixture) -> None:
    doc = {"project": {"key": "EX", "name": "Example"}}
    service.result = doc
    assert json.loads(service.cli("tk", "init", "EX", "--name", "Example")) == doc
    assert service.requests[-1][1] == "/api/v1/presets/lanes@1?key=EX&name=Example"
    service.result = {"version": 4, "dry_run": True, "operations": []}
    service.cli("project", "add", "EX", "--version", "4", data=json.dumps(doc))
    method, path, headers, data = service.requests[-1]
    assert (method, path) == ("POST", "/api/v1/projects/EX/config")
    assert data == {
        "config": doc,
        "dry_run": True,
        "create_if_missing": False,
        "expected_version": 4,
    }
    assert "idempotency-key" in headers
    service.result = {"version": 1, "created": True, "operations": []}
    service.cli(
        "tk",
        "setup",
        "EX",
        "--version",
        "0",
        "--apply",
        "--request-id",
        REQUEST,
        data=json.dumps(doc),
    )
    assert service.requests[-1][3] == {
        "config": doc,
        "dry_run": False,
        "create_if_missing": True,
        "expected_version": 0,
    }
    assert service.requests[-1][2]["idempotency-key"] == REQUEST
    before = len(service.requests)
    service.cli("tk", "setup", "XX", "--version", "0", data=json.dumps(doc), expected=2)
    assert len(service.requests) == before


def test_request_identity_version_retry_and_workspace(service: Fixture) -> None:
    assert json.loads(service.cli("tk", "doctor"))["workspace_verified"] is True
    service.replayed = True
    assert "replayed" in service.cli(
        "tk", "move", "EX-1", "go", "--version", "7", "--request-id", REQUEST
    )
    method, path, h, data = service.requests[-1]
    assert (method, path, data) == (
        "POST",
        "/api/v1/issues/EX-1/transitions",
        {"transition": "go"},
    )
    assert h["authorization"] == "Bearer " + SECRET
    assert h["if-match"] == '"v7"' and h["idempotency-key"] == REQUEST
    assert (
        'provider="codex"' in h["example-agent"]
        and "example-thread" not in h["example-agent"]
    )
    service.status = 412
    assert "tickets_version_changed" in service.cli(
        "tk", "edit", "EX-1", "--version", "7", data='{"priority":"high"}', expected=3
    )
    assert len(service.requests) == 8 and service.requests[-1][0] == "PATCH"
    service.workspace = "other"
    assert "tickets_workspace_mismatch" in service.cli("tk", "view", "EX-1", expected=3)
    assert len(service.requests) == 10 and service.requests[-1][1].endswith("whoami")


def test_pages_and_query_are_scoped(service: Fixture) -> None:
    service.result = {"issues": [{"key": "EX-2"}], "next": "opaque+value="}
    answer = execute({"action": "mine", "key": "EX", "cursor": "a+b&x"})
    assert answer == service.result
    assert parse_qs(urlsplit(service.requests[-1][1]).query) == {
        "cursor": ["a+b&x"],
        "limit": ["200"],
        "tql": ['project = "EX" AND assignee.person = currentUser()'],
    }
    service.result = {"issues": []}
    with pytest.raises(Problem, match="invalid_response"):
        execute({"action": "list", "key": "EX"})


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "key_refused"),
        (403, "access_denied"),
        (404, "not_visible"),
        (429, "server_busy"),
        (202, "action_pending"),
        (302, "request_refused"),
    ],
)
def test_errors_never_expose_response_text(
    service: Fixture, status: int, code: str
) -> None:
    service.status = status
    with pytest.raises(Problem) as issue:
        execute({"action": "view", "key": "EX-1"})
    assert issue.value.code == code
    if status == 429:
        assert issue.value.retry == 17
    assert len(service.requests) == 3


def test_wrong_or_missing_credentials_and_private_data(service: Fixture) -> None:
    job: Document = {
        "action": "create",
        "key": "EX",
        "body": {"summary": "demo confidential"},
        "request_id": REQUEST,
    }
    service.key.chmod(0o644)
    with pytest.raises(Problem, match="key_unavailable"):
        execute(job)
    service.key.chmod(0o600)
    service.personal = False
    with pytest.raises(Problem, match="personal_key_required"):
        execute(job)
    service.personal = True
    service.permissions.remove("issues")
    with pytest.raises(Problem, match="feature_unavailable"):
        execute(job)
    service.permissions.append("issues")
    (service.config.parent / "leak-denylist.txt").write_text("demo confidential\n")
    with pytest.raises(Problem, match="private_data"):
        execute(job)
    assert all(method == "GET" for method, *_ in service.requests)


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.invalid",
        "https://example.invalid/path",
        "https://user@example.invalid",
        "https://example.invalid?param=value",
        "https://example.invalid#ref",
        "file:///tmp",
    ],
)
def test_origin_is_never_an_arbitrary_path(origin: str) -> None:
    with pytest.raises(Problem, match="invalid_settings"):
        Service(origin)


def test_cli_rejects_bad_inputs_before_contact(service: Fixture) -> None:
    service.cli(
        "tk", "edit", "EX-3", "--version", "0", data='{"summary":"no"}', expected=2
    )
    service.cli("tk", "move", "EX-1", "go", expected=2)
    service.cli("tk", "view", "invalid", expected=2)
    service.cli("tk", "create", "EX", data='{"summary":"a","summary":"b"}', expected=2)
    service.cli("tk", "create", "EX", data='{"project":"YY"}', expected=2)
    assert not service.requests


@pytest.mark.parametrize(("size", "pages"), [(1, 1), (500, 1), (501, 2), (1000, 2)])
def test_batch_cost_and_retry_keys(service: Fixture, size: int, pages: int) -> None:
    docs = [{"summary": f"Task {i}"} for i in range(size)]
    job = {
        "action": "create",
        "key": "EX",
        "request_id": REQUEST,
        "body": {"issues": docs},
    }
    assert execute(job)["issues"] == docs
    assert len(service.requests) == pages + 2
    keys = [h["idempotency-key"] for _, _, h, _ in service.requests[2:]]
    assert len(set(keys)) == pages and keys[0] == REQUEST
    service.requests.clear()
    service.replayed = True
    assert execute(job)["replayed_pages"] == pages
    assert [h["idempotency-key"] for _, _, h, _ in service.requests[2:]] == keys


def test_partial_batch_reports_confirmed_pages_and_stops(service: Fixture) -> None:
    with service.config.open("a") as out:
        out.write("batch_size=2\n")
    service.fail_page = 2
    output = service.cli(
        "tk",
        "create",
        "EX",
        "--request-id",
        REQUEST,
        data=json.dumps({"issues": [{"summary": "Task"}] * 5}),
        expected=3,
    )
    assert '"confirmed_issues": 2' in output and '"retry_after_seconds": 17' in output
    assert len(service.requests) == 4


def test_preview_does_not_create_an_unseen_project(service: Fixture) -> None:
    service.status = 404
    result = service.cli(
        "tk",
        "setup",
        "EX",
        "--version",
        "0",
        data='{"project":{"key":"EX"}}',
        expected=3,
    )
    assert "preview_unavailable" in result
    assert len(service.requests) == 3 and service.requests[-1][3]["dry_run"] is True


def test_redirect_and_echo_do_not_disclose_a_key(service: Fixture) -> None:
    service.public_status = 302
    service.cli("tk", "doctor", expected=3)
    assert len(service.requests) == 1 and "authorization" not in service.requests[0][2]
    service.public_status = 200
    service.result = {"issue": {"key": "EX-1", "description": SECRET}}
    assert "invalid_response" in service.cli("tk", "view", "EX-1", expected=3)


def test_protocol_names_and_user_values_are_checked_separately(
    service: Fixture,
) -> None:
    (service.config.parent / "leak-denylist.txt").write_text("privatevendor\norder\n")
    service.result = {"issues": [], "next": None}
    assert "issues" in service.cli("tk", "list", "ORDER", "--page-size", "50")
    query = parse_qs(urlsplit(service.requests[-1][1]).query)
    assert query == {"tql": ['project = "ORDER"'], "limit": ["50"]}
    service.result = {"version": 1, "operations": [], "dry_run": True}
    config: Document = {
        "$schema": "https://privatevendor.example/schemas/project.v1.json",
        "project": {"key": "EX", "name": "Example"},
    }
    service.cli("tk", "setup", "EX", "--version", "1", data=json.dumps(config))
    assert "$schema" not in service.requests[-1][3]["config"]
    config["project"]["name"] = "privatevendor"
    before = len(service.requests)
    assert "private_data" in service.cli(
        "tk", "setup", "EX", "--version", "1", data=json.dumps(config), expected=3
    )
    assert len(service.requests) == before


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (502, "unknown", "outcome_unknown"),
        (500, "unknown", "outcome_unknown"),
        (409, "idempotency_in_progress", "server_busy"),
        (409, "transition_unavailable", "condition_failed"),
        (403, "human_required", "human_required"),
        (422, "idempotency_key_reused", "request_changed"),
    ],
)
def test_contract_errors(
    service: Fixture, status: int, code: str, expected: str
) -> None:
    service.status = status
    service.error_code = code
    output = service.cli(
        "tk",
        "create",
        "EX",
        "--request-id",
        REQUEST,
        data='{"summary":"Task"}',
        expected=3,
    )
    assert "tickets_" + expected in output and REQUEST in output
    assert len(service.requests) == 3


def test_move_carries_required_handback_and_fields(service: Fixture) -> None:
    extra = {
        "comment": {"kind": "handback", "body": "Checks passed"},
        "fields": {"evidence_url": "https://example.org/run"},
    }
    service.cli(
        "tk",
        "move",
        "EX-1",
        "hand_back",
        "--version",
        "7",
        "--details",
        data=json.dumps(extra),
    )
    assert service.requests[-1][3] == {"transition": "hand_back", **extra}
    service.cli(
        "tk",
        "move",
        "EX-1",
        "hand_back",
        "--version",
        "7",
        "--details",
        data='{"transition":"other"}',
        expected=2,
    )
    assert len(service.requests) == 3


def test_partial_rejection_protects_already_created_issues(service: Fixture) -> None:
    service.fail_status = 413
    service.fail_page = 2
    with service.config.open("a") as out:
        out.write("batch_size=1\n")
    result = service.cli(
        "tk",
        "create",
        "EX",
        data='{"issues":[{"summary":"first"},{"summary":"second"}]}',
        expected=3,
    )
    assert '"confirmed_issues": 1' in result and "unconfirmed" in result
    assert len(service.requests) == 4


def test_malformed_inputs_never_reach_the_service(service: Fixture) -> None:
    service.cli("tk", "probe", "http://example.invalid", expected=2)
    service.cli("tk", "init", "EX", "--name", "", expected=2)
    service.cli("tk", "comment", "EX-1", "--kind", "", data="ok", expected=2)
    service.cli("tk", "list", "EX", "--page-size", "201", expected=2)
    service.cli("tk", "create", "EX", data='{"issues":[]}', expected=2)
    service.cli("tk", "create", "EX", data='{"issues":[{"project":"YY"}]}', expected=2)
    with service.config.open("a") as out:
        out.write('host_label="no label here"\n')
    assert "invalid_settings" in service.cli("tk", "doctor", expected=3)
    assert not service.requests


@pytest.mark.parametrize(
    ("args", "key", "path"),
    [
        (["projects"], "projects", "/projects"),
        (["project", "EX"], "project", "/projects/EX"),
        (["config", "EX"], "project", "/projects/EX/config"),
        (["history", "EX-1"], "history", "/issues/EX-1/history"),
        (["comments", "EX-1"], "comments", "/issues/EX-1/comments"),
        (["links", "EX-1"], "links", "/issues/EX-1/links"),
        (["transitions", "EX-1"], "transitions", "/issues/EX-1/transitions"),
        (["comment", "EX-1", "--kind", "note"], "comment", "/issues/EX-1/comments"),
        (["link", "EX-1", "blocks", "EX-2"], "link", "/issues/EX-1/links"),
    ],
)
def test_ticket_surface(service: Fixture, args: list[str], key: str, path: str) -> None:
    service.result = {
        key: [] if key.endswith("s") or key == "history" else {"key": "EX"},
        "next": None,
    }
    service.cli("tk", *args, data="example")
    method, route, headers, body = service.requests[-1]
    assert urlsplit(route).path == "/api/v1" + path
    if key in ("comment", "link"):
        assert method == "POST" and "idempotency-key" in headers
        assert body == (
            {"kind": "note", "body": "example"}
            if key == "comment"
            else {"type": "blocks", "to": "EX-2"}
        )
    else:
        assert method == "GET" and not body


def test_response_budget_and_invalid_json(service: Fixture) -> None:
    service.result = {"issue": {"key": "EX-1", "text": "0123456789"}}
    size = len(json.dumps(service.result).encode())
    with service.config.open("a") as out:
        out.write(f"response_bytes={size}\n")
    result = service.cli("tk", "view", "EX-1")
    assert "near_response_limit" in result
    service.result["issue"]["text"] += "x"
    assert "response_too_large" in service.cli("tk", "view", "EX-1", expected=3)
    service.result = {"issue": {"version": float("nan")}}
    assert "invalid_response" in service.cli("tk", "view", "EX-1", expected=3)
    service.extra = "x" * (1024 * 1024 + 1)
    assert "response_too_large" in service.cli("tk", "probe", service.url, expected=3)
