"""Deployment observations are scoped to the app and explicitly trusted origins."""

import http.server
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, receipts, ui_proof, work
from harness_core.errors import HarnessError

APP_SHA = "a" * 40
API_SHA = "b" * 40
# What each address that can be named for the revision answers.
VERSIONS = {
    "/version": {"backend_sha": API_SHA},
    "/both": {"frontend_sha": APP_SHA, "backend_sha": API_SHA},
    "/short": {"frontend_sha": APP_SHA[:7], "backend_sha": API_SHA},
    "/newer": {"frontend_sha": "c" * 40, "backend_sha": API_SHA},
}


@pytest.fixture
def origins() -> Iterator[tuple[str, str, list[str]]]:
    runtime = ui_proof.probe_browser_runtime(trusted_only=True)
    if not runtime["ready"]:
        pytest.skip(runtime["reason"])
    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            requests.append(self.path)
            if self.path.startswith("/redirect/"):
                self.send_response(302)
                self.send_header("Location", api + self.path.removeprefix("/redirect"))
                self.end_headers()
                return
            self.send_response(200)
            if self.path in VERSIONS:
                self.send_header("Content-Type", "application/json")
                raw = json.dumps(VERSIONS[self.path]).encode()
            elif self.path.endswith(".js"):
                self.send_header("Content-Type", "application/javascript")
                self.send_header("x-backend-revision", API_SHA)
                if self.path != "/api.js":
                    self.send_header(
                        "x-app-revision",
                        "invalid" if self.path == "/bad.js" else API_SHA,
                    )
                    self.send_header("x-deployment-id", "other")
                raw = b"document.body.dataset.loaded='yes';"
            else:
                self.send_header("Content-Type", "text/html")
                self.send_header("x-frontend-revision", APP_SHA)
                self.send_header("x-deployment-id", "app")
                script = (
                    ""
                    if self.path == "/"
                    else f'<script src="/redirect{self.path}.js"></script>'
                )
                raw = f"<html><body><main>Ready</main>{script}</body></html>".encode()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as app_server,
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as api_server,
    ):
        app = f"http://127.0.0.1:{app_server.server_port}"
        api = f"http://127.0.0.1:{api_server.server_port}"
        threads = [
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            for server in (app_server, api_server)
        ]
        for thread in threads:
            thread.start()
        try:
            yield app, api, requests
        finally:
            app_server.shutdown()
            api_server.shutdown()
            for thread in threads:
                thread.join(timeout=2)
                assert not thread.is_alive()


def _capture(tmp_path: Path, route: str = "/", **kwargs: Any) -> dict[str, Any]:
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )
    return ui_proof.capture_walkthrough_proof(
        cfg,
        tmp_path,
        radar.Actor("writer", "codex", True),
        routes_list=[route],
        wait_ms=50,
        viewport="800x600",
        assertions_spec=[
            {
                "id": "visible",
                "kind": "dom_present",
                "selector": "main" if route == "/" else "body[data-loaded=yes]",
            }
        ],
        **kwargs,
    )


@pytest.mark.parametrize("separate_api", [False, True])
def test_configured_absolute_version_url(
    tmp_path: Path, origins: tuple[str, str, list[str]], separate_api: bool
) -> None:
    app, api, _ = origins
    version = api if separate_api else app
    policy = f'[ui]\nbase_url="{app}"\nversion_url="{version}/both"\n'
    if separate_api:
        policy += f'allowed_origins=["{api}"]\n'
    (tmp_path / ".harness.toml").write_text(policy)
    result = _capture(tmp_path)
    assert result["ok"], result["receipt"]["assertions"]
    assert result["receipt"]["deployed_frontend_sha"] == APP_SHA
    assert result["receipt"]["deployed_backend_sha"] == API_SHA


@pytest.mark.parametrize(
    ("named", "frontend"), [("version", ""), ("short", APP_SHA[:7]), ("newer", None)]
)
def test_where_an_address_is_named_the_page_can_only_disagree(
    tmp_path: Path,
    origins: tuple[str, str, list[str]],
    named: str,
    frontend: str | None,
) -> None:
    app, _, _ = origins
    (tmp_path / ".harness.toml").write_text(
        f'[ui]\nbase_url="{app}"\nversion_url="{app}/{named}"\n'
    )
    # The page says the whole revision of the frontend in a header each time.
    result = _capture(tmp_path)
    receipt = result["receipt"]
    if frontend is None:
        assert not result["ok"]
        assert "conflicting_observations" in receipt["assertions"][-1]["reason"]
        return
    assert result["ok"], receipt["assertions"]
    assert receipt["deployed_frontend_sha"] == frontend
    assert receipt["deployed_backend_sha"] == API_SHA
    assert receipt["deployment_id"] == ""


def test_unlisted_version_cannot_grant_itself_trust(
    tmp_path: Path, origins: tuple[str, str, list[str]]
) -> None:
    app, api, requests = origins
    (tmp_path / ".harness.toml").write_text(f'[ui]\nbase_url="{app}"\n')
    with pytest.raises(HarnessError) as blocked:
        _capture(tmp_path, version_url=f"{api}/version")
    assert blocked.value.code == "deployment_probe_failed"
    assert blocked.value.detail["setting"] == "ui.allowed_origins"
    assert not requests
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    ("route", "trusted"),
    [("/api", True), ("/bad", False), ("/other", False), ("/other", True)],
)
def test_response_header_origin(
    tmp_path: Path, origins: tuple[str, str, list[str]], route: str, trusted: bool
) -> None:
    app, api, _ = origins
    policy = f'[ui]\nbase_url="{app}"\n'
    if trusted:
        policy += f'allowed_origins=["{api}"]\n'
    (tmp_path / ".harness.toml").write_text(policy)
    result = _capture(tmp_path, route)
    receipt = result["receipt"]
    # A same-origin redirect delivers the additional response to the real listener.
    assert receipt["assertions"][0]["ok"], receipt["steps"]
    if trusted and route == "/other":
        assert not result["ok"]
        assert "conflicting_observations" in receipt["assertions"][-1]["reason"]
        return
    assert result["ok"], receipt["assertions"]
    assert receipt["deployed_frontend_sha"] == APP_SHA
    assert receipt["deployment_id"] == "app"
    assert receipt["deployed_backend_sha"] == (API_SHA if trusted else "")
    if not trusted:
        _, errors = receipts.deployment_matches(
            receipt, {receipt["repo"]: API_SHA}, backend_repo=receipt["repo"]
        )
        assert any(
            "deployment_revision_missing" in error and "allowed_origins" in error
            for error in errors
        )


@pytest.mark.parametrize("source", ["flag", "flow"])
def test_override_cannot_certify_a_policy_deployment(
    tmp_path: Path,
    origins: tuple[str, str, list[str]],
    source: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, api, _ = origins
    (tmp_path / ".harness.toml").write_text(
        f'[ui]\nbase_url="{app}"\nallowed_origins=["{api}"]\nrequire_walkthrough=true\n'
    )
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )
    actor = radar.Actor("writer", "codex", True)
    wid = work.start_work(
        cfg, tmp_path, actor, title="Verify deployment", offline=True
    )["item"]["id"]
    work.define_contract(
        cfg,
        tmp_path,
        actor,
        work_id=wid,
        criteria=[
            {
                "code": "AC-1",
                "text": "Check the deployed app",
                "route": "/",
                "proof_class": "walkthrough",
            }
        ],
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    monkeypatch.setenv("CODEX_THREAD_ID", "writer-native")
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    flow = tmp_path / "flow.json"
    flow.write_text(
        json.dumps(
            {
                "base_url": api if source == "flow" else app,
                "routes": ["/"],
                "assertions": [
                    {"id": "visible", "kind": "dom_present", "selector": "main"}
                ],
            }
        )
    )
    cmd = [
        "ui",
        "walkthrough",
        "--workspace",
        str(tmp_path),
        "--work",
        wid,
        "--flow",
        str(flow),
        "--wait-ms",
        "50",
        "--json",
    ]
    if source == "flag":
        cmd.extend(["--url", api])
    assert harness_cli.main(cmd) == 0
    result = json.loads(capsys.readouterr().out)
    receipt = result["receipt"]
    assert result["ok"] and receipt["base_url"] == api and result["auto_proof_attempts"]
    decision = work.evaluate_completion_decision(
        cfg,
        tmp_path,
        actor,
        work_id=wid,
        subject=work.CloseSubject(
            receipt["repo"],
            receipt["tree_sha"],
            {receipt["repo"]: receipt["tree_sha"]},
            {receipt["repo"]: APP_SHA},
        ),
        require_proof=True,
    )
    assert not decision["certified_eligible"]
    assert any(
        line.startswith("deployment_not_shown: deployment_base_mismatch")
        for line in decision["certification"]["reasons"]
    ), decision


def test_a_walkthrough_uses_the_addresses_of_the_environment_it_names(
    tmp_path: Path, origins: tuple[str, str, list[str]]
) -> None:
    app, api, _ = origins
    # The application of the workspace is somewhere else, and trusts no other origin.
    (tmp_path / ".harness.toml").write_text(
        f'[ui]\nbase_url="{api}"\n[land.environments.stage]\nbase_url="{app}"\n'
        f'allowed_origins=["{api}"]\nversion_url="{api}/version"\n'
    )
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )

    def walk(environment: str) -> dict[str, Any]:
        return ui_proof.capture_walkthrough_proof(
            cfg,
            tmp_path,
            radar.Actor("writer", "codex", True),
            routes_list=["/"],
            assertions_spec=[
                {"id": "visible", "kind": "dom_present", "selector": "main"}
            ],
            environment=environment,
            wait_ms=50,
        )["receipt"]

    there = walk("stage")
    assert (there["environment"], there["base_url"]) == ("stage", app)
    assert (there["deployed_frontend_sha"], there["deployed_backend_sha"]) == (
        APP_SHA,
        API_SHA,
    )
    # Where the revision was read is a part of the evidence, and of its digest.
    assert there["version_url"] == f"{api}/version"
    moved = {**there, "version_url": f"{app}/version"}
    for record, count in ((there, 0), (moved, 1)):
        said = receipts.verify_walkthrough_artifacts_on_disk(record)[1]
        assert sum("manifest digest mismatch" in line for line in said) == count
    # A name the settings do not have is a label, as it was.
    assert (label := walk("somewhere"))["base_url"] == api
    assert label["environment"] == "somewhere" and label["version_url"] == ""
