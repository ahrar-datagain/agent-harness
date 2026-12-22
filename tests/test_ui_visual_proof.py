"""End-to-end unit and real-browser tests for Agent Harness V3.2 UI Visual Proof."""

from __future__ import annotations

import http.server
import json
import os
import re
import shlex
import stat
import struct
import subprocess
import sys
import threading
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    consult,
    land,
    leak,
    paths,
    radar,
    receipts,
    telemetry,
    ui_proof,
    work,
)
from harness_core.errors import HarnessError


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, branch: str = "main") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", branch)
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )


def _make_png(width: int = 8, height: int = 6) -> bytes:
    """Create a valid minimal RGB PNG image in pure stdlib."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\x22\x88\xee" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _write_fake_colophon(tmp_path: Path, state_file: Path) -> Path:
    script = tmp_path / "fake-colophon"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
if not state.get("authenticated", True):
    sys.stderr.write("not signed in\\n")
    sys.exit(1)

if args[:2] == ["whoami", "--json"]:
    print(json.dumps({{
        "workspace": {{"id": state.get("workspace_id", "ws-demo"), "subdomain": "demo-org"}},
        "person": {{"name": "Tester"}},
        "scopes": ["tickets", "projects", "publish"],
    }}))
    sys.exit(0)

if args == ["list"]:
    for s in state.get("sites", []):
        print(f"{{s['slug']:<40}} {{s['visibility']:<10}} {{s['url']}}")
    sys.exit(0)

if args[:1] == ["search"]:
    for h in state.get("search_hits", []):
        print(h["title"])
        print("  " + h["url"])
        print("  " + h.get("snippet", ""))
        print()
    sys.exit(0)

if args[:2] == ["context", "view"]:
    key = args[2]
    ctx = state.get("contexts", {{}}).get(key, {{"key": key, "context": {{}}, "artifacts": []}})
    print(json.dumps(ctx))
    sys.exit(0)

if args[:2] == ["project", "list"]:
    print(json.dumps({{"projects": [{{"key": "DEMO", "name": "Demo"}}]}}))
    sys.exit(0)

if args[:2] == ["issue", "comment"]:
    body = sys.stdin.read().strip()
    state.setdefault("comments", []).append({{"key": args[2], "body": body}})
    Path({str(state_file)!r}).write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps({{"ok": True, "key": args[2]}}))
    sys.exit(0)

if args[:2] == ["issue", "create"]:
    key = "DEMO-1"
    print(json.dumps({{"key": key}}))
    sys.exit(0)

sys.stderr.write(f"unsupported args: {{args}}\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_ui_impact_reverse_import_tsconfig_alias_css_layout_and_ref(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    fe = ws / "web_app"
    _init_repo(fe, "main")

    (fe / "tsconfig.json").write_text(
        """{
  // comment in jsonc tsconfig
  "compilerOptions": {
    "baseUrl": ".",
    "paths": {
      "@/*": ["./src/*"],
    }
  }
}
""",
        encoding="utf-8",
    )
    (fe / "src" / "components" / "directory").mkdir(parents=True)
    (fe / "src" / "components" / "directory" / "directory.css").write_text(
        ".dir-root { display: grid; }\n", encoding="utf-8"
    )
    (fe / "src" / "components" / "directory" / "DirectoryHub.tsx").write_text(
        """import "./directory.css";
export function DirectoryHub({ searchParams }: { searchParams: URLSearchParams }) {
  const showNew = searchParams.has("directory") || searchParams.get("view") === "manage";
  return showNew ? <div>New</div> : <div>Legacy</div>;
}
""",
        encoding="utf-8",
    )
    (fe / "src" / "app" / "(portal)" / "directory").mkdir(parents=True)
    (fe / "src" / "app" / "(portal)" / "directory" / "page.tsx").write_text(
        """import { DirectoryHub } from "@/components/directory/DirectoryHub";
export default function DirectoryPage() { return <DirectoryHub searchParams={new URLSearchParams()} />; }
""",
        encoding="utf-8",
    )
    (fe / "src" / "app" / "(portal)" / "items" / "[itemId]").mkdir(parents=True)
    (fe / "src" / "app" / "(portal)" / "items" / "[itemId]" / "page.tsx").write_text(
        "export default function ItemDetailPage() { return <div>Detail</div>; }\n",
        encoding="utf-8",
    )
    (fe / "src" / "app" / "(portal)" / "layout.tsx").write_text(
        "export default function PortalLayout({ children }: any) { return <div>{children}</div>; }\n",
        encoding="utf-8",
    )
    _git(fe, "add", ".")
    _git(fe, "commit", "-q", "-m", "init frontend")

    # 1. Editing leaf component maps through tsconfig alias `@/` to bare `/directory` AND flags query-param trap!
    imp_comp = ui_proof.analyze_ui_impact(
        ws, ["web_app/src/components/directory/DirectoryHub.tsx"]
    )
    assert imp_comp["default_capture_routes"] == ["/directory"]
    assert len(imp_comp["default_view_traps"]) == 1
    assert imp_comp["default_view_traps"][0]["line"] == 3
    assert "DirectoryHub.tsx" in imp_comp["default_view_traps"][0]["path"]

    # 2. Editing imported CSS also resolves back through DirectoryHub.tsx -> /directory!
    imp_css = ui_proof.analyze_ui_impact(
        ws, ["web_app/src/components/directory/directory.css"]
    )
    assert imp_css["default_capture_routes"] == ["/directory"]

    # 3. Editing layout affects both static `/directory` and dynamic `/items/[itemId]`, keeping default capture static-only!
    imp_layout = ui_proof.analyze_ui_impact(ws, ["web_app/src/app/(portal)/layout.tsx"])
    assert "/directory" in imp_layout["default_capture_routes"]
    assert "/items/[itemId]" in imp_layout["dynamic_routes"]
    assert "/items/[itemId]" not in imp_layout["default_capture_routes"]

    # 4. Works identically on committed git `--ref HEAD` via batched cat-file!
    imp_ref = ui_proof.analyze_ui_impact(
        ws,
        ["web_app/src/components/directory/DirectoryHub.tsx"],
        repo_filter="web_app",
        ref="HEAD",
    )
    assert imp_ref["default_capture_routes"] == ["/directory"]
    assert len(imp_ref["default_view_traps"]) == 1


def test_colophon_spec_discovery_workspace_config_sites_ticket_and_search(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".harness.toml").write_text(
        """[ui]
require_visual_proof = true
base_url = "http://127.0.0.1:3000"
viewports = ["1440x900", "390x844"]

[ui.route_specs]
"/directory" = "demo-directory-ux"
"/settings" = "https://specs.example.test/settings-v2/"
""",
        encoding="utf-8",
    )
    state_file = tmp_path / "colophon-state.json"
    state_file.write_text(
        json.dumps(
            {
                "authenticated": True,
                "sites": [
                    {
                        "slug": "demo-directory-ux",
                        "visibility": "unlisted",
                        "url": "https://specs.example.test/demo-directory-ux/",
                    },
                    {
                        "slug": "demo-billing-private",
                        "visibility": "private",
                        "url": "https://specs.example.test/demo-billing-private/",
                    },
                    {
                        "slug": "demo-billing-mock",
                        "visibility": "unlisted",
                        "url": "https://specs.example.test/demo-billing-mock/",
                    },
                ],
                "contexts": {
                    "DEMO-7": {
                        "key": "DEMO-7",
                        "context": {
                            "rationale": "Match design at https://specs.example.test/ticket-spec-v3/"
                        },
                        "artifacts": [],
                    }
                },
                "search_hits": [
                    {
                        "title": "Directory v2 layout",
                        "url": "https://specs.example.test/search-hit/",
                        "snippet": "Grouped sidebar and clean tabs",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fake_bin = str(_write_fake_colophon(tmp_path, state_file))

    res = ui_proof.discover_design_specs(
        ws,
        routes_list=["/directory", "/billing", "/settings"],
        ticket_key="DEMO-7",
        query="Directory",
        binary=fake_bin,
    )
    assert res["colophon_available"] is True
    urls = [s["url"] for s in res["specs"]]
    assert "https://specs.example.test/demo-directory-ux/" in urls
    assert "https://specs.example.test/settings-v2/" in urls
    assert "https://specs.example.test/ticket-spec-v3/" in urls
    assert "https://specs.example.test/search-hit/" in urls
    # Auto-matched unlisted billing mock ranks ahead of private site
    billing_specs = [s for s in res["specs"] if s.get("route") == "/billing"]
    assert billing_specs and billing_specs[0]["slug"] == "demo-billing-mock"

    # Offline fallback still returns direct URL specs from .harness.toml cleanly
    state_file.write_text(json.dumps({"authenticated": False}), encoding="utf-8")
    off = ui_proof.discover_design_specs(ws, routes_list=["/settings"], binary=fake_bin)
    assert off["colophon_available"] is False
    assert [s["url"] for s in off["specs"]] == [
        "https://specs.example.test/settings-v2/"
    ]


class _DemoUiHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/secret":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if self.path == "/redir-query":
            self.send_response(302)
            self.send_header("Location", "/redir-query?view=new")
            self.end_headers()
            return
        if path == "/redir-path":
            self.send_response(302)
            self.send_header("Location", "/other-legacy")
            self.end_headers()
            return
        if path == "/spec/forbidden":
            f_body = b"<!doctype html><html><body>Forbidden</body></html>"
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(f_body)))
            self.end_headers()
            self.wfile.write(f_body)
            return
        if path == "/spec/login-redirect":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if path == "/login":
            body = b"<!doctype html><html><head><title>Sign In</title></head><body><h1>Sign In</h1></body></html>"
        elif path in ("/other-legacy", "/a-b", "/a/b", "/redir-query"):
            body = f"<!doctype html><html><head><title>{path}</title></head><body><h1>Route {path}</h1></body></html>".encode()
        elif path == "/spec/directory":
            body = b"""<!doctype html><html><head><title>Directory Design Spec</title></head>
            <body style="font-family:sans-serif;padding:24px;">
              <header><nav><a href="#">Directories</a><a href="#">Mappings</a><a href="#">Review</a></nav></header>
              <aside><a href="#">Group A</a><a href="#">Group B</a></aside>
              <main><h1>Directory Workspace</h1><button>Add Item</button></main>
            </body></html>"""
        elif path == "/directory":
            body = b"""<!doctype html><html><head><title>Directory Live</title></head>
            <body style="font-family:sans-serif;padding:24px;">
              <header><nav><a href="#">Directories</a><a href="#">Mappings</a><a href="#">Review</a></nav></header>
              <aside><a href="#">Group A</a><a href="#">Group B</a></aside>
              <main><h1>Directory Workspace</h1><button>Add Item</button></main>
            </body></html>"""
        elif path == "/broken":
            body = b"""<!doctype html><html><head><title>Broken</title></head>
            <body><h1>Broken Page</h1>
            <script>console.error("render crash"); throw new Error("uncaught boom");</script>
            </body></html>"""
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_real_browser_capture_side_by_side_auth_redirect_console_err_and_tamper_gate(
    tmp_path: Path,
) -> None:
    runtime = ui_proof.probe_browser_runtime()
    if not runtime["ready"]:
        pytest.skip(f"Playwright runtime unavailable: {runtime['reason']}")

    cfg = _cfg(tmp_path)
    ws = tmp_path / "app_repo"
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"demo-web"}\n', encoding="utf-8")
    (ws / "src" / "app" / "directory").mkdir(parents=True)
    (ws / "src" / "app" / "directory" / "page.tsx").write_text(
        "export default function Page() { return <div>Directory</div>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init app")

    actor = radar.Actor("t-vis-1", "antigravity", True)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DemoUiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        # 1. Rejects query-param escape hatch by default (cannot bypass bare `/directory`!)
        with pytest.raises(HarnessError) as exc_q:
            ui_proof.capture_visual_proof(
                cfg,
                ws,
                actor,
                base_url=base_url,
                routes_list=["/directory?view=manage"],
            )
        assert exc_q.value.code == "query_param_not_allowed_on_default_route"

        # 2. Rejects non-HTTP URL schemes (file:// SSRF guard)
        with pytest.raises(HarnessError) as exc_u:
            ui_proof.capture_visual_proof(
                cfg,
                ws,
                actor,
                base_url="file:///etc/passwd",
                routes_list=["/directory"],
            )
        assert exc_u.value.code == "invalid_http_url"

        # 3. Clean bare default-route capture + side-by-side Spec vs Actual comparison PNG!
        cap_ok = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/directory"],
            spec_url=f"{base_url}/spec/directory",
            viewports=["1280x720"],
            wait_ms=50,
            author_provider="antigravity",
        )
        assert cap_ok["ok"] is True
        rcpt = cap_ok["receipt"]
        assert rcpt["routes"] == ["/directory"]
        assert len(rcpt["captures"]) == 1
        c0 = rcpt["captures"][0]
        assert c0["status_code"] == 200
        assert c0["auth_redirected"] is False
        assert c0["console_errors"] == []
        assert c0["page_errors"] == []
        assert "Directory Workspace" in c0["dom"]["headings"]
        assert "Directories" in c0["dom"]["top_nav_items"]
        assert "Group A" in c0["dom"]["sidebar_items"]
        shot_kinds = {s["kind"]: s for s in c0["screenshots"]}
        assert {"fold", "full", "spec", "compare"}.issubset(shot_kinds)
        for s in shot_kinds.values():
            p = Path(s["path"])
            assert p.is_file() and s["width"] > 0 and s["height"] > 0

        # 4. Auth redirect to `/login` fails loudly AND invalidates earlier passing receipt on same tree!
        cap_auth = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/secret"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert cap_auth["ok"] is False
        assert cap_auth["receipt"]["captures"][0]["auth_redirected"] is True
        valid_after_fail, fail_reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws,
            repo=rcpt["repo"],
            tree_sha=rcpt["tree_sha"],
            required_routes=["/directory"],
        )
        assert valid_after_fail is None
        assert any("failed capture" in r.lower() for r in fail_reasons)

        # 5. Uncaught pageerror + console.error fails loudly!
        cap_broken = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/broken"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert cap_broken["ok"] is False
        bc0 = cap_broken["receipt"]["captures"][0]
        assert bc0["page_errors"] and bc0["console_errors"]

        # 6. Fresh passing capture validates, then tampering 1 byte on disk fails SHA256 check!
        cap_ok2 = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/directory"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert cap_ok2["ok"] is True
        rcpt2 = cap_ok2["receipt"]
        found, reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws,
            repo=rcpt2["repo"],
            tree_sha=rcpt2["tree_sha"],
            required_routes=["/directory"],
        )
        assert found is not None and reasons == []

        fold_png = Path(rcpt2["captures"][0]["screenshots"][0]["path"])
        orig_bytes = fold_png.read_bytes()
        # Trailing garbage byte after IEND is rejected by full RFC-2083 PNG validator
        fold_png.write_bytes(orig_bytes + b"\x00")
        corrupt_found, c_reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws,
            repo=rcpt2["repo"],
            tree_sha=rcpt2["tree_sha"],
            required_routes=["/directory"],
        )
        assert corrupt_found is None
        assert any("valid decodable png" in r.lower() for r in c_reasons)

        # Swapping with a different valid 1280x720 PNG is rejected by SHA256 digest mismatch!
        fold_png.write_bytes(_make_png(1280, 720))
        tampered, t_reasons = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws,
            repo=rcpt2["repo"],
            tree_sha=rcpt2["tree_sha"],
            required_routes=["/directory"],
        )
        assert tampered is None
        assert any("digest mismatch" in r.lower() for r in t_reasons)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("review_catalog")
def test_attach_visual_proof_multimodal_consult_leak_gate_and_land_require_visual(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "repo"
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"demo-ui"}\n', encoding="utf-8")
    (ws / "AGENTS.md").write_text(
        "# Demo UI Architecture\nUse clean grouped sidebar and tabs.\n",
        encoding="utf-8",
    )
    (ws / "src" / "app" / "directory").mkdir(parents=True)
    (ws / "src" / "app" / "directory" / "page.tsx").write_text(
        "export default function DirectoryPage() { return <div>V1</div>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "base")

    # Feature branch editing `/directory` with a query-param trap
    _git(ws, "checkout", "-q", "-b", "feat/directory-ui")
    (ws / "src" / "app" / "directory" / "page.tsx").write_text(
        """export default function DirectoryPage({ searchParams }: any) {
  const mode = searchParams.get("view") === "manage";
  return <div>{mode ? "New" : "Old"}</div>;
}
""",
        encoding="utf-8",
    )
    _git(ws, "add", "src/app/directory/page.tsx")
    _git(ws, "commit", "-q", "-m", "update directory page")
    _git(ws, "checkout", "-q", "main")

    actor = radar.Actor("t-land-vis", "antigravity", True)

    # 1. Without visual proof, `land_branch(..., require_visual=True)` BLOCKS with actionable fix!
    blocked = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=True,
    )
    assert blocked["ok"] is False and blocked["verdict"] == "BLOCKED"
    assert any(f["category"] == "visual" for f in blocked["actionable_failures"])
    assert blocked["visual_proof"]["default_capture_routes"] == ["/directory"]
    assert len(blocked["visual_proof"]["default_view_traps"]) == 1

    # 2. Switch to feature branch, test attach rejects bad PNG & symlinks, then attach valid PNG!
    _git(ws, "checkout", "-q", "feat/directory-ui")
    bad_file = tmp_path / "not-a-png.txt"
    bad_file.write_text("hello", encoding="utf-8")
    with pytest.raises(HarnessError) as exc_bad:
        ui_proof.attach_visual_proof(
            cfg, ws, actor, route="/directory", image_path=bad_file
        )
    assert exc_bad.value.code == "invalid_png_artifact"

    good_png = tmp_path / "actual.png"
    good_png.write_bytes(_make_png(12, 8))
    spec_png = tmp_path / "spec.png"
    spec_png.write_bytes(_make_png(12, 8))
    sym_png = tmp_path / "link.png"
    os.symlink(good_png, sym_png)
    with pytest.raises(HarnessError):
        ui_proof.attach_visual_proof(
            cfg, ws, actor, route="/directory", image_path=sym_png
        )

    att = ui_proof.attach_visual_proof(
        cfg,
        ws,
        actor,
        route="/directory",
        image_path=good_png,
        spec_image_path=spec_png,
        raw_paths=["src/app/directory/page.tsx"],
        author_provider="antigravity",
    )
    assert att["ok"] is True
    vis_id = att["visual_id"]

    # 3. Multimodal `consult.build_consult_packet` attaches screenshots, trap warning & rubric, and screens leaks!
    pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/directory/page.tsx"],
        author_provider="antigravity",
        # The author's host serves two vendors: it names the model it ran.
        author_model="gemini-test-1",
        force_visual=True,
    )
    assert pkt["ok"] is True
    assert pkt["visual_proof"]["visual_id"] == vis_id
    assert len(pkt["visual_proof"]["screenshots"]) == 2
    assert "Visual Proof & Design Fidelity Review (Multimodal)" in pkt["brief"]
    assert "Default-View Query-Param Traps Detected" in pkt["brief"]
    assert "VISUAL_PASS" in pkt["brief"]
    assert f"harness ui record --receipt {vis_id}" in pkt["brief"]

    # Leak gate suppresses multimodal brief if private denylist term is present
    dl_file = tmp_path / "denylist.txt"
    dl_file.write_text("SecretClientName\n", encoding="utf-8")
    strict_rules = leak.Ruleset.local(leak.Denylist.load(dl_file))
    pkt_leak = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/directory/page.tsx"],
        context="Verify SecretClientName directory redesign",
        author_provider="antigravity",
        force_visual=True,
        ruleset=strict_rules,
    )
    assert pkt_leak["ok"] is False
    assert pkt_leak["delegate_task"]["task"] == ""

    # 4. Back on main: `land_branch(..., require_visual=True)` is now READY,
    #    while `require_visual_review=True` blocks until cross-provider visual review passes!
    _git(ws, "checkout", "-q", "main")
    ready = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=True,
    )
    assert ready["ok"] is True and ready["verdict"] == "READY"

    needs_rev = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=True,
        require_visual_review=True,
    )
    assert needs_rev["ok"] is False and needs_rev["verdict"] == "BLOCKED"

    # A `fail` visual verdict ALWAYS blocks even when `require_visual=False`!
    receipts.record_visual_review(
        cfg,
        ws,
        visual_id=vis_id,
        verdict="fail",
        reviewer_provider="codex",
        summary="Legacy toolbar still shown on bare /directory",
    )
    rejected = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=False,
    )
    assert rejected["ok"] is False and rejected["verdict"] == "BLOCKED"

    # Anti-review-shopping: cannot flip a rejected finalized capture back to `pass`!
    with pytest.raises(HarnessError) as exc_shop:
        receipts.record_visual_review(
            cfg,
            ws,
            visual_id=vis_id,
            verdict="pass",
            reviewer_provider="codex",
            reviewer_model="gpt-5.4",
            summary="Attempt to override fail on same receipt",
        )
    assert exc_shop.value.code == "review_shopping_rejected"

    # Re-attaching a fresh capture keeps the rejection sticky until an authenticated independent pass!
    _git(ws, "checkout", "-q", "feat/directory-ui")
    att2 = ui_proof.attach_visual_proof(
        cfg,
        ws,
        actor,
        route="/directory",
        image_path=good_png,
        spec_image_path=spec_png,
        raw_paths=["src/app/directory/page.tsx"],
        author_provider="antigravity",
    )
    vis_id_2 = att2["receipt"]["visual_id"]
    _git(ws, "checkout", "-q", "main")
    still_sticky = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=True,
        require_visual_review=False,
    )
    assert still_sticky["ok"] is False and still_sticky["verdict"] == "BLOCKED"

    # Authenticated independent cross-provider `pass` clears the sticky fail and unblocks!
    vis_disp = receipts.create_review_dispatch(
        cfg,
        ws,
        actor,
        repo=att2["receipt"]["repo"],
        tree_sha=att2["receipt"]["tree_sha"],
        author_provider="antigravity",
        author_model="gemini-test-1",
        target_provider="codex",
        target_model="gpt-5.4",
        kind="visual",
        receipt_id=vis_id_2,
        manifest_sha=att2["receipt"]["manifest_sha"],
    )
    reviewer_actor = radar.Actor("t-codex-vis-rev", "codex", True)
    receipts.record_visual_review(
        cfg,
        ws,
        visual_id=vis_id_2,
        verdict="pass",
        reviewer_provider="codex",
        reviewer_model="gpt-5.4",
        reviewer_thread=reviewer_actor.thread_id,
        caller_thread=reviewer_actor.thread_id,
        caller_provider=reviewer_actor.provider,
        reviewer_run_id="run-visual-pass",
        dispatch_id=vis_disp["dispatch_id"],
        require_independent=True,
        summary="VISUAL_PASS: matches grouped sidebar and top tabs",
    )
    telemetry.record(
        cfg,
        ws,
        actor,
        "ui_visual_review",
        ok=True,
        meta={"visual_id": vis_id_2, "cross_provider": True},
    )
    passed = land.land_branch(
        cfg,
        ws,
        actor,
        "feat/directory-ui",
        into_ref="main",
        require_visual=True,
        require_visual_review=True,
    )
    assert passed["ok"] is True and passed["verdict"] == "READY"

    # Telemetry scoreboard tracks visual proof captures and cross-provider visual reviews
    stats = telemetry.summarize(cfg, workspace=ws, days=7)
    assert stats["visual_proof"]["captures"] >= 1
    assert stats["visual_proof"]["cross_provider_reviews"] >= 1
    assert "visual proof:" in telemetry.format_stats_text(stats)

    # Work submit comment attaches Visual Proof Receipt cleanly (leak-screened)
    _git(ws, "checkout", "-q", "feat/directory-ui")
    state_file = tmp_path / "col-work.json"
    state_file.write_text(
        json.dumps({"authenticated": True, "comments": []}), encoding="utf-8"
    )
    fake_bin = str(_write_fake_colophon(tmp_path, state_file))
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Directory UI redesign",
        project_key="DEMO",
        raw_files=["src/app/directory/page.tsx"],
        colophon_bin=fake_bin,
    )
    assert started["ok"] is True
    sub = work.submit_work(
        cfg,
        ws,
        actor,
        work_id=started["item"]["id"],
        raw_paths=["src/app/directory/page.tsx"],
        colophon_bin=fake_bin,
    )
    assert sub["ok"] is True and sub["comment_posted"] is True
    saved_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert any(vis_id_2 in c["body"] for c in saved_state["comments"])


def test_ui_cli_flags_and_doctor_visual_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "cli-ui-thread")

    ws = tmp_path / "cli_ws"
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"cli-ui"}\n', encoding="utf-8")
    (ws / "src" / "app" / "reports").mkdir(parents=True)
    (ws / "src" / "app" / "reports" / "page.tsx").write_text(
        "export default function ReportsPage() { return <div>Reports</div>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")

    # 1. `harness ui routes` with `--workspace` and `--json` AFTER subcommand
    rc = harness_cli.main(
        ["ui", "routes", "src/app/reports/page.tsx", "--workspace", str(ws), "--json"]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["default_capture_routes"] == ["/reports"]

    # 2. `harness land check --require-visual` blocks until screenshot attached
    rc_blk = harness_cli.main(
        [
            "land",
            "check",
            "src/app/reports/page.tsx",
            "--workspace",
            str(ws),
            "--require-visual",
        ]
    )
    assert rc_blk == 3
    blk_out = capsys.readouterr().out
    assert "BLOCKED" in blk_out and "visual" in blk_out.lower()

    # 3. `harness ui attach` + `harness ui record` + `harness ui status`
    shot = tmp_path / "reports.png"
    shot.write_bytes(_make_png(10, 10))
    rc_att = harness_cli.main(
        [
            "ui",
            "--workspace",
            str(ws),
            "--json",
            "attach",
            "src/app/reports/page.tsx",
            "--route",
            "/reports",
            "--image",
            str(shot),
        ]
    )
    assert rc_att == 0
    att_out = json.loads(capsys.readouterr().out)
    vid = att_out["visual_id"]

    rc_rec = harness_cli.main(
        [
            "ui",
            "record",
            "--workspace",
            str(ws),
            "--receipt",
            vid,
            "--verdict",
            "pass",
            "--reviewer",
            "codex",
            "--summary",
            "VISUAL_PASS",
            "--json",
        ]
    )
    assert rc_rec == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["review_verdict"] == "pass"

    rc_ok = harness_cli.main(
        [
            "land",
            "check",
            "src/app/reports/page.tsx",
            "--workspace",
            str(ws),
            "--require-visual",
        ]
    )
    assert rc_ok == 0
    assert "land-check: OK" in capsys.readouterr().out

    # 4. `harness ui status` returns the receipt cleanly
    rc_st = harness_cli.main(["ui", "status", "--workspace", str(ws), "--json"])
    assert rc_st == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["receipt"]["visual_id"] == vid


@pytest.mark.usefixtures("review_catalog")
def test_consult_allows_local_users_home_workspace_and_blocks_foreign_home_path(
    tmp_path: Path,
) -> None:
    # Simulate a workspace & state directory under a user-home layout where `path.home` fires.
    home_seg = "Us" + "ers"
    ws = tmp_path / home_seg / "alice" / "work" / "web"
    _init_repo(ws, "main")
    (ws / "src" / "app" / "home").mkdir(parents=True)
    (ws / "src" / "app" / "home" / "page.tsx").write_text(
        "export default function Home() { return <div>Home</div>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")

    cfg = paths.resolve(
        {
            "HOME": str(tmp_path / home_seg / "alice"),
            "XDG_STATE_HOME": str(tmp_path / home_seg / "alice" / ".local" / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / home_seg / "alice" / ".config"),
            "XDG_DATA_HOME": str(tmp_path / home_seg / "alice" / ".local" / "share"),
            "XDG_CACHE_HOME": str(tmp_path / home_seg / "alice" / ".cache"),
        }
    )
    actor = radar.Actor("t-home", "antigravity", True)
    shot = tmp_path / "home.png"
    shot.write_bytes(_make_png(8, 8))
    ui_proof.attach_visual_proof(
        cfg,
        ws,
        actor,
        route="/home",
        image_path=shot,
        raw_paths=["src/app/home/page.tsx"],
    )

    ok_pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/home/page.tsx"],
        author_provider="antigravity",
        force_visual=True,
    )
    assert ok_pkt["ok"] is True
    assert ok_pkt["delegate_task"]["task"] != ""
    assert len(ok_pkt["visual_proof"]["screenshots"]) == 1

    # Unrelated home path inside user context MUST still be blocked!
    foreign_path = "/" + home_seg + "/bob/private.pem"
    bad_pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/home/page.tsx"],
        context=f"Check key in {foreign_path}",
        author_provider="antigravity",
        force_visual=True,
    )
    assert bad_pkt["ok"] is False
    assert bad_pkt["delegate_task"]["task"] == ""

    # P1-1: Sibling workspace prefix path MUST still be blocked (no substring prefix bypass)!
    sibling_path = "/" + home_seg + "/alice/work/web-other/secret.env"
    sib_pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/home/page.tsx"],
        context=f"Compare with {sibling_path}",
        author_provider="antigravity",
        force_visual=True,
    )
    assert sib_pkt["ok"] is False
    assert sib_pkt["delegate_task"]["task"] == ""

    # P1-1: Foreign home path after carriage return (\r) MUST still be blocked!
    cr_pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/home/page.tsx"],
        context=f"note\r{foreign_path}",
        author_provider="antigravity",
        force_visual=True,
    )
    assert cr_pkt["ok"] is False
    assert cr_pkt["delegate_task"]["task"] == ""

    # P1-1 & P2-3: Non-PNG file passed to screenshot_paths is rejected (never attached or exempted)
    txt_file = tmp_path / home_seg / "alice" / "notes.txt"
    txt_file.write_text("not a png", encoding="utf-8")
    non_png_pkt = consult.build_consult_packet(
        cfg,
        ws,
        actor,
        raw_paths=["src/app/home/page.tsx"],
        screenshot_paths=[str(txt_file)],
        author_provider="antigravity",
        force_visual=True,
    )
    assert all(
        s["path"] != str(txt_file.resolve())
        for s in non_png_pkt["visual_proof"]["screenshots"]
    )
    assert non_png_pkt["visual_proof"]["artifact_errors"]


@pytest.mark.usefixtures("review_catalog")
def test_codex_round1_p1_and_p2_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    actor = radar.Actor("t-reg", "antigravity", True)

    # P2-5: Link-local / cloud metadata URLs rejected loudly
    ll_ipv6_host = "[" + "fe80" + "::1]"
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        f"http://{ll_ipv6_host}/admin",
        "http://metadata.google.internal/computeMetadata/v1/",
    ):
        with pytest.raises(HarnessError) as exc_ll:
            ui_proof.validate_http_url(bad_url)
        assert exc_ll.value.code == "invalid_http_url"

    # P1-3: Route slugs never collide for /a-b vs /a/b or / vs /root
    assert ui_proof._route_to_slug("/a-b", 0) != ui_proof._route_to_slug("/a/b", 1)  # pyright: ignore[reportPrivateUsage]
    assert ui_proof._route_to_slug("/", 0) != ui_proof._route_to_slug("/root", 1)  # pyright: ignore[reportPrivateUsage]

    # P1-4: 8-byte PNG signature AND 37-byte header-only PNG (no IDAT) rejected everywhere
    bogus_png = tmp_path / "bogus.png"
    bogus_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert receipts.is_valid_png_bytes(bogus_png.read_bytes()) == (False, 0, 0)
    ihdr_data = struct.pack(">IIBBBBB", 1440, 900, 8, 2, 0, 0, 0)
    no_idat_png = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF)
        + struct.pack(">I", 0)
        + b"IEND"
        + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)
    )
    assert receipts.is_valid_png_bytes(no_idat_png) == (False, 0, 0)

    # P1-5 & P1-4: Review-only implies proof required; multi-viewport & per-viewport spec matrix enforced
    ws_pol = tmp_path / "pol_repo"
    _init_repo(ws_pol, "main")
    (ws_pol / ".harness.toml").write_text(
        """[ui]
viewports = ["1440x900", "390x844"]
[ui.route_specs]
"/directory" = "https://specs.example.test/dir/"
""",
        encoding="utf-8",
    )
    (ws_pol / "src" / "app" / "directory").mkdir(parents=True)
    (ws_pol / "src" / "app" / "directory" / "page.tsx").write_text(
        "export default function P() { return <div/>; }\n", encoding="utf-8"
    )
    _git(ws_pol, "add", ".")
    _git(ws_pol, "commit", "-q", "-m", "init")
    head_tree = receipts.git_tree_sha_for_commit(ws_pol, "HEAD") or ""

    # P1-5: require_review=True alone blocks when no receipt exists!
    rev_only = ui_proof.evaluate_visual_gate(
        cfg,
        ws_pol,
        repo_key="pol_repo",
        tree_sha=head_tree,
        changed_files=["src/app/directory/page.tsx"],
        require_visual=False,
        require_review=True,
    )
    assert rev_only["ok"] is False

    # P1-4: 1x1 valid PNG labeled as 1440x900 MUST be rejected loudly!
    tiny_png = tmp_path / "tiny.png"
    tiny_png.write_bytes(_make_png(1, 1))
    with pytest.raises(HarnessError) as exc_dim:
        ui_proof.attach_visual_proof(
            cfg,
            ws_pol,
            actor,
            route="/directory",
            image_path=tiny_png,
            viewport="1440x900",
            raw_paths=["src/app/directory/page.tsx"],
        )
    assert exc_dim.value.code == "invalid_png_dimensions"

    # Attach real 1440x900 desktop-only without mobile viewport or spec -> MUST still fail!
    good_png = tmp_path / "good.png"
    good_png.write_bytes(_make_png(320, 320))
    desk_png = tmp_path / "desk.png"
    desk_png.write_bytes(_make_png(1440, 900))
    mob_png = tmp_path / "mob.png"
    mob_png.write_bytes(_make_png(390, 844))
    ui_proof.attach_visual_proof(
        cfg,
        ws_pol,
        actor,
        route="/directory",
        image_path=desk_png,
        viewport="1440x900",
        raw_paths=["src/app/directory/page.tsx"],
    )
    partial_gate = ui_proof.evaluate_visual_gate(
        cfg,
        ws_pol,
        repo_key="pol_repo",
        tree_sha=head_tree,
        changed_files=["src/app/directory/page.tsx"],
        require_visual=True,
    )
    assert partial_gate["ok"] is False
    assert any("390x844" in r for r in partial_gate["reasons"])
    assert any("design-spec" in r for r in partial_gate["reasons"])

    # P1-4: Desktop + mobile captures where spec exists ONLY on desktop (missing on mobile) MUST fail!
    d_sha, d_sz, d_w, d_h = ui_proof._sha256_file(desk_png)  # pyright: ignore[reportPrivateUsage]
    m_sha, m_sz, m_w, m_h = ui_proof._sha256_file(mob_png)  # pyright: ignore[reportPrivateUsage]
    fp_pol = receipts.compute_tree_fingerprint(ws_pol, ["src/app/directory/page.tsx"])
    receipts.save_visual_receipt(
        cfg,
        ws_pol,
        actor,
        fingerprint=fp_pol,
        base_url="http://127.0.0.1:3000",
        routes=["/directory"],
        captures=[
            {
                "route": "/directory",
                "viewport": "1440x900",
                "requested_url": "http://127.0.0.1:3000/directory",
                "final_url": "http://127.0.0.1:3000/directory",
                "ok": True,
                "spec_status": "captured",
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1440x900",
                        "path": str(desk_png),
                        "sha256": d_sha,
                        "bytes": d_sz,
                        "width": d_w,
                        "height": d_h,
                    },
                    {
                        "kind": "spec",
                        "viewport": "1440x900",
                        "path": str(desk_png),
                        "sha256": d_sha,
                        "bytes": d_sz,
                        "width": d_w,
                        "height": d_h,
                    },
                ],
            },
            {
                "route": "/directory",
                "viewport": "390x844",
                "requested_url": "http://127.0.0.1:3000/directory",
                "final_url": "http://127.0.0.1:3000/directory",
                "ok": True,
                "spec_status": "",
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "390x844",
                        "path": str(mob_png),
                        "sha256": m_sha,
                        "bytes": m_sz,
                        "width": m_w,
                        "height": m_h,
                    },
                ],
            },
        ],
        ok=True,
    )
    miss_mob_spec = ui_proof.evaluate_visual_gate(
        cfg,
        ws_pol,
        repo_key="pol_repo",
        tree_sha=head_tree,
        changed_files=["src/app/directory/page.tsx"],
        require_visual=True,
    )
    assert miss_mob_spec["ok"] is False
    assert any("/directory@390x844" in r for r in miss_mob_spec["reasons"])

    # P1-2: Legacy receipt with redirected=True and query-bearing final_url (no unexpected_redirect field) MUST fail!
    receipts.save_visual_receipt(
        cfg,
        ws_pol,
        actor,
        fingerprint=fp_pol,
        base_url="http://127.0.0.1:3000",
        routes=["/directory"],
        captures=[
            {
                "route": "/directory",
                "viewport": "1440x900",
                "requested_url": "http://127.0.0.1:3000/directory",
                "final_url": "http://127.0.0.1:3000/directory?view=new",
                "redirected": True,
                "auth_redirected": False,
                "query_bypass": False,
                "ok": True,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1440x900",
                        "path": str(desk_png),
                        "sha256": d_sha,
                        "bytes": d_sz,
                        "width": d_w,
                        "height": d_h,
                    },
                ],
            }
        ],
        ok=True,
    )
    leg_found, _ = receipts.lookup_fresh_visual_receipt(
        cfg, ws_pol, repo="pol_repo", tree_sha=head_tree, required_routes=["/directory"]
    )
    assert leg_found is None

    # P1-4: Unresolved configured Colophon slug fails loudly instead of silently passing capture!
    ws_slug = tmp_path / "slug_repo"
    _init_repo(ws_slug, "main")
    (ws_slug / ".harness.toml").write_text(
        '[ui.route_specs]\n"/directory" = "nonexistent-slug"\n', encoding="utf-8"
    )
    slug_state = tmp_path / "slug-state.json"
    slug_state.write_text(
        json.dumps({"authenticated": True, "sites": []}), encoding="utf-8"
    )
    slug_bin = str(_write_fake_colophon(tmp_path, slug_state))
    with pytest.raises(HarnessError) as exc_slug:
        ui_proof.capture_visual_proof(
            cfg,
            ws_slug,
            actor,
            base_url="http://127.0.0.1:3000",
            routes_list=["/directory"],
            binary=slug_bin,
        )
    assert exc_slug.value.code == "colophon_spec_slug_not_found"

    # P1-7: Deep 6-hop component chain still resolves `/deep` (no 5-hop silent cutoff)!
    ws_deep = tmp_path / "deep_repo"
    _init_repo(ws_deep, "main")
    (ws_deep / "src" / "c").mkdir(parents=True)
    (ws_deep / "src" / "c" / "c6.tsx").write_text(
        "export const C6 = 1;\n", encoding="utf-8"
    )
    for idx in range(5, 0, -1):
        (ws_deep / "src" / "c" / f"c{idx}.tsx").write_text(
            f'import {{ C{idx + 1} }} from "./c{idx + 1}";\nexport const C{idx} = C{idx + 1};\n',
            encoding="utf-8",
        )
    (ws_deep / "src" / "app" / "deep").mkdir(parents=True)
    (ws_deep / "src" / "app" / "deep" / "page.tsx").write_text(
        'import { C1 } from "../../c/c1";\nexport default function Deep() { return C1; }\n',
        encoding="utf-8",
    )
    _git(ws_deep, "add", ".")
    _git(ws_deep, "commit", "-q", "-m", "deep")
    imp_deep = ui_proof.analyze_ui_impact(ws_deep, ["src/c/c6.tsx"])
    assert imp_deep["default_capture_routes"] == ["/deep"]

    # P1-8: Concurrent attempts within same second preserve immutable attempt order, AND evicted attempt cannot resurrect!
    same_ts = 1_800_000_000
    g_sha, g_sz, g_w, g_h = ui_proof._sha256_file(good_png)  # pyright: ignore[reportPrivateUsage]
    fp_deep = receipts.compute_tree_fingerprint(ws_deep, ["src/app/deep/page.tsx"])
    receipts.save_visual_receipt(
        cfg,
        ws_deep,
        actor,
        fingerprint=fp_deep,
        base_url="",
        routes=["/deep"],
        captures=[],
        ok=False,
        visual_id="vis-attempt-a",
        now=same_ts,
    )
    receipts.save_visual_receipt(
        cfg,
        ws_deep,
        actor,
        fingerprint=fp_deep,
        base_url="",
        routes=["/deep"],
        captures=[],
        ok=False,
        visual_id="vis-attempt-b",
        now=same_ts,
    )
    # Attempt A finishes later with ok=True -> finalize_visual_receipt updates in-place keeping A's earlier rowid!
    receipts.finalize_visual_receipt(
        cfg,
        ws_deep,
        visual_id="vis-attempt-a",
        captures=[
            {
                "source": "attached",
                "route": "/deep",
                "viewport": "320x320",
                "ok": True,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "320x320",
                        "path": str(good_png),
                        "sha256": g_sha,
                        "bytes": g_sz,
                        "width": g_w,
                        "height": g_h,
                    }
                ],
            }
        ],
        ok=True,
        now=same_ts + 5,
    )
    conc_found, _ = receipts.lookup_fresh_visual_receipt(
        cfg,
        ws_deep,
        repo="deep_repo",
        tree_sha=fp_deep.tree_sha,
        required_routes=["/deep"],
        now=same_ts + 10,
    )
    assert conc_found is None

    # Evicted attempt cannot resurrect a newer row ahead of B via finalize_visual_receipt!
    with pytest.raises(HarnessError) as exc_evict:
        receipts.finalize_visual_receipt(
            cfg,
            ws_deep,
            visual_id="vis-evicted-attempt",
            captures=[],
            ok=True,
            now=same_ts + 10,
        )
    assert exc_evict.value.code == "visual_receipt_not_found"

    # Round 3 regressions: invalid PNG filter byte 5, duplicate IHDR, trailing zlib data,
    # conflicting viewport metadata, legacy bad final_urls, page->page re-export, IPv4-mapped IPv6, sibling repo receipt!
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr_4x4 = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    # Invalid filter byte 5
    bad_filt_raw = b"".join(b"\x05" + (b"\x00\x00\x00" * 4) for _ in range(4))
    bad_filt_png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_4x4)
        + _chunk(b"IDAT", zlib.compress(bad_filt_raw))
        + _chunk(b"IEND", b"")
    )
    assert receipts.is_valid_png_bytes(bad_filt_png) == (False, 0, 0)
    # Duplicate IHDR
    good_raw_4 = b"".join(b"\x00" + (b"\x00\x00\x00" * 4) for _ in range(4))
    dup_ihdr_png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_4x4)
        + _chunk(b"IHDR", ihdr_4x4)
        + _chunk(b"IDAT", zlib.compress(good_raw_4))
        + _chunk(b"IEND", b"")
    )
    assert receipts.is_valid_png_bytes(dup_ihdr_png) == (False, 0, 0)
    # Trailing garbage after zlib stream inside IDAT
    trail_zlib_png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_4x4)
        + _chunk(b"IDAT", zlib.compress(good_raw_4) + b"JUNK")
        + _chunk(b"IEND", b"")
    )
    assert receipts.is_valid_png_bytes(trail_zlib_png) == (False, 0, 0)

    # Conflicting capture vs artifact viewport metadata (320x320 PNG under 1440x900 capture) MUST fail!
    vp_ok, vp_errs = receipts.verify_capture_artifacts_on_disk(
        [
            {
                "route": "/deep",
                "viewport": "1440x900",
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "320x320",
                        "path": str(good_png),
                        "sha256": g_sha,
                    }
                ],
            }
        ]
    )
    assert vp_ok is False and any("conflicting viewport" in e.lower() for e in vp_errs)

    # Legacy/browser receipts with about:blank, /login, "", or ;params MUST fail!
    for bad_final in (
        "about:blank",
        "/login",
        "",
        "http://127.0.0.1:3000/directory;evil=1",
    ):
        receipts.save_visual_receipt(
            cfg,
            ws_pol,
            actor,
            fingerprint=fp_pol,
            base_url="http://127.0.0.1:3000",
            routes=["/directory"],
            captures=[
                {
                    "route": "/directory",
                    "viewport": "1440x900",
                    "requested_url": "http://127.0.0.1:3000/directory",
                    "final_url": bad_final,
                    "ok": True,
                    "screenshots": [
                        {
                            "kind": "fold",
                            "viewport": "1440x900",
                            "path": str(desk_png),
                            "sha256": d_sha,
                            "bytes": d_sz,
                            "width": d_w,
                            "height": d_h,
                        }
                    ],
                }
            ],
            ok=True,
        )
        bad_leg, _ = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws_pol,
            repo="pol_repo",
            tree_sha=head_tree,
            required_routes=["/directory"],
        )
        assert bad_leg is None

    # Page-to-page re-export (`c.tsx -> app/one/page.tsx -> app/two/page.tsx`) detects BOTH `/one` and `/two`!
    ws_reexp = tmp_path / "reexp_repo"
    _init_repo(ws_reexp, "main")
    (ws_reexp / "src" / "app" / "one").mkdir(parents=True)
    (ws_reexp / "src" / "app" / "two").mkdir(parents=True)
    (ws_reexp / "src" / "leaf.tsx").write_text(
        "export const Leaf = () => null;\n", encoding="utf-8"
    )
    (ws_reexp / "src" / "app" / "one" / "page.tsx").write_text(
        'import { Leaf } from "../../leaf";\nexport default function One() { return Leaf(); }\n',
        encoding="utf-8",
    )
    (ws_reexp / "src" / "app" / "two" / "page.tsx").write_text(
        'export { default } from "../one/page";\n', encoding="utf-8"
    )
    _git(ws_reexp, "add", ".")
    _git(ws_reexp, "commit", "-q", "-m", "reexp")
    imp_reexp = ui_proof.analyze_ui_impact(ws_reexp, ["src/leaf.tsx"])
    assert set(imp_reexp["default_capture_routes"]) == {"/one", "/two"}

    # IPv4-mapped AND IPv4-translated IPv6 link-local + 0.0.0.0/8 rejected; loopback ::1 stays allowed!
    for bad_v6 in (
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:0:169.254.169.254]/latest/meta-data/",
        "http://0.0.0.1/admin",
        "http://[::ffff:0.0.0.1]/admin",
        "http://[::ffff:0:0.0.0.1]/admin",
        "http://127.0.0.1:99999/bad-port",
    ):
        with pytest.raises(HarnessError) as exc_v6m:
            ui_proof.validate_http_url(bad_v6)
        assert exc_v6m.value.code == "invalid_http_url"
    assert (
        ui_proof.validate_http_url("http://[::1]:3000/home") == "http://[::1]:3000/home"
    )

    # Round 4 regressions:
    # 1. Requested/final URL containing query/fragment/semicolon (including empty delimiters ?, #, ;),
    #    malformed-port, or malformed-IPv6 MUST fail; default port normalization (:80/:443) MUST pass!
    for bad_req, bad_fin in (
        ("http://127.0.0.1:3000/directory?view=new", "http://127.0.0.1:3000/directory"),
        ("http://127.0.0.1:3000/directory?", "http://127.0.0.1:3000/directory"),
        ("http://127.0.0.1:3000/directory", "http://127.0.0.1:3000/directory#"),
        ("http://127.0.0.1:3000/directory", "http://127.0.0.1:3000/directory;"),
        ("http://127.0.0.1:3000/directory#mode", "http://127.0.0.1:3000/directory"),
        ("http://127.0.0.1:99999/directory", "http://127.0.0.1:99999/directory"),
        ("http://[::1/directory", "http://[::1/directory"),
    ):
        receipts.save_visual_receipt(
            cfg,
            ws_pol,
            actor,
            fingerprint=fp_pol,
            base_url="http://127.0.0.1:3000",
            routes=["/directory"],
            captures=[
                {
                    "route": "/directory",
                    "viewport": "1440x900",
                    "requested_url": bad_req,
                    "final_url": bad_fin,
                    "ok": True,
                    "screenshots": [
                        {
                            "kind": "fold",
                            "viewport": "1440x900",
                            "path": str(desk_png),
                            "sha256": d_sha,
                            "bytes": d_sz,
                            "width": d_w,
                            "height": d_h,
                        }
                    ],
                }
            ],
            ok=True,
        )
        bad_req_found, _ = receipts.lookup_fresh_visual_receipt(
            cfg,
            ws_pol,
            repo="pol_repo",
            tree_sha=head_tree,
            required_routes=["/directory"],
        )
        assert bad_req_found is None

    # Equivalent explicit default ports (:80 for http, :443 for https) MUST match normalized URLs!
    receipts.save_visual_receipt(
        cfg,
        ws_pol,
        actor,
        fingerprint=fp_pol,
        base_url="https://example.test:443",
        routes=["/directory"],
        captures=[
            {
                "route": "/directory",
                "viewport": "1440x900",
                "requested_url": "https://example.test:443/directory",
                "final_url": "https://example.test/directory",
                "ok": True,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1440x900",
                        "path": str(desk_png),
                        "sha256": d_sha,
                        "bytes": d_sz,
                        "width": d_w,
                        "height": d_h,
                    }
                ],
            }
        ],
        ok=True,
    )
    def_port_found, def_port_reasons = receipts.lookup_fresh_visual_receipt(
        cfg,
        ws_pol,
        repo="pol_repo",
        tree_sha=head_tree,
        required_routes=["/directory"],
    )
    assert def_port_found is not None and def_port_reasons == []

    # 2. Undecodable PNG: PLTE after IDAT and unknown critical chunk MUST be rejected!
    ihdr_idx = struct.pack(">IIBBBBB", 2, 2, 8, 3, 0, 0, 0)
    idx_raw = b"".join(b"\x00\x00\x00" for _ in range(2))
    plte_after_idat = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_idx)
        + _chunk(b"IDAT", zlib.compress(idx_raw))
        + _chunk(b"PLTE", b"\x00\x00\x00\xff\xff\xff")
        + _chunk(b"IEND", b"")
    )
    assert receipts.is_valid_png_bytes(plte_after_idat) == (False, 0, 0)
    unknown_crit_png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_4x4)
        + _chunk(b"CRIT", b"bad")
        + _chunk(b"IDAT", zlib.compress(good_raw_4))
        + _chunk(b"IEND", b"")
    )
    assert receipts.is_valid_png_bytes(unknown_crit_png) == (False, 0, 0)

    # 3. Premature passing review on unfinished receipt MUST be rejected, and finalization resets prior verdict!
    unfinished = receipts.save_visual_receipt(
        cfg,
        ws_deep,
        actor,
        fingerprint=fp_deep,
        base_url="",
        routes=["/deep"],
        captures=[],
        ok=False,
        visual_id="vis-premature-rev",
        now=same_ts + 20,
    )
    with pytest.raises(HarnessError) as exc_prem:
        receipts.record_visual_review(
            cfg,
            ws_deep,
            visual_id=unfinished["visual_id"],
            verdict="pass",
            reviewer_provider="codex",
        )
    assert exc_prem.value.code == "visual_receipt_incomplete"
    # Even if a `fail` verdict existed, finalizing with fresh captures resets review_verdict to `pending`!
    receipts.record_visual_review(
        cfg,
        ws_deep,
        visual_id=unfinished["visual_id"],
        verdict="fail",
        reviewer_provider="codex",
    )
    fin_reset = receipts.finalize_visual_receipt(
        cfg,
        ws_deep,
        visual_id=unfinished["visual_id"],
        captures=[
            {
                "source": "attached",
                "route": "/deep",
                "viewport": "320x320",
                "ok": True,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "320x320",
                        "path": str(good_png),
                        "sha256": g_sha,
                        "bytes": g_sz,
                        "width": g_w,
                        "height": g_h,
                    }
                ],
            }
        ],
        ok=True,
        now=same_ts + 25,
    )
    assert fin_reset["review_verdict"] == "pending"

    # Sibling repository receipt sharing an identical tree SHA MUST be rejected by consult `--visual-receipt`!
    ws_sib = tmp_path / "sib_ws"
    s_a = ws_sib / "repo_a"
    s_b = ws_sib / "repo_b"
    for r in (s_a, s_b):
        _init_repo(r, "main")
        (r / "src" / "app" / "x").mkdir(parents=True)
        (r / "src" / "app" / "x" / "page.tsx").write_text(
            "export default function X() { return null; }\n", encoding="utf-8"
        )
        _git(r, "add", ".")
        _git(r, "commit", "-q", "-m", "same tree")
    att_sib = ui_proof.attach_visual_proof(
        cfg,
        ws_sib,
        actor,
        route="/x",
        image_path=good_png,
        repo_filter="repo_a",
        raw_paths=["repo_a/src/app/x/page.tsx"],
    )
    sib_consult = consult.build_consult_packet(
        cfg,
        ws_sib,
        actor,
        raw_paths=["repo_b/src/app/x/page.tsx"],
        visual_receipt_id=att_sib["visual_id"],
        author_provider="antigravity",
    )
    assert sib_consult["visual_proof"]["screenshots"] == []
    assert sib_consult["visual_proof"]["artifact_errors"]

    # P2-11: Explicit historical visual_receipt_id on different tree AND dirty UI file with force_visual=True
    att_hist = ui_proof.attach_visual_proof(
        cfg,
        ws_deep,
        actor,
        route="/deep",
        image_path=good_png,
        raw_paths=["src/app/deep/page.tsx"],
    )
    (ws_deep / "src" / "app" / "deep" / "page.tsx").write_text(
        'import { C1 } from "../../c/c1";\nexport default function Deep() { return C1 + 1; }\n',
        encoding="utf-8",
    )
    # Dirty UI file exists -> force_visual=True with NO explicit paths must NOT attach committed HEAD receipt!
    dirty_consult = consult.build_consult_packet(
        cfg, ws_deep, actor, author_provider="antigravity", force_visual=True
    )
    assert dirty_consult["visual_proof"]["visual_id"] == ""
    assert dirty_consult["visual_proof"]["screenshots"] == []
    # Explicit historical receipt ID -> flagged as tree mismatch, NOT attached as current-tree proof!
    hist_consult = consult.build_consult_packet(
        cfg,
        ws_deep,
        actor,
        raw_paths=["src/app/deep/page.tsx"],
        visual_receipt_id=att_hist["visual_id"],
        author_provider="antigravity",
    )
    assert hist_consult["visual_proof"]["screenshots"] == []
    assert any(
        "historical tree" in e.lower()
        for e in hist_consult["visual_proof"]["artifact_errors"]
    )

    # P1-1: Shared review_packet_workspace_headers matches build_review_packet verbatim (zero drift!)
    hdr_map = dict(radar.review_packet_workspace_headers(ws_deep))
    lc_hdr = radar.land_check(
        cfg,
        ws_deep,
        actor,
        ["src/app/deep/page.tsx"],
        include_sensors=False,
        review_packet=True,
    )
    pkt_hdr_txt = radar.build_review_packet(ws_deep, lc_hdr)
    for raw_h in hdr_map:
        assert raw_h in pkt_hdr_txt.split("\n")

    # P1-6: Multi-repo land_check evaluates EVERY touched repo (does not stop at a/lib.ts!)
    ws_multi = tmp_path / "multi"
    repo_a = ws_multi / "a"
    repo_b = ws_multi / "b"
    _init_repo(repo_a, "main")
    _init_repo(repo_b, "main")
    (repo_a / "lib.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (repo_b / "src" / "app" / "b").mkdir(parents=True)
    (repo_b / "src" / "app" / "b" / "page.tsx").write_text(
        "export default function B() { return <div/>; }\n", encoding="utf-8"
    )
    _git(repo_a, "add", ".")
    _git(repo_a, "commit", "-q", "-m", "a")
    _git(repo_b, "add", ".")
    _git(repo_b, "commit", "-q", "-m", "b")
    lc_multi = radar.land_check(
        cfg,
        ws_multi,
        actor,
        ["a/lib.ts", "b/src/app/b/page.tsx"],
        include_sensors=False,
        require_visual=True,
    )
    assert lc_multi["ok"] is False
    assert "/b" in lc_multi["visual_proof"]["default_capture_routes"]

    # P1-7: Layout with 16 dynamic + 2 static pages returns ALL routes (no silent truncation)
    ws_lay = tmp_path / "lay_repo"
    _init_repo(ws_lay, "main")
    (ws_lay / "src" / "app").mkdir(parents=True)
    (ws_lay / "src" / "app" / "layout.tsx").write_text(
        "export default function L({ children }: any) { return children; }\n",
        encoding="utf-8",
    )
    for i in range(16):
        d = ws_lay / "src" / "app" / f"a{i:02d}" / "[id]"
        d.mkdir(parents=True)
        (d / "page.tsx").write_text("export default function D() { return null; }\n")
    for name in ("z_static_one", "z_static_two"):
        d = ws_lay / "src" / "app" / name
        d.mkdir(parents=True)
        (d / "page.tsx").write_text("export default function S() { return null; }\n")
    _git(ws_lay, "add", ".")
    _git(ws_lay, "commit", "-q", "-m", "layout")
    imp_lay = ui_proof.analyze_ui_impact(ws_lay, ["src/app/layout.tsx"])
    assert set(imp_lay["default_capture_routes"]) == {"/z_static_one", "/z_static_two"}
    assert len(imp_lay["dynamic_routes"]) == 16

    # P1-7: Dynamic-only UI change STILL blocks when latest visual review verdict is `fail`!
    lay_tree = receipts.git_tree_sha_for_commit(ws_lay, "HEAD") or ""
    att_dyn = ui_proof.attach_visual_proof(
        cfg,
        ws_lay,
        actor,
        route="/a00/123",
        image_path=good_png,
        raw_paths=["src/app/a00/[id]/page.tsx"],
    )
    receipts.record_visual_review(
        cfg,
        ws_lay,
        visual_id=att_dyn["visual_id"],
        verdict="fail",
        reviewer_provider="codex",
        summary="Broken detail layout",
    )
    dyn_gate = ui_proof.evaluate_visual_gate(
        cfg,
        ws_lay,
        repo_key="lay_repo",
        tree_sha=lay_tree,
        changed_files=["src/app/a00/[id]/page.tsx"],
        require_visual=False,
    )
    assert dyn_gate["ok"] is False

    # P2-2: Committed `--ref` reads tsconfig.json from git ref, not mutated working tree!
    ws_ref = tmp_path / "ref_repo"
    _init_repo(ws_ref, "main")
    (ws_ref / "tsconfig.json").write_text(
        '{"compilerOptions":{"paths":{"@old/*":["./src/*"]}}}\n', encoding="utf-8"
    )
    (ws_ref / "src").mkdir(parents=True)
    (ws_ref / "src" / "c.tsx").write_text("export const C = 1;\n", encoding="utf-8")
    (ws_ref / "src" / "app" / "p").mkdir(parents=True)
    (ws_ref / "src" / "app" / "p" / "page.tsx").write_text(
        'import { C } from "@new/c";\nexport default function P() { return C; }\n',
        encoding="utf-8",
    )
    _git(ws_ref, "add", ".")
    _git(ws_ref, "commit", "-q", "-m", "committed tsconfig")
    # Mutate ONLY working-tree tsconfig.json
    (ws_ref / "tsconfig.json").write_text(
        '{"compilerOptions":{"paths":{"@new/*":["./src/*"]}}}\n', encoding="utf-8"
    )
    imp_wt = ui_proof.analyze_ui_impact(ws_ref, ["src/c.tsx"])
    imp_git = ui_proof.analyze_ui_impact(ws_ref, ["src/c.tsx"], ref="HEAD")
    assert imp_wt["default_capture_routes"] == ["/p"]
    assert imp_git["default_capture_routes"] == []

    # P2-1: Linked git worktree shares canonical repo key with root checkout for `land --require-visual`!
    ws_canon = tmp_path / "canon_app"
    _init_repo(ws_canon, "main")
    (ws_canon / "src" / "app" / "dash").mkdir(parents=True)
    (ws_canon / "src" / "app" / "dash" / "page.tsx").write_text(
        "export default function Dash() { return <div>V1</div>; }\n", encoding="utf-8"
    )
    _git(ws_canon, "add", ".")
    _git(ws_canon, "commit", "-q", "-m", "base")
    wt_dir = tmp_path / "feat_dash_worktree"
    _git(ws_canon, "worktree", "add", "-q", "-b", "feat/dash", str(wt_dir), "main")
    (wt_dir / "src" / "app" / "dash" / "page.tsx").write_text(
        "export default function Dash() { return <div>V2</div>; }\n", encoding="utf-8"
    )
    _git(wt_dir, "add", "src/app/dash/page.tsx")
    _git(wt_dir, "commit", "-q", "-m", "v2 dash")
    ui_proof.attach_visual_proof(
        cfg,
        wt_dir,
        actor,
        route="/dash",
        image_path=good_png,
        raw_paths=["src/app/dash/page.tsx"],
    )
    landed_wt = land.land_branch(
        cfg,
        ws_canon,
        actor,
        str(wt_dir),
        into_ref="main",
        require_visual=True,
    )
    assert landed_wt["ok"] is True and landed_wt["verdict"] == "READY"

    # P2-3: `consult --visual` does NOT fall back to an older commit tree's visual receipt!
    (wt_dir / "src" / "app" / "dash" / "page.tsx").write_text(
        "export default function Dash() { return <div>V3</div>; }\n", encoding="utf-8"
    )
    _git(wt_dir, "add", "src/app/dash/page.tsx")
    _git(wt_dir, "commit", "-q", "-m", "v3 dash")
    stale_consult = consult.build_consult_packet(
        cfg,
        wt_dir,
        actor,
        author_provider="antigravity",
        force_visual=True,
    )
    assert stale_consult["visual_proof"]["visual_id"] == ""
    assert stale_consult["visual_proof"]["screenshots"] == []

    # P2-4: Symlinked expired artifact dir never deletes active sibling dir during pruning!
    v_root = receipts.visual_proof_dir(cfg, ws_canon)
    v_root.mkdir(parents=True, exist_ok=True)
    active_dir = v_root / "vis-active0000000001"
    active_dir.mkdir(exist_ok=True)
    marker = active_dir / "keep.txt"
    marker.write_text("do not delete", encoding="utf-8")
    expired_link = v_root / "vis-expired000000001"
    os.symlink(active_dir, expired_link)
    fp_p = receipts.compute_tree_fingerprint(ws_canon, ["src/app/dash/page.tsx"])
    receipts.save_visual_receipt(
        cfg,
        ws_canon,
        actor,
        fingerprint=fp_p,
        base_url="",
        routes=["/dash"],
        captures=[],
        ok=False,
        visual_id="vis-expired000000001",
        now=100,
    )
    with receipts.open_db(cfg, ws_canon, write=True) as conn:
        assert conn is not None
        receipts._prune_visual_receipts(conn, cfg, ws_canon, now=100 + 40 * 86400)  # pyright: ignore[reportPrivateUsage]
    assert active_dir.is_dir() and marker.is_file()

    # P1-8: Failed capture runner attempt saves ok=False row that invalidates earlier passing receipt!
    # First attach a passing receipt on ws_canon HEAD, then simulate runner crash on capture_visual_proof.
    ui_proof.attach_visual_proof(
        cfg,
        ws_canon,
        actor,
        route="/dash",
        image_path=good_png,
        raw_paths=["src/app/dash/page.tsx"],
    )
    canon_tree = receipts.git_tree_sha_for_commit(ws_canon, "HEAD") or ""
    ok_before, _ = receipts.lookup_fresh_visual_receipt(
        cfg, ws_canon, repo="canon_app", tree_sha=canon_tree, required_routes=["/dash"]
    )
    assert ok_before is not None

    real_popen = subprocess.Popen

    class _FailRunnerPopen:
        pid = 999999
        returncode = 1

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            return ("", "simulated crash")

    def _fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and any(
            "harness-ui-" in str(x) for x in cast(list[Any], cmd)
        ):
            return _FailRunnerPopen()
        return real_popen(cast(Any, cmd), *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    # This branch simulates a crashing runner on hosts with or without Chrome.
    with (
        patch.object(
            ui_proof,
            "probe_browser_runtime",
            return_value={
                "ready": True,
                "node": "node",
                "playwright_module": "fake",
                "chrome_executable": "fake",
            },
        ),
        pytest.raises(HarnessError) as exc_fail,
    ):
        ui_proof.capture_visual_proof(
            cfg,
            ws_canon,
            actor,
            base_url="http://127.0.0.1:3000",
            routes_list=["/dash"],
        )
    assert exc_fail.value.code == "ui_capture_failed"
    ok_after, after_reasons = receipts.lookup_fresh_visual_receipt(
        cfg, ws_canon, repo="canon_app", tree_sha=canon_tree, required_routes=["/dash"]
    )
    assert ok_after is None
    assert any("failed capture" in r.lower() for r in after_reasons)


def test_real_browser_redirects_spec_403_and_distinct_route_slugs(
    tmp_path: Path,
) -> None:
    runtime = ui_proof.probe_browser_runtime()
    if not runtime["ready"]:
        pytest.skip(f"Playwright runtime unavailable: {runtime['reason']}")

    cfg = _cfg(tmp_path)
    ws = tmp_path / "redir_app"
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"redir"}\n', encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")
    actor = radar.Actor("t-redir", "antigravity", True)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DemoUiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        # P1-2: Bare route redirecting to `?view=new` MUST fail with query_bypass=True!
        rq = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/redir-query"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert rq["ok"] is False
        c_rq = rq["receipt"]["captures"][0]
        assert c_rq["query_bypass"] is True and c_rq["unexpected_redirect"] is True

        # P1-2: Bare route redirecting to another path MUST fail!
        rp = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/redir-path"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert rp["ok"] is False
        assert rp["receipt"]["captures"][0]["unexpected_redirect"] is True

        # P1-4: Configured spec returning 403 OR HTTP 200 login redirect MUST fail capture!
        r_spec = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/directory"],
            spec_url=f"{base_url}/spec/forbidden",
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert r_spec["ok"] is False
        assert r_spec["receipt"]["captures"][0]["spec_status"] == "auth_required"

        r_spec_login = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/directory"],
            spec_url=f"{base_url}/spec/login-redirect",
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert r_spec_login["ok"] is False
        assert r_spec_login["receipt"]["captures"][0]["spec_status"] == "auth_required"

        # P1-3: `/a-b` and `/a/b` produce distinct PNG paths and distinct SHA256 digests!
        r_pair = ui_proof.capture_visual_proof(
            cfg,
            ws,
            actor,
            base_url=base_url,
            routes_list=["/a-b", "/a/b"],
            viewports=["1280x720"],
            wait_ms=50,
        )
        assert r_pair["ok"] is True
        caps = r_pair["receipt"]["captures"]
        assert len(caps) == 2
        p0 = caps[0]["screenshots"][0]
        p1 = caps[1]["screenshots"][0]
        assert p0["path"] != p1["path"]
        assert p0["sha256"] != p1["sha256"]
    finally:
        server.shutdown()
        server.server_close()


def _pages(repo: Path, routes: list[str]) -> list[str]:
    """One page for each route, committed. The paths of the pages in the workspace."""
    if not (repo / ".git").is_dir():
        _init_repo(repo)
        (repo / "package.json").write_text("{}\n")
    for route in routes:
        page = repo / f"app{route}/page.tsx"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("export default function Page() { return null }\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pages")
    return [f"{repo.name}/app{route}/page.tsx" for route in routes]


def _a_browser_that_shows_every_page(
    _config: Any,
    _node: str,
    _script: str,
    asked: dict[str, Any],
    out: Path,
    *_more: Any,
) -> tuple[int, str, str]:
    """What the browser run answers when each page it was asked for loads."""
    results: list[dict[str, Any]] = []
    for size in asked["viewports"]:
        viewport = f"{size['width']}x{size['height']}"
        picture = _make_png(size["width"], size["height"])
        for target in asked["targets"]:
            shot = out / f"{target['slug']}-{viewport}.png"
            shot.write_bytes(picture)
            results.append(
                {
                    "route": target["route"],
                    "requested_url": target["url"],
                    "final_url": target["url"],
                    "status_code": 200,
                    "viewport": viewport,
                    "ok": True,
                    "screenshots": [
                        {"kind": "fold", "viewport": viewport, "path": str(shot)}
                    ],
                }
            )
    return 0, json.dumps({"results": results}), ""


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two repositories with screens, `admin` first, where proof of screens is required."""
    for name in ("HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    ws = tmp_path / "box"
    _pages(ws / "admin", ["/other"])
    (ws / ".harness.toml").write_text("[ui]\nrequire_visual_proof = true\n")

    def ready(*_given: Any, **_named: Any) -> dict[str, Any]:
        found = dict.fromkeys(("playwright_module", "chrome_executable", "node"), "")
        return {**found, "ready": True}

    monkeypatch.setattr(ui_proof, "probe_browser_runtime", ready)
    monkeypatch.setattr(ui_proof, "_run_capture", _a_browser_that_shows_every_page)
    monkeypatch.chdir(ws)
    return ws


def _gate(ws: Path, changed: list[str], ref: str = "") -> dict[str, Any]:
    """The gate about these files of `web`, as they lie there or as they are at `ref`."""
    tree = (
        _git(ws / "web", "rev-parse", f"{ref}^{{tree}}")
        if ref
        else receipts.compute_tree_fingerprint(ws, changed).repo_trees["web"]
    )
    return ui_proof.evaluate_visual_gate(
        paths.resolve(),
        ws,
        repo_key="web",
        tree_sha=tree,
        changed_files=changed,
        ref=ref,
    )


def _with_a_page(command: str) -> list[str]:
    """The words of a printed command, with a page for each part to fill in."""
    command = re.sub(r"<a page of [^>]*/\[id\][^>]*>", "/orders/42", command)
    return shlex.split(re.sub(r"<a page of [^>]*>", "/teams/blue/edit", command))


def _capture_as_printed(refused: dict[str, Any]) -> int:
    """Run the one capture this refusal names."""
    assert not refused["ok"]
    lines = [*refused["reasons"], *(i["fix"] for i in refused["visual_issues"])]
    (command,) = {
        named
        for line in lines
        for named in re.findall(r"`(harness ui capture [^`]+)`", line)
    }
    return harness_cli.main(_with_a_page(command)[1:])


@pytest.mark.parametrize(
    "routes",
    [
        ["/one"],
        [f"/page-{n}" for n in range(8)],
        [f"/a page/{n}" for n in range(150)],
        ["/one", "/orders/[id]"],
        ["/orders/[id]", "/teams/[name]/edit"],
    ],
    ids=["one", "eight", "many", "with a part to fill in", "only such"],
)
def test_the_capture_a_gate_prints_gets_through_it(
    box: Path, routes: list[str]
) -> None:
    changed = _pages(box / "web", routes)
    assert _capture_as_printed(_gate(box, changed)) == 0
    passed = _gate(box, changed)
    assert passed["ok"], passed["reasons"]


@pytest.mark.parametrize("landing", [False, True], ids=["before the commit", "landing"])
def test_the_capture_is_for_the_tree_the_gate_asks_about(
    box: Path, landing: bool
) -> None:
    """The change has a file that is no screen, and somebody else's screen lies beside it."""
    changed = [*_pages(box / "web", ["/one"]), "web/server.py"]
    _pages(box / "web", ["/theirs"])
    (box / changed[0]).write_text("export default function Page() { return 1 }\n")
    (box / changed[1]).write_text("served = 1\n")
    ref = ""
    if landing:
        _git(box / "web", "add", "app/one/page.tsx", "server.py")
        _git(box / "web", "commit", "-q", "-m", "the change")
        ref = _git(box / "web", "rev-parse", "HEAD")
    (box / "web/app/theirs/page.tsx").write_text("export default () => 2\n")
    assert _capture_as_printed(_gate(box, changed, ref)) == 0
    passed = _gate(box, changed, ref)
    assert passed["ok"], passed["reasons"]


def test_a_capture_is_recorded_for_the_repository_its_pages_are_in(
    box: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = _pages(box / "web", ["/one"])
    auto = ["ui", "capture", "--url", "http://localhost:3000", "--auto-routes"]

    def bound_to() -> str:
        rec = receipts.latest_visual_receipt(paths.resolve(), box)
        assert rec and rec["ok"]
        return str(rec["repo"])

    (box / changed[0]).write_text("export default function Page() { return 1 }\n")
    assert harness_cli.main(auto) == 0
    assert bound_to() == "web" and _gate(box, changed)["ok"]
    # The files that are given say it as well, also where the routes are typed.
    typed = ["ui", "capture", "--url", "http://localhost:3000", "--routes=/one"]
    assert harness_cli.main([*typed, "--", *changed, "admin/server.py"]) == 0
    assert bound_to() == "web"
    # Changed screens in both: nothing is captured until one is named.
    (box / "admin/app/other/page.tsx").write_text("export default () => 1\n")
    capsys.readouterr()
    assert harness_cli.main(auto) == 1
    assert (
        "error code=ui_files_in_several_repositories count=2"
        " hint=one_capture_for_each_with_--repo\n"
    ) in capsys.readouterr().err
    for name in ("admin", "web"):
        assert harness_cli.main([*auto, "--repo", name]) == 0
        assert bound_to() == name


@pytest.mark.usefixtures("review_catalog")
def test_a_brief_asks_for_one_capture_in_each_repository(tmp_path: Path) -> None:
    ws = tmp_path / "box"
    changed = _pages(ws / "admin", ["/teams/[name]", "/teams"])
    changed += _pages(ws / "web", [f"/page-{n}" for n in range(8)])
    packet = consult.build_consult_packet(
        _cfg(tmp_path),
        ws,
        radar.Actor("author", "codex", True),
        raw_paths=changed,
        author_provider="codex",
        author_model="gpt-test",
    )
    (line,) = [
        line for line in packet["brief"].splitlines() if "MISSING VISUAL PROOF" in line
    ]
    pages = ",".join(f"/page-{n}" for n in range(8))
    files = shlex.join(sorted(changed))
    assert (
        "Ask the author to run `harness ui capture --repo=admin '--url=<base-url>'"
        f" '--routes=/teams,<a page of /teams/[name]>' -- {files}` and `harness ui"
        f" capture --repo=web '--url=<base-url>' --routes={pages} -- {files}` before"
        " sign-off."
    ) in line
    # The sentence is short all the same.
    assert "(/page-0, /page-1, /page-2, /page-3, /page-4, /page-5 and 3 more)" in line


def test_a_capture_of_very_many_pages_is_still_a_command_a_shell_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [
        {"repo": "web", "route": f"/{'section' * 6}/{n}", "dynamic": False}
        for n in range(5_000)
    ]

    def runs() -> int:
        """The exit status of a real program that is started with these words."""
        typed = ui_proof.capture_command(pages, "http://localhost:3000", ["web/a.tsx"])
        assert typed.count("/section") == len(pages)
        assert typed.startswith("harness ")
        return subprocess.run(
            ["bash"],
            input=typed.replace("harness", "/bin/true", 1),
            text=True,
            capture_output=True,
            timeout=30,
        ).returncode

    assert runs() == 0
    if sys.platform == "linux":
        # In one word they are more than a program is handed.
        monkeypatch.setattr(ui_proof, "_ROUTES_IN_A_WORD", len(pages))
        assert runs() == 126


@pytest.mark.usefixtures("review_catalog")
def test_every_command_a_line_about_screens_names_works(
    box: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    printed_lines: Callable[[str], dict[str, re.Pattern[str]]],
) -> None:
    """Each line about screens, produced and then followed, in a folder of two repositories."""
    monkeypatch.setenv("T3CODE_THREAD_ID", "author")
    monkeypatch.setenv("CODEX_SESSION_ID", "a-session")
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gpt-test-1")
    followed: list[str] = []

    def follow(line: str, **filled: str) -> str:
        """Run every command of a line in order. What the last one printed."""
        said = ""
        for command in re.findall(r"`(harness [^`]+)`", line) or [line]:
            for name, value in filled.items():
                command = command.replace(f"<{name}>", value)
            typed = _with_a_page(command)
            assert typed[0] == "harness" and not re.search("<[^>]+>", command), line
            capsys.readouterr()
            assert harness_cli.main(typed[1:]) == 0, (command, capsys.readouterr())
            said = capsys.readouterr().out
        followed.append(line)
        return said

    def asked(*typed: str) -> str:
        capsys.readouterr()
        assert harness_cli.main(["ui", "status", *typed]) == 0
        return capsys.readouterr().out

    def shown() -> dict[str, Any]:
        found = receipts.latest_visual_receipt(paths.resolve(), box, repo="web")
        assert found and found["ok"]
        return found

    def sent_for_review() -> str:
        """The capture the newest assignment of a reviewer is for."""
        with receipts.open_db(paths.resolve(), box) as db:
            row = db.execute(
                "SELECT kind, receipt_id FROM review_dispatches ORDER BY rowid DESC"
            ).fetchone()
        assert row["kind"] == "visual"
        return str(row["receipt_id"])

    # Nothing is recorded: how to capture, for the repository that was asked about.
    _pages(box / "web", ["/one", "/orders/[id]"])
    (box / "admin/app/other/page.tsx").write_text("export default () => 1\n")
    said = follow(asked("--repo", "admin"), **{"base-url": "http://localhost:3000"})
    assert "Visual Receipt" in said and "(admin @" in said
    flow = box.parent / "flow.json"
    flow.write_text("{}")
    walked: list[dict[str, Any]] = []

    def walks(*_given: Any, **named: Any) -> dict[str, Any]:
        walked.append(named)
        return {"ok": True, "receipt": None}

    with monkeypatch.context() as patch:
        patch.setattr(ui_proof, "capture_walkthrough_proof", walks)
        line = asked("--walkthrough", "--repo", "web", "--work", "LOCAL-1")
        follow(line, url="http://localhost:3000", **{"flow.json": str(flow)})
    assert [(w["repo_filter"], w["work_id"]) for w in walked] == [("web", "LOCAL-1")]

    # A changed page that goes by a query parameter, and no capture of it.
    trap = "export default () => (searchParams.get('view') === 'new' ? 1 : 2)\n"
    page = "web/app/one/page.tsx"
    (box / page).write_text(trap)
    refused = _gate(box, [page])
    first, last = refused["visual_issues"]
    assert "harness" not in first["fix"] and first["command"] == last["command"]
    follow(last["fix"])
    assert sent_for_review() == shown()["visual_id"]
    follow(first["command"])
    assert _gate(box, [page])["ok"]
    # The author's own provider passes it: another one is recommended.
    seen = shown()
    receipts.record_visual_review(
        paths.resolve(),
        box,
        visual_id=seen["visual_id"],
        verdict="pass",
        reviewer_provider="codex",
        author_provider="codex",
    )
    (line,) = [w for w in _gate(box, [page])["warnings"] if "same provider" in w]
    assert f"--visual -- {page}`" in line
    follow(line)
    assert sent_for_review() == shown()["visual_id"] != seen["visual_id"]

    # The same in a part that no page shows: which pages it is on.
    part = "web/lib/part.tsx"
    (box / "web/lib").mkdir()
    (box / part).write_text(trap.replace("default ", "const part = "))
    (alone,) = _gate(box, [part])["visual_issues"]
    assert "No affected page routes detected." in follow(alone["command"])

    # A page with a part to fill in was rejected: the capture the reviewer saw.
    order = "web/app/orders/[id]/page.tsx"
    (box / order).write_text("export default () => 2\n")
    refused = _gate(box, [order])
    assert _capture_as_printed(refused) == 0
    seen = shown()
    receipts.record_visual_review(
        paths.resolve(),
        box,
        visual_id=seen["visual_id"],
        verdict="fail",
        reviewer_provider="claudeAgent",
        summary="The total is cut off",
    )
    (box / ".harness.toml").write_text("[ui]\n")
    (rejected,) = _gate(box, [order])["visual_issues"]
    said = follow(rejected["command"])
    assert "The total is cut off" in rejected["message"]
    assert seen["visual_id"] in said and "fail (claudeAgent" in said

    # A line that names a command and that nobody followed here is not known to work.
    unread = [
        at
        for at, pattern in printed_lines("screens").items()
        if not any(pattern.search(line) for line in followed)
    ]
    assert unread == []
