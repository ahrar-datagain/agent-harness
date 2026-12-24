"""Private wire checks through the installed command and its isolated worker."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from harness_core import files, paths
from harness_guardd import ticket_gate as gate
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
    tag: str | None = None
    changed_tag: str | None = None
    identity: str = "person"
    config_version: int = 1
    public_status: int = 200
    user_status: int = 200
    workspace: str = "demo"
    workspace_id: str = "tenant-id"
    handoff: Document | None = None
    personal: bool = True
    permissions: list[str] = field(default_factory=FEATURES.copy)
    result: Document = field(
        default_factory=lambda: {"issue": {"key": "EX-1", "version": 8}}
    )
    status: int = 200
    replayed: bool = False
    batch_reply: list[Document] | None = None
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
                    "workspace": {
                        "id": fixture.workspace_id,
                        "subdomain": fixture.workspace,
                    },
                    "key": {"personal": fixture.personal},
                    "person": {"id": fixture.identity},
                    "tickets": {"contract": "1", "features": fixture.permissions},
                }
            elif fixture.tag and self.path == "/api/v1/projects/EX":
                status = 200
                body = {
                    "project": {
                        "key": "EX",
                        "config_version": fixture.config_version,
                        "archived": False,
                        "permissions": {"edit": True},
                    }
                }
            elif (
                fixture.tag
                and self.path == "/api/v1/issues/EX-1"
                and headers.get("if-none-match") == fixture.tag
            ):
                status = 304
                body = {}
            elif fixture.handoff and self.path.startswith(
                "/api/v1/issues/EX-1/context"
            ):
                status = fixture.status
                body = fixture.handoff
            elif self.path == "/api/v1/issues" and "issues" in fixture.requests[-1][3]:
                page = len(fixture.requests) - 2
                status = fixture.fail_status if fixture.fail_page == page else 201
                offset = sum(
                    len(data["issues"])
                    for method, path, _, data in fixture.requests[:-1]
                    if path == "/api/v1/issues"
                    and method == "POST"
                    and "issues" in data
                )
                body = {
                    "issues": fixture.batch_reply
                    if fixture.batch_reply is not None
                    else [
                        {
                            "project": "EX",
                            "key": f"EX-{offset + i}",
                            "version": 1,
                            "summary": item["summary"],
                        }
                        for i, item in enumerate(fixture.requests[-1][3]["issues"], 1)
                    ]
                }
            else:
                status = fixture.status
                body = fixture.result
            if status >= 300:
                body = {"code": fixture.error_code, "error": "sensitive-detail"}
            self.send_response(status)
            if fixture.tag and self.path == "/api/v1/issues/EX-1":
                self.send_header("ETag", fixture.changed_tag or fixture.tag)
            if status == 304:
                self.end_headers()
                return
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
    created = execute(job)["issues"]
    assert [row["summary"] for row in created] == [row["summary"] for row in docs]
    assert [row["key"] for row in created] == [f"EX-{i + 1}" for i in range(size)]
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


def reply(output: str) -> Document:
    return json.loads(
        next(line for line in output.splitlines() if line.startswith("{"))
    )


def test_unconfigured_save_read_and_retry(service: Fixture) -> None:
    service.config.unlink()
    service.key.unlink()
    raw = {
        "summary": "Check the export",
        "description": "First line\nSecond line — café",
        "fields": {"labels": ["one", "two"]},
        "type": "task",
    }
    args = ("tk", "create", "EX", "--request-id", REQUEST)
    answer = reply(service.cli(*args, data=json.dumps(raw)))
    assert answer["storage"] == "local" and answer["delivery"] == "not_sent"
    assert answer["reason"] == "tickets_unconfigured"
    ticket = answer["issue"]["key"]
    assert (
        ticket.startswith("EX-LOCAL-") and answer["issue"]["summary"] == raw["summary"]
    )
    file = Path(answer["path"])
    assert file.is_relative_to(
        service.home / ".local/state/agent-harness/tickets/offline/EX"
    )
    assert file.suffix == ".txt" and file.stat().st_mode & 0o777 == 0o600
    assert file.parent.stat().st_mode & 0o777 == 0o700
    saved = file.read_text()
    assert (
        "café" in saved
        and ticket in saved
        and SECRET not in saved
        and "example-thread" not in saved
    )
    assert json.loads(saved)["issues"][0]["details"] == raw
    assert reply(service.cli("tk", "view", ticket))["issue"]["details"] == raw
    page = reply(service.cli("tk", "list", "EX", "--local"))
    assert page["issues"][0]["key"] == ticket and page["next"] is None
    assert reply(service.cli(*args, data=json.dumps(raw, sort_keys=True)))["replayed"]
    assert "request_changed" in service.cli(
        *args, data='{"summary":"Changed"}', expected=3
    )
    assert file.read_text() == saved and len(list(file.parent.glob("*.txt"))) == 1
    assert not service.requests


@pytest.mark.parametrize("status", [404, 429, 503])
def test_preflight_outage_is_local_and_never_automatically_replayed(
    service: Fixture, status: int
) -> None:
    service.public_status = status
    args = ("tk", "create", "EX", "--request-id", REQUEST)
    data = '{"summary":"Offline","description":"Details"}'
    local = reply(service.cli(*args, data=data))
    assert local["delivery"] == "not_sent"
    assert Path(local["path"]).is_file()
    assert len(service.requests) == 1 and "authorization" not in service.requests[0][2]
    service.public_status = 200
    assert reply(service.cli(*args, data=data))["issue"] == local["issue"]
    assert (
        reply(service.cli("tk", "view", local["issue"]["key"]))["issue"]["details"][
            "description"
        ]
        == "Details"
    )
    assert len(service.requests) == 1
    assert (
        reply(service.cli("tk", "create", "EX", data='{"summary":"Online"}'))["issue"][
            "key"
        ]
        == "EX-1"
    )


def test_failed_write_preserves_the_unconfirmed_payload(service: Fixture) -> None:
    service.status = 502
    data = '{"summary":"Inspect outage","description":"Do not lose this"}'
    result = service.cli(
        "tk", "create", "EX", "--request-id", REQUEST, data=data, expected=3
    )
    assert "tickets_outcome_unknown" in result
    saved = reply(result)["local"]
    assert saved["delivery"] == "unconfirmed" and saved["request_id"] == REQUEST
    assert json.loads(Path(saved["path"]).read_text())["issues"][0][
        "details"
    ] == json.loads(data)
    service.status = 200
    replay = service.cli(
        "tk", "create", "EX", "--request-id", REQUEST, data=data, expected=3
    )
    assert reply(replay)["local"]["replayed"]
    assert sum(r[0] == "POST" for r in service.requests) == 1


def test_partial_outage_only_saves_the_unconfirmed_tail(service: Fixture) -> None:
    with service.config.open("a") as out:
        out.write("batch_size=2\n")
    service.fail_page, service.fail_status = 2, 503
    rows = [{"summary": f"Task {i}"} for i in range(5)]
    result = service.cli(
        "tk",
        "create",
        "EX",
        "--request-id",
        REQUEST,
        data=json.dumps({"issues": rows}),
        expected=3,
    )
    record = reply(result)["local"]
    assert record["confirmed_issues"] == 2
    assert [
        row["details"] for row in json.loads(Path(record["path"]).read_text())["issues"]
    ] == rows[2:]
    assert "Task 0" not in Path(record["path"]).read_text()
    assert len(service.requests) == 4


def test_local_catalog_without_configuration_or_contact(service: Fixture) -> None:
    service.config.unlink()
    assert "tickets_unconfigured" in service.cli("tk", "doctor", expected=3)
    assert "tickets_unconfigured" in service.cli(
        "tk",
        "create",
        "EX",
        "--require-service",
        data='{"summary":"Remote only"}',
        expected=3,
    )
    before = reply(service.cli("tk", "projects", "--local"))
    assert before["projects"] == [] and not Path(before["directory"]).exists()
    for key in ["ZZ", "EX"]:
        service.cli("tk", "create", key, "--local", data='{"summary":"Saved locally"}')
    first = reply(service.cli("tk", "projects", "--local", "--page-size", "1"))
    assert first["projects"] == [{"key": "EX"}]
    second = reply(service.cli("tk", "projects", "--local", "--cursor", first["next"]))
    assert second["projects"] == [{"key": "ZZ"}] and second["next"] is None
    local = reply(service.cli("tk", "list", "EX", "--local"))
    assert local["storage"] == "local" and len(local["issues"]) == 1
    assert not service.requests


def test_permissions_and_validation_never_become_local_success(
    service: Fixture,
) -> None:
    data = '{"summary":"Private request"}'
    for status in (401, 403, 404, 412, 413, 422):
        service.status = status
        service.cli("tk", "create", "EX", data=data, expected=3)
    service.public_status = 503
    service.cli("tk", "create", "EX", "--require-service", data=data, expected=3)
    directory = service.home / ".local/state/agent-harness/tickets"
    assert not directory.exists()
    with service.config.open("a") as out:
        out.write('token_prefixes=["private-fixture-prefix"]\n')
    assert "tickets_private_data" in service.cli(
        "tk", "create", "EX", data='{"summary":"private-fixture-prefix"}', expected=3
    )
    assert not directory.exists()


def test_explicit_local_never_sends_or_mutates_a_remote_ticket(
    service: Fixture,
) -> None:
    created = reply(
        service.cli(
            "tk",
            "create",
            "EX",
            "--local",
            data='{"summary":"A note","description":"only local"}',
        )
    )
    assert created["reason"] == "tickets_local_only"
    key = created["issue"]["key"]
    assert (
        reply(service.cli("tk", "view", key))["issue"]["details"]["description"]
        == "only local"
    )
    service.cli(
        "tk", "edit", key, "--version", "1", data='{"summary":"Change"}', expected=2
    )
    service.cli("tk", "list", "EX", "--local", "--date", "invalid", expected=2)
    service.cli(
        "tk",
        "list",
        "EX",
        "--local",
        "--date",
        "2026-12-15",
        "--zone",
        "Not/A/Zone",
        expected=2,
    )
    service.cli("tk", "list", "EX", "--local", "--cursor", "../wrong", expected=3)
    assert not service.requests


@pytest.mark.parametrize(
    "issue", [{}, {"key": "ZZ-9"}, {"key": "EX-7", "project": "ZZ"}, {"key": "EX-0"}]
)
def test_unverifiable_creation_is_saved_for_reconciliation(
    service: Fixture, issue: Document
) -> None:
    service.result = {"issue": issue}
    with pytest.raises(Problem, match="invalid_response") as failure:
        execute(
            {
                "action": "create",
                "key": "EX",
                "request_id": REQUEST,
                "body": {"summary": "Missing proof"},
            }
        )
    assert failure.value.local and failure.value.local["delivery"] == "unconfirmed"
    assert Path(failure.value.local["path"]).is_file()


@pytest.mark.parametrize(
    "response",
    [[{}, {}], [{"key": "EX-1"}, {"key": "EX-1"}], [{"key": "EX-1"}, {"key": "YY-2"}]],
)
def test_wrong_batch_acknowledgement_cannot_advance_a_page(
    service: Fixture, response: list[Document]
) -> None:
    with service.config.open("a") as out:
        out.write("batch_size=2\n")
    service.batch_reply = response
    service.fail_page, service.fail_status = 2, 503
    job: Document = {
        "action": "create",
        "key": "EX",
        "request_id": REQUEST,
        "body": {"issues": [{"summary": str(i)} for i in range(3)]},
    }
    with pytest.raises(Problem, match="invalid_response") as failure:
        execute(job)
    assert len(service.requests) == 3 and failure.value.completed == 0
    assert failure.value.local and len(failure.value.local["issues"]) == 3


@pytest.mark.parametrize("batch", [True, False])
def test_empty_success_response_is_uncertain(service: Fixture, batch: bool) -> None:
    if batch:
        with service.config.open("a") as out:
            out.write("batch_size=1\n")
        service.fail_page, service.fail_status = 2, 204
    else:
        service.status = 204
    body = (
        {"issues": [{"summary": "First"}, {"summary": "Second"}]}
        if batch
        else {"summary": "Second"}
    )
    with pytest.raises(Problem) as failure:
        execute({"action": "create", "key": "EX", "request_id": REQUEST, "body": body})
    assert failure.value.local and failure.value.local["delivery"] == "unconfirmed"
    assert failure.value.local["confirmed_issues"] == int(batch)
    assert [
        row["details"]["summary"]
        for row in json.loads(Path(failure.value.local["path"]).read_text())["issues"]
    ] == ["Second"]


def test_overlapping_outage_cannot_hide_a_post(service: Fixture) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch

    active = threading.Event()
    release = threading.Event()
    original = Service.send

    def pause_post(client: Service, route: str, **kwargs: Any) -> Document:
        if route == "/issues":
            client.write_started = True
            active.set()
            assert release.wait(6)
            raise Problem("unreachable")
        return original(client, route, **kwargs)

    job: Document = {
        "action": "create",
        "key": "EX",
        "request_id": REQUEST,
        "body": {"summary": "One logical task"},
    }
    with (
        patch.object(Service, "send", pause_post),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = pool.submit(execute, job)
        try:
            assert active.wait(6)
            service.public_status = 503
            with pytest.raises(Problem, match="request_pending|unreachable"):
                execute(job)
        finally:
            release.set()
        with pytest.raises(Problem, match="unreachable") as failure:
            first.result(timeout=8)
    assert failure.value.local and failure.value.local["delivery"] == "unconfirmed"
    assert len(list(service.home.rglob("*.txt"))) == 1


def test_failed_receipt_read_stops_before_post(service: Fixture) -> None:
    from unittest.mock import patch

    from harness_core import project

    job: Document = {
        "action": "create",
        "key": "EX",
        "request_id": REQUEST,
        "body": {"summary": "Saved already"},
    }
    original = project.regular

    def missing_access(path: Path, *, private: bool = False) -> project.Snapshot | None:
        if path.parent.name == ".requests":
            raise PermissionError
        return original(path, private=private)

    with patch.object(project, "regular", missing_access):
        with pytest.raises(Problem, match="local_storage"):
            execute(job)
    assert service.requests == []


def test_abandoned_attempt_is_uncertain_on_recovery(service: Fixture) -> None:
    # Exit after reserving the request, exactly where the worker might have
    # sent a POST and died without receiving the result.
    script = """
import os,sys
from harness_core import paths
from harness_guardd.ticket_files import TicketFiles
from harness_guardd.tickets import settings
loc=paths.resolve()
job={"action":"create","key":"EX","request_id":sys.argv[1],"body":{"summary":"Recover"}}
with TicketFiles(loc,settings(loc),job).attempt():
    os._exit(5)
"""
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", script, REQUEST],
        cwd=service.home,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
    ) as child:
        try:
            assert child.wait(timeout=10) == 5
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
    result = service.cli(
        "tk",
        "create",
        "EX",
        "--request-id",
        REQUEST,
        data='{"summary":"Recover"}',
        expected=3,
    )
    assert reply(result)["local"]["delivery"] == "unconfirmed"
    assert not service.requests
    assert not list(
        (service.home / ".local/state/agent-harness/ticket-attempts").glob("*.json")
    )


def test_repeated_key_across_pages_protects_remaining_rows(service: Fixture) -> None:
    with service.config.open("a") as out:
        out.write("batch_size=1\n")
    service.batch_reply = [{"key": "EX-7"}]
    job: Document = {
        "action": "create",
        "key": "EX",
        "request_id": REQUEST,
        "body": {"issues": [{"summary": "First"}, {"summary": "Second"}]},
    }
    with pytest.raises(Problem, match="invalid_response") as failure:
        execute(job)
    assert failure.value.confirmed == ["EX-7"] and failure.value.completed == 1
    assert (
        failure.value.local and failure.value.local["issues"][0]["summary"] == "Second"
    )


def test_conditional_guard_binds_exact_issue_identity_and_project(
    service: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(service.home / "state"))
    loc = paths.resolve()
    policy: Document = {
        "roots": [str(service.home)],
        "project": "EX",
        "tenant": "demo",
        "statuses": ["working"],
        "client": "",
    }
    service.result = {
        "issue": {
            "key": "EX-1",
            "version": 8,
            "project": "EX",
            "status_category": "in_progress",
            "status": "working",
            "assignee": {"person": {"id": "person"}},
            "permissions": {"edit": True},
            "comments": {"items": [], "next": None},
        }
    }
    service.tag = '"v8-example"'
    slot = gate.session(loc)
    gate.refresh(loc, policy, slot, "EX-1")
    assert service.requests[-1][2]["if-none-match"] == service.tag
    assert gate.authorize(policy, loc, slot, time.monotonic() + 10) is None
    assert [r[1] for r in service.requests[-4:]] == [
        "/api/v1/capabilities",
        "/api/v1/whoami",
        "/api/v1/projects/EX",
        "/api/v1/issues/EX-1",
    ]
    assert service.requests[-1][2]["if-none-match"] == service.tag
    assert SECRET not in slot.read_text()
    service.changed_tag = '"v8-another"'
    with pytest.raises(Problem):
        gate.authorize(policy, loc, slot, time.monotonic() + 10)
    service.changed_tag = None
    service.tag = '"v8-another"'
    assert "changed" in str(gate.authorize(policy, loc, slot, time.monotonic() + 10))
    service.tag = '"v8-example"'
    service.identity = "someone-else"
    assert "account" in str(gate.authorize(policy, loc, slot, time.monotonic() + 10))
    service.identity = "person"
    service.config_version = 2
    assert "rules" in str(gate.authorize(policy, loc, slot, time.monotonic() + 10))
    service.config_version = 1
    service.tag = '"v9-new"'
    service.result["issue"].update(version=9, assignee=None)
    assert "changed" in str(gate.authorize(policy, loc, slot, time.monotonic() + 10))
    with pytest.raises(Problem, match="ineligible"):
        gate.refresh(loc, policy, slot, "EX-1")
    assert gate.authorize(policy, loc, slot, time.monotonic() + 10) == gate.MISSING
    assert all(method == "GET" for method, _, _, _ in service.requests)


def test_refresh_cannot_finish_after_a_newer_selection(
    service: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(service.home / "state"))
    loc = paths.resolve()
    policy: Document = {
        "roots": [str(service.home)],
        "project": "EX",
        "tenant": "demo",
        "statuses": ["working"],
        "client": "",
    }
    slot = gate.session(loc)

    def competing(*args: object) -> Document:
        files.update_state(slot, lambda _: {"key": "EX-2", "ready": False})
        return {"version": 1, "scope": "example", "projection": "example", "etag": None}

    monkeypatch.setattr(gate, "eligible_receipt", competing)
    with pytest.raises(Problem, match="changed_during_read"):
        gate.refresh(loc, policy, slot, "EX-1")
    assert files.read_state(slot) == {"key": "EX-2", "ready": False}


def test_http_context_handoff_fences_workspace_version_and_retries(
    service: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.tag = '"v8-example"'
    service.permissions.append("issues.context")
    monkeypatch.setattr(
        sys.modules[__name__], "FEATURES", [*FEATURES, "issues.context"]
    )
    service.workspace_id = str(uuid.UUID(int=42))
    summary = {
        "artifact_count": None,
        "artifacts_visible": False,
        "visibility_hash": None,
        "issue_version": 6,
        "updated_at": "2026-03-16T08:30:00Z",
    }
    service.result = {
        "issue": {
            "key": "EX-1",
            "version": 8,
            "project": "EX",
            "status_category": "in_progress",
            "status": "working",
            "assignee": {"person": {"id": "person"}},
            "permissions": {"edit": True},
            "comments": {"items": [], "next": None, "total": 0},
            "context_summary": summary,
        }
    }
    service.handoff = {
        "key": "EX-1",
        "issue_version": 8,
        "context": {"objective": "Verify the totals", "issue_version": 6},
        "artifacts": [],
        "summary": summary,
        "feedback": [],
        "feedback_next": None,
        "next": None,
    }
    assert "Verify the totals" in service.cli("tk", "brief", "EX-1")
    assert [r[1] for r in service.requests[-2:]] == [
        "/api/v1/issues/EX-1/context?limit=100&issue_version=8",
        "/api/v1/issues/EX-1",
    ]
    assert service.requests[-1][2]["if-none-match"] == service.tag
    service.handoff = {"key": "EX-1", "changed": True, "issue_version": 9}
    args = ("tk", "handoff", "EX-1", "--version", "8", "--request-id", REQUEST)
    body = json.dumps({"context": {"next_action": "Compare the rows"}})
    out = service.cli(*args, data=body)
    method, path, headers, sent = service.requests[-1]
    assert method == "PATCH" and path == "/api/v1/issues/EX-1/context"
    assert headers["if-match"] == '"v8"' and headers["idempotency-key"] == REQUEST
    assert (
        headers["example-workspace-id"] == service.workspace_id
        and "example-agent" in headers
    )
    assert sent == json.loads(body) and "Compare the rows" not in out
    service.handoff["issue_version"] = 10
    assert "invalid_response" in service.cli(*args, data=body, expected=3)
    service.result["issue"]["assignee"] = None
    assert "ineligible" in service.cli(*args, data=body, expected=3)
    assert sum(m == "PATCH" for m, _, _, _ in service.requests) == 2
