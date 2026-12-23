"""Comprehensive V3.3 verification suite covering all 16 Astra readiness invariants.

Proves:
1. Verification integrity & anti-self-certification (provider-family separation, Copilot Fusion /
   multi-model router advisory boundary, same-thread & fake-run-id rejection, dispatch replay).
2. Versioned acceptance contracts, anti-weakening guard, generation invalidation, non-manual
   proof_class enforcement, newer-failure invalidation, and expiring/revocable waivers.
3. Receipt finalization state machine, dynamic-only UI gate, descriptor-relative TOCTOU checks.
4. Real sandboxed host Chrome E2E live walkthrough (calibrated RED for wrong deployment SHA,
   broken Decimal math on HTTP 200, unit mismatch, failed reload persistence, permission leak;
   calibrated GREEN + tamper check + unbiased evaluator consult + independent approval -> certified Done).
5. Shared completion gate across done/land/submit/land_branch, cross-thread isolation,
   remote-sync non-auto-done, unverified_close semantics, and post-cherry-pick tree detection.
6. Scale proofs: constant SQL statements at 1 vs 1,000 locks/migrations & contract criteria,
   bounded sync_work ops budget, O(1) indexed route caller matching, single-pass Context Pack
   with blob-SHA symbol cache invalidation, leak-screened handoff, pointer-only recovery brief,
   userinfo URL rejection, and trusted system Playwright preference.
"""

from __future__ import annotations

import dataclasses
import hashlib
import http.server
import json
import os
import sqlite3
import struct
import subprocess
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    colophon_tickets,
    consult,
    context_pack,
    land,
    leak,
    locks,
    paths,
    radar,
    receipts,
    routes,
    telemetry,
    ui_proof,
    verify,
    work,
)
from harness_core.errors import HarnessError


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return paths.resolve(
        env={
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
        }
    )


def _offline_whoami(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
    _ = binary
    return colophon_tickets.ColophonStatus(
        available=False, authenticated=False, tickets_enabled=False, reason="offline"
    )


def _online_whoami(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
    _ = binary
    return colophon_tickets.ColophonStatus(
        available=True,
        authenticated=True,
        tickets_enabled=True,
        workspace_id="ws-1",
        workspace_subdomain="ws-1",
        scopes=("tickets", "projects"),
    )


def _demo_projects(*, binary: str | None = None) -> list[dict[str, str]]:
    _ = binary
    return [{"key": "DEMO", "name": "Demo"}]


def _make_valid_png(width: int = 1280, height: int = 720) -> bytes:
    """Create a minimal valid RFC-2083 RGB PNG matching `(width, height)`."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + b"\x20\x40\x60" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=1))
        + _chunk(b"IEND", b"")
    )


def _tested_run(
    monkeypatch: pytest.MonkeyPatch,
    cfg: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    **row: Any,
) -> dict[str, Any]:
    """A passing tested run written by hand, which counts as one that was made.

    What a run read, and whether that is the tree it names, is the proof matcher's
    subject and has tests of its own. Here its answer for this one run is given.
    """
    saved = receipts.save_receipt(cfg, ws, actor, **row)
    matcher = verify.proof_refusals

    def answers(where: Path, asks: Any) -> dict[tuple[str, bool], str]:
        given = [
            (run["receipt_id"], need)
            for run, need in asks
            if run["receipt_id"] == saved["receipt_id"]
        ]
        others = [ask for ask in asks if ask[0]["receipt_id"] != saved["receipt_id"]]
        return {
            **(matcher(where, others) if others else {}),
            **dict.fromkeys(given, ""),
        }

    monkeypatch.setattr(verify, "proof_refusals", answers)
    return saved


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
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


def _make_demo_app_repo(ws: Path) -> None:
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"demo-web"}\n', encoding="utf-8")
    (ws / "src" / "app" / "dashboard").mkdir(parents=True)
    (ws / "src" / "app" / "dashboard" / "page.tsx").write_text(
        "export default function DashboardPage() { return <main>Dashboard</main>; }\n",
        encoding="utf-8",
    )
    (ws / "api").mkdir(parents=True)
    (ws / "api" / "summary.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/api/v1')\n"
        "@router.get('/summary')\n"
        "def get_summary() -> dict[str, int]:\n"
        "    return {'total': 10}\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init demo app")


class _WalkthroughTestState:
    def __init__(self) -> None:
        self.saved_note: str = "initial"
        self.revision = ""


def _make_walkthrough_handler(
    state: _WalkthroughTestState,
) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, code: int, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            parsed: dict[str, Any] = {}
            try:
                raw_obj: Any = json.loads(body) if body else {}
                if isinstance(raw_obj, dict):
                    parsed = {str(k): v for k, v in raw_obj.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            except ValueError:
                parsed = {}
            if self.path == "/api/save-good":
                state.saved_note = str(parsed.get("note", "persisted"))
                self._send_json(200, {"ok": True, "note": state.saved_note})
                return
            if self.path == "/api/save-ephemeral":
                # Deliberately forgets state so reload resets!
                self._send_json(200, {"ok": True, "note": str(parsed.get("note", ""))})
                return
            if self.path == "/api/admin-action-denied":
                self._send_json(403, {"error": "forbidden"})
                return
            if self.path == "/api/admin-action-leak":
                # Buggy endpoint returning HTTP 200 to unauthorized role!
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "not_found"})

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/version":
                self._send_json(
                    200,
                    {
                        "frontend_sha": state.revision,
                        "backend_sha": state.revision,
                        "deployment_id": "qa-run-42",
                    },
                )
                return
            if self.path == "/api/summary-bad":
                # HTTP 200 with impossible math: 72730 + 65253 != 72737!
                self._send_json(
                    200,
                    {
                        "total": 72737,
                        "tracked": 72730,
                        "exceptions": 65253,
                        "unit": "accounts",
                    },
                )
                return
            if self.path == "/api/summary-unit-mismatch":
                # Numerically adds up (60 + 40 = 100), but WRONG unit!
                self._send_json(
                    200,
                    {
                        "total": 100,
                        "tracked": 60,
                        "exceptions": 40,
                        "unit": "expected_bills",
                    },
                )
                return
            if self.path == "/api/summary-good":
                self._send_json(
                    200,
                    {
                        "total": "72737.00",
                        "tracked": "65253.00",
                        "exceptions": "7484.00",
                        "unit": "accounts",
                        "note": state.saved_note,
                    },
                )
                return
            if self.path == "/api/state":
                self._send_json(200, {"note": state.saved_note})
                return
            if self.path == "/dashboard-bad":
                self._send_html(
                    200,
                    """<!doctype html><html><body>
                    <div class="legacy-toolbar">Old Clutter</div>
                    <h1>Broken Dashboard</h1>
                    <script>fetch('/api/summary-bad');</script>
                    </body></html>""",
                )
                return
            if self.path == "/dashboard-unit-mismatch":
                self._send_html(
                    200,
                    """<!doctype html><html><body>
                    <div data-testid="summary-ready">Ready</div>
                    <script>fetch('/api/summary-unit-mismatch');</script>
                    </body></html>""",
                )
                return
            if self.path == "/dashboard-no-persist":
                self._send_html(
                    200,
                    """<!doctype html><html><body>
                    <div id="status">initial</div>
                    <button id="save-btn" onclick="
                      fetch('/api/save-ephemeral', {method:'POST', body: JSON.stringify({note:'updated'})})
                        .then(() => { document.getElementById('status').textContent = 'updated'; });
                    ">Save</button>
                    <script>fetch('/api/state');</script>
                    </body></html>""",
                )
                return
            if self.path == "/dashboard-perm-leak":
                self._send_html(
                    200,
                    """<!doctype html><html><body>
                    <button id="admin-btn" onclick="fetch('/api/admin-action-leak', {method:'POST'})">Admin</button>
                    </body></html>""",
                )
                return
            if self.path == "/dashboard-good":
                self._send_html(
                    200,
                    """<!doctype html><html><body>
                    <main>
                      <h1>Account Summary</h1>
                      <div data-testid="summary-ready">Summary Ready</div>
                      <div id="note-val"></div>
                      <button id="save-btn" onclick="
                        fetch('/api/save-good', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({note:'saved-v1'})})
                          .then(() => fetch('/api/summary-good'))
                          .then(r => r.json())
                          .then(d => {
                            const el = document.getElementById('note-val');
                            el.textContent = d.note;
                            el.setAttribute('data-saved', '1');
                          });
                      ">Save</button>
                      <button id="admin-btn" onclick="fetch('/api/admin-action-denied', {method:'POST'})">Admin</button>
                    </main>
                    <script>
                      fetch('/api/summary-good').then(r => r.json()).then(d => {
                        document.getElementById('note-val').textContent = d.note;
                      });
                    </script>
                    </body></html>""",
                )
                return
            self._send_html(404, "<h1>Not Found</h1>")

    return _Handler


def test_provider_family_independence_and_anti_self_certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checklist #1, #2, #3 + Copilot Fusion / multi-model router / same-thread-run-id guards."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "proj"
    _make_demo_app_repo(ws)

    # 1. Model-family separation: unknown, unlisted, aliases, and Copilot Fusion are NEVER verified cross-provider!
    # A host of two vendors proves a family only with a recognised model.
    assert receipts.is_cross_provider_pair("antigravity", "codex") is False
    assert (
        receipts.is_cross_provider_pair(
            "antigravity", "codex", author_model="gemini-test-1"
        )
        is True
    )
    assert receipts.is_cross_provider_pair("codex", "claudeAgent") is True
    assert receipts.is_cross_provider_pair("unknown", "codex") is False
    assert receipts.is_cross_provider_pair("codex", "unknown") is False
    assert receipts.is_cross_provider_pair("claude", "claudeAgent") is False
    assert receipts.is_cross_provider_pair("openai", "codex") is False
    assert receipts.is_cross_provider_pair("gemini", "antigravity") is False
    assert receipts.is_cross_provider_pair("codex", "unlisted-custom-provider") is False
    assert (
        receipts.is_cross_provider_pair("codex", "acpRegistry_github_copilot") is False
    )
    assert (
        receipts.is_cross_provider_pair("acpRegistry_github_copilot", "codex") is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "codex", "acpRegistry_github_copilot", reviewer_model="default"
        )
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "codex", "acpRegistry_github_copilot", reviewer_model="copilot-fusion-max"
        )
        is False
    )
    # Trusted run provenance with overlapping family still fails; strictly disjoint families pass!
    assert (
        receipts.is_cross_provider_pair(
            "codex",
            "acpRegistry_github_copilot",
            reviewer_families=["openai", "anthropic"],
        )
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "codex",
            "acpRegistry_github_copilot",
            reviewer_families=["anthropic"],
        )
        is True
    )

    # 2. Same-thread + arbitrary manual reviewer_run_id MUST NOT pass independence!
    assert (
        receipts.is_independent_reviewer_actor(
            author_provider="antigravity",
            author_model="gemini-test-1",
            reviewer_provider="codex",
            author_thread="t-same",
            reviewer_thread="t-same",
            reviewer_run_id="fake-run-999",
        )
        is False
    )
    assert (
        receipts.is_independent_reviewer_actor(
            author_provider="antigravity",
            author_model="gemini-test-1",
            reviewer_provider="codex",
            author_thread="t-author",
            reviewer_thread="",
            reviewer_run_id="fake-run-999",
        )
        is False
    )
    assert (
        receipts.is_independent_reviewer_actor(
            author_provider="antigravity",
            author_model="gemini-test-1",
            reviewer_provider="codex",
            author_thread="t-author",
            reviewer_thread="t-eval",
            caller_thread="t-author",
        )
        is False
    )
    assert (
        receipts.is_independent_reviewer_actor(
            author_provider="antigravity",
            author_model="gemini-test-1",
            reviewer_provider="codex",
            author_thread="t-author",
            reviewer_thread="t-eval",
            caller_thread="t-eval",
        )
        is True
    )

    # 3. Reject an unknown author and prefer a verified independent family.
    (ws / ".harness.toml").write_text(
        """
[review]
cross_provider_review = true

[[review.allowed_models]]
provider = "acpRegistry_github_copilot"
providerInstanceId = "acpRegistry_github_copilot"
model = "default"

[[review.allowed_models]]
provider = "codex"
providerInstanceId = "codex"
model = "gpt-5.4"
""",
        encoding="utf-8",
    )
    with pytest.raises(HarnessError, match="consult_unknown_author"):
        consult.pick_reviewer_target(ws, author_provider="unknown", env={})

    picked = consult.pick_reviewer_target(
        ws, author_provider="antigravity", author_model="gemini-test-1", env={}
    )
    assert picked["reviewer_provider"] == "codex"
    assert picked["cross_provider"] is True
    # Without a model the two-vendor author has no family: the same pick is advice only.
    unnamed = consult.pick_reviewer_target(ws, author_provider="antigravity", env={})
    assert unnamed["reviewer_provider"] == "codex"
    assert unnamed["cross_provider"] is False and unnamed["warning"]

    # 4. submit_work MUST loudly reject self-recorded --reviewer-provider (self_review_rejected)!
    actor = radar.Actor("t-writer-1", "antigravity", True)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-1")
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)
    w = work.start_work(
        cfg, ws, actor, title="Test no self-certify", offline=True, now=1000
    )
    # Introduce an AST sensor failure so land_check fails!
    (ws / "api" / "summary.py").write_text(
        "def bad():\n    try:\n        return 1\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    with pytest.raises(HarnessError) as exc_sr:
        work.submit_work(
            cfg,
            ws,
            actor,
            work_id=w["item"]["id"],
            raw_paths=["api/summary.py"],
            reviewer_provider="codex",
            reviewer_model="gpt-5.4",
            publish_comment=False,
            now=1005,
        )
    assert exc_sr.value.code == "self_review_rejected"
    sub_res = work.submit_work(
        cfg,
        ws,
        actor,
        work_id=w["item"]["id"],
        raw_paths=["api/summary.py"],
        publish_comment=False,
        now=1006,
    )
    assert sub_res["ok"] is False
    fp = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    assert (
        receipts.latest_review_receipt(cfg, ws, repo=fp.repo, tree_sha=fp.tree_sha)
        is None
    )


def test_versioned_acceptance_contract_anti_weakening_waivers_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checklist #4, #5, #6, #8: versioned contract, anti-weakening, generation invalidation, non-manual enforcement, waivers."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "contract_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)
    writer = radar.Actor("t-writer-c", "antigravity", True)
    w = work.start_work(
        cfg, ws, writer, title="Bill summary alignment", offline=True, now=2000
    )
    wid = w["item"]["id"]

    # Empty contract blocked when require_proof=True.
    dec_empty = work.evaluate_completion_decision(
        cfg, ws, writer, work_id=wid, require_proof=True, now=2001
    )
    assert dec_empty["ok"] is False
    assert any("empty_acceptance_inventory" in r.lower() for r in dec_empty["reasons"])

    # Trivial criterion (<5 chars) rejected.
    with pytest.raises(HarnessError) as exc_triv:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid,
            criteria=[{"text": "ok", "proof_class": "test"}],
            now=2002,
        )
    assert exc_triv.value.code == "trivial_acceptance_criterion"

    # Optional-only inventory cannot pass protected completion.
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid,
        criteria=[
            {
                "code": "AC-1",
                "text": "Nice to have tweak",
                "proof_class": "manual",
                "required": False,
            }
        ],
        now=2003,
    )
    dec_opt = work.evaluate_completion_decision(
        cfg, ws, writer, work_id=wid, require_proof=True, now=2004
    )
    assert dec_opt["ok"] is False
    assert any("empty_acceptance_inventory" in r.lower() for r in dec_opt["reasons"])

    # Define real v2 contract with walkthrough + test + manual required criteria.
    c2 = work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid,
        replace=True,
        approved_by="owner-ahrar",
        criteria=[
            {
                "code": "AC-1",
                "text": "Live dashboard totals partition cleanly",
                "proof_class": "walkthrough",
                "required": True,
            },
            {
                "code": "AC-2",
                "text": "Unit test suite passes with executed tests",
                "proof_class": "test",
                "required": True,
            },
            {
                "code": "AC-3",
                "text": "Owner reviewed copy wording",
                "proof_class": "manual",
                "required": True,
            },
        ],
        now=2005,
    )
    assert c2["generation"] == 2

    # Anti-weakening: author cannot drop AC-1 or downgrade walkthrough -> manual without distinct approver!
    with pytest.raises(HarnessError) as exc_drop:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid,
            replace=True,
            criteria=[
                {
                    "code": "AC-2",
                    "text": "Only tests",
                    "proof_class": "test",
                    "required": True,
                }
            ],
            now=2006,
        )
    assert exc_drop.value.code == "contract_weakening_rejected"

    with pytest.raises(HarnessError) as exc_down:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Live dashboard totals partition cleanly",
                    "proof_class": "manual",
                    "required": True,
                }
            ],
            now=2007,
        )
    assert exc_down.value.code == "contract_weakening_rejected"

    # Manual evidence strictly rejected for walkthrough & test proof classes!
    with pytest.raises(HarnessError) as exc_man:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="manual",
            ok=True,
            now=2008,
        )
    assert exc_man.value.code == "evidence_kind_insufficient"

    with pytest.raises(HarnessError) as exc_man2:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid,
            criterion_codes=["AC-2"],
            evidence_kind="manual",
            ok=True,
            now=2008,
        )
    assert exc_man2.value.code == "evidence_kind_insufficient"

    # Save a real verification receipt with an executed pytest step so AC-2 can be proved.
    fp = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    rcpt = _tested_run(
        monkeypatch,
        cfg,
        ws,
        writer,
        fingerprint=fp,
        targets=["api/summary.py"],
        run_tests=True,
        ok=True,
        sensor_findings=[],
        steps=[{"name": "pytest", "ok": True, "duration_ms": 12.0}],
        duration_ms=15.0,
        now=2009,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid,
        criterion_codes=["AC-2"],
        evidence_kind="receipt",
        evidence_ref=rcpt["receipt_id"],
        candidate_sha=fp.tree_sha,
        ok=True,
        now=2010,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid,
        criterion_codes=["AC-3"],
        evidence_kind="manual",
        candidate_sha=fp.tree_sha,
        ok=True,
        note="Reviewed by owner",
        now=2010,
    )

    # Self-waiver rejected even if author types a different string in approved_by!
    for spoofed in (writer.thread_id, "lead-thread-99"):
        with pytest.raises(HarnessError) as exc_sw:
            work.grant_waiver(
                cfg,
                ws,
                writer,
                work_id=wid,
                criterion_code="AC-1",
                approved_by=spoofed,
                reason="Skip it",
                now=2011,
            )
        assert exc_sw.value.code == "self_waiver_rejected"

    # Distinct runtime approver thread satisfies AC-1 until expiry/revocation,
    # and NEVER marks the work certified_eligible!
    approver = radar.Actor("lead-thread-99", "claudeAgent", True)
    waiv = work.grant_waiver(
        cfg,
        ws,
        approver,
        work_id=wid,
        criterion_code="AC-1",
        reason="Deferred to QA pass",
        ttl_seconds=120,
        allow_cross_thread=True,
        now=2012,
    )
    dec_waived = work.evaluate_completion_decision(
        cfg,
        ws,
        writer,
        work_id=wid,
        subject=work.CloseSubject(fp.repo, fp.tree_sha, fp.repo_trees),
        require_proof=True,
        now=2020,
    )
    assert dec_waived["ok"] is True
    assert dec_waived["certified_eligible"] is False
    assert any(
        w.get("waiver_id") == waiv["waiver_id"] for w in dec_waived["waivers_used"]
    )

    # Expired waiver re-blocks!
    dec_exp = work.evaluate_completion_decision(
        cfg,
        ws,
        writer,
        work_id=wid,
        subject=work.CloseSubject(fp.repo, fp.tree_sha, fp.repo_trees),
        require_proof=True,
        now=2200,
    )
    assert dec_exp["ok"] is False

    # Revoking waiver re-blocks even before expiry!
    work.revoke_waiver(cfg, ws, waiv["waiver_id"], now=2025)
    dec_rev = work.evaluate_completion_decision(
        cfg,
        ws,
        writer,
        work_id=wid,
        subject=work.CloseSubject(fp.repo, fp.tree_sha, fp.repo_trees),
        require_proof=True,
        now=2030,
    )
    assert dec_rev["ok"] is False

    # Newer FAILED proof attempt invalidates earlier passing attempt on AC-2!
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid,
        criterion_codes=["AC-2"],
        evidence_kind="receipt",
        evidence_ref=rcpt["receipt_id"],
        candidate_sha=fp.tree_sha,
        ok=False,
        note="regression failed",
        now=2035,
    )
    spec_after_fail = work.get_contract_spec(cfg, ws, writer, work_id=wid, now=2036)
    ac2_row = next(c for c in spec_after_fail["criteria"] if c["code"] == "AC-2")
    assert ac2_row["derived_status"] == "failed"

    # Advancing contract generation v2 -> v3 invalidates earlier-generation passing AC-3!
    c3 = work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid,
        approved_by="owner-ahrar",
        criteria=[
            {
                "code": "AC-4",
                "text": "Additional audit check passed",
                "proof_class": "manual",
                "required": True,
            }
        ],
        now=2040,
    )
    assert c3["generation"] == 3
    spec_v3 = work.get_contract_spec(cfg, ws, writer, work_id=wid, now=2041)
    ac3_v3 = next(c for c in spec_v3["criteria"] if c["code"] == "AC-3")
    assert ac3_v3["derived_status"] == "pending"


def test_receipt_finalization_state_machine_dynamic_ui_and_descriptor_toctou(
    tmp_path: Path,
) -> None:
    """Checklist #6, #10, #15: state-machine immutability, dynamic-only UI gate, descriptor-relative TOCTOU checks."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "dyn_ui"
    _init_repo(ws, "main")
    (ws / "package.json").write_text('{"name":"dyn-web"}\n', encoding="utf-8")
    (ws / "src" / "app" / "items" / "[id]").mkdir(parents=True)
    (ws / "src" / "app" / "items" / "[id]" / "page.tsx").write_text(
        "export default function ItemDetail() { return <section>Item</section>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init dynamic page")

    actor = radar.Actor("t-dyn-1", "antigravity", True)
    fp = receipts.compute_tree_fingerprint(ws, ["src/app/items/[id]/page.tsx"])

    # Dynamic-only UI change MUST block when require_visual=True!
    vg = ui_proof.evaluate_visual_gate(
        cfg,
        ws,
        repo_key=fp.repo,
        tree_sha=fp.tree_sha,
        changed_files=["src/app/items/[id]/page.tsx"],
        require_visual=True,
    )
    assert vg["ok"] is False
    assert any("dynamic-only ui route" in r.lower() for r in vg["reasons"])

    # Visual receipt state machine: once finalized to 'failed', cannot be re-finalized back to 'pending'!
    v_start = receipts.save_visual_receipt(
        cfg,
        ws,
        actor,
        fingerprint=fp,
        base_url="http://127.0.0.1:3000",
        routes=["/items/1"],
        captures=[],
        ok=False,
        state="started",
        now=3000,
    )
    receipts.finalize_visual_receipt(
        cfg,
        ws,
        visual_id=v_start["visual_id"],
        captures=[],
        ok=False,
        now=3001,
    )
    with pytest.raises(HarnessError) as exc_vf:
        receipts.finalize_visual_receipt(
            cfg,
            ws,
            visual_id=v_start["visual_id"],
            captures=[],
            ok=True,
            now=3002,
        )
    assert exc_vf.value.code == "visual_receipt_already_finalized"

    # Walkthrough receipt state machine: once finalized, cannot be re-finalized!
    w_start = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        actor,
        fingerprint=fp,
        base_url="http://127.0.0.1:3000",
        routes=["/items/1"],
        now=3010,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=w_start["walkthrough_id"],
        steps=[],
        observations=[],
        assertions=[],
        ok=False,
        now=3011,
    )
    with pytest.raises(HarnessError) as exc_wf:
        receipts.finalize_walkthrough_receipt(
            cfg,
            ws,
            walkthrough_id=w_start["walkthrough_id"],
            steps=[],
            observations=[],
            assertions=[],
            ok=True,
            now=3012,
        )
    assert exc_wf.value.code == "walkthrough_receipt_already_finalized"

    # Descriptor-relative TOCTOU checks: symlink and hard-link artifacts rejected!
    art_dir = tmp_path / "arts"
    art_dir.mkdir()
    real_f = art_dir / "real.bin"
    payload = b"trusted-evidence-bytes"
    real_f.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    ok_reg, _, _ = receipts.verify_file_descriptor_safe(str(real_f), digest)
    assert ok_reg is True

    sym_f = art_dir / "sym.bin"
    sym_f.symlink_to(real_f)
    ok_sym, err_sym, _ = receipts.verify_file_descriptor_safe(str(sym_f), digest)
    assert ok_sym is False and "symlink" in err_sym.lower()

    hard_f = art_dir / "hard.bin"
    os.link(real_f, hard_f)
    ok_hard, err_hard, _ = receipts.verify_file_descriptor_safe(str(hard_f), digest)
    assert ok_hard is False and "hard-link" in err_hard.lower()


@pytest.mark.usefixtures("review_catalog")
def test_real_sandboxed_chrome_walkthrough_calibrated_red_and_green_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checklist #7, #9, #15: live sandboxed Chrome walkthrough (RED + GREEN) -> unbiased evaluator -> certified Done."""
    runtime = ui_proof.probe_browser_runtime(trusted_only=True)
    if not runtime["ready"]:
        pytest.skip(
            f"Trusted host Chrome/Playwright runtime unavailable: {runtime['reason']}"
        )
    assert runtime["playwright_trusted"] is True

    cfg = _cfg(tmp_path)
    ws = tmp_path / "e2e_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    state = _WalkthroughTestState()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), _make_walkthrough_handler(state)
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    writer = radar.Actor("t-writer-e2e", "antigravity", True)
    # The writer's host serves two vendors: what it saves names the model it ran.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gemini-test-1")
    try:
        (ws / ".harness.toml").write_text(
            f'[ui]\nbase_url = "{base_url}"\nversion_url = "{base_url}/api/version"\n'
        )
        _git(ws, "add", ".harness.toml")
        _git(ws, "commit", "-qm", "Bind walkthrough to the test app")
        state.revision = _git(ws, "rev-parse", "HEAD")
        # Userinfo URL SSRF guard!
        with pytest.raises(HarnessError) as exc_ui:
            ui_proof.validate_http_url(f"http://admin:secret@127.0.0.1:{port}/")
        assert exc_ui.value.code == "invalid_http_url"

        w = work.start_work(
            cfg,
            ws,
            writer,
            title="Verify billing reconciliation E2E",
            offline=True,
            now=5000,
        )
        wid = w["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid,
            approved_by="owner-ahrar",
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Live QA walkthrough passes partition, DOM, reload persistence, and permission assertions",
                    "proof_class": "walkthrough",
                    "required": True,
                }
            ],
            invariants=[
                {
                    "id": "INV-1",
                    "kind": "partition",
                    "label": "Accounts partition",
                    "unit": "accounts",
                    "total": "summary.total",
                    "parts": ["summary.tracked", "summary.exceptions"],
                }
            ],
            now=5001,
        )

        probe_failure = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            version_url=f"{base_url}/missing-version",
            environment="qa",
            work_id=wid,
            steps_spec=[{"action": "goto", "route": "/dashboard-good"}],
            assertions_spec=[
                {"id": "visible", "kind": "dom_present", "selector": "body"}
            ],
            wait_ms=100,
            now=5002,
        )
        assert not probe_failure["ok"]
        assert any(
            "deployment_probe_failed" in a.get("reason", "")
            for a in probe_failure["receipt"]["assertions"]
        )

        # RED 1: Wrong deployment revision fails loudly!
        red_dep = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            version_url=f"{base_url}/api/version",
            expected_frontend_sha="999999999999",
            environment="qa",
            work_id=wid,
            steps_spec=[{"action": "goto", "route": "/dashboard-good"}],
            observations_spec=[
                {
                    "name": "summary",
                    "url_contains": "/api/summary-good",
                    "fields": {
                        "total": "total",
                        "tracked": "tracked",
                        "exceptions": "exceptions",
                    },
                    "unit_field": "unit",
                }
            ],
            assertions_spec=[
                {
                    "id": "AS-PART",
                    "kind": "partition",
                    "label": "Total = tracked + exceptions",
                    "unit": "accounts",
                    "total": "summary.total",
                    "parts": ["summary.tracked", "summary.exceptions"],
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=5010,
        )
        assert red_dep["ok"] is False
        assert red_dep["deployment_errors"]

        # RED 2: HTTP 200 API with broken math (72730 + 65253 != 72737) AND forbidden legacy DOM FAILS!
        red_math = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            environment="qa",
            work_id=wid,
            steps_spec=[{"action": "goto", "route": "/dashboard-bad"}],
            observations_spec=[
                {
                    "name": "summary",
                    "url_contains": "/api/summary-bad",
                    "fields": {
                        "total": "total",
                        "tracked": "tracked",
                        "exceptions": "exceptions",
                    },
                    "unit_field": "unit",
                }
            ],
            assertions_spec=[
                {
                    "id": "AS-PART",
                    "kind": "partition",
                    "label": "Total = tracked + exceptions",
                    "unit": "accounts",
                    "total": "summary.total",
                    "parts": ["summary.tracked", "summary.exceptions"],
                },
                {
                    "id": "AS-NO-LEGACY",
                    "kind": "dom_absent",
                    "label": "Legacy toolbar removed",
                    "selector": ".legacy-toolbar",
                },
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=5015,
        )
        assert red_math["ok"] is False
        a_map = {a["id"]: a for a in red_math["receipt"]["assertions"]}
        assert a_map["AS-PART"]["ok"] is False
        assert a_map["AS-NO-LEGACY"]["ok"] is False

        # RED 3: Matching numeric sum (60+40=100) with WRONG UNIT ('expected_bills' vs 'accounts') FAILS!
        red_unit = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            environment="qa",
            work_id=wid,
            steps_spec=[{"action": "goto", "route": "/dashboard-unit-mismatch"}],
            observations_spec=[
                {
                    "name": "summary",
                    "url_contains": "/api/summary-unit-mismatch",
                    "fields": {
                        "total": "total",
                        "tracked": "tracked",
                        "exceptions": "exceptions",
                    },
                    "unit_field": "unit",
                }
            ],
            assertions_spec=[
                {
                    "id": "AS-UNIT",
                    "kind": "partition",
                    "label": "Unit-checked accounts partition",
                    "unit": "accounts",
                    "total": "summary.total",
                    "parts": ["summary.tracked", "summary.exceptions"],
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=5020,
        )
        assert red_unit["ok"] is False
        assert "unit mismatch" in red_unit["receipt"]["assertions"][0]["reason"].lower()

        # RED 4: Non-persisting UI mutation across real reload FAILS persisted_after_reload!
        red_reload = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            environment="qa",
            work_id=wid,
            steps_spec=[
                {"action": "goto", "route": "/dashboard-no-persist"},
                {"action": "click", "selector": "#save-btn"},
                {"action": "reload"},
            ],
            observations_spec=[
                {
                    "name": "state",
                    "url_contains": "/api/state",
                    "fields": {"note": "note"},
                }
            ],
            assertions_spec=[
                {
                    "id": "AS-PERSIST",
                    "kind": "persisted_after_reload",
                    "label": "Saved note persists after reload",
                    "field": "state.note",
                    "expected": "updated",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=5025,
        )
        assert red_reload["ok"] is False
        assert red_reload["receipt"]["assertions"][0]["ok"] is False

        # RED 5: Unauthorized action returning HTTP 200 FAILS permission_denied!
        red_perm = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            environment="qa",
            work_id=wid,
            steps_spec=[
                {"action": "goto", "route": "/dashboard-perm-leak"},
                {"action": "click", "selector": "#admin-btn", "expect_denied": True},
            ],
            observations_spec=[
                {
                    "name": "admin_op",
                    "url_contains": "/api/admin-action-leak",
                    "fields": {},
                }
            ],
            assertions_spec=[
                {
                    "id": "AS-DENY",
                    "kind": "permission_denied",
                    "label": "Non-admin action must return 403",
                    "observation": "admin_op",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=5030,
        )
        assert red_perm["ok"] is False
        assert red_perm["receipt"]["assertions"][0]["ok"] is False

        # GREEN: Full live sandboxed walkthrough passes ALL 5 assertions + deployment revision binding!
        green = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base_url,
            version_url=f"{base_url}/api/version",
            expected_frontend_sha=state.revision[:12],
            expected_backend_sha=state.revision[:12],
            expected_deployment_id="qa-run-42",
            effective_role="standard-user",
            environment="qa",
            work_id=wid,
            steps_spec=[
                {"action": "goto", "route": "/dashboard-good"},
                {"action": "click", "selector": "#save-btn"},
                {"action": "wait", "selector": "#note-val[data-saved='1']"},
                {"action": "reload"},
                {"action": "click", "selector": "#admin-btn", "expect_denied": True},
            ],
            observations_spec=[
                {
                    "name": "summary",
                    "url_contains": "/api/summary-good",
                    "fields": {
                        "total": "total",
                        "tracked": "tracked",
                        "exceptions": "exceptions",
                        "note": "note",
                    },
                    "unit_field": "unit",
                },
                {
                    "name": "admin_op",
                    "url_contains": "/api/admin-action-denied",
                    "fields": {},
                },
            ],
            assertions_spec=[
                {
                    "id": "AS-PART",
                    "kind": "partition",
                    "label": "Accounts partition exactly",
                    "unit": "accounts",
                    "total": "summary.total",
                    "parts": ["summary.tracked", "summary.exceptions"],
                },
                {
                    "id": "AS-PRESENT",
                    "kind": "dom_present",
                    "label": "Summary header present",
                    "selector": "[data-testid='summary-ready']",
                },
                {
                    "id": "AS-ABSENT",
                    "kind": "dom_absent",
                    "label": "Legacy toolbar absent",
                    "selector": ".legacy-toolbar",
                },
                {
                    "id": "AS-PERSIST",
                    "kind": "persisted_after_reload",
                    "label": "Saved note persists after reload",
                    "field": "summary.note",
                    "expected": "saved-v1",
                },
                {
                    "id": "AS-DENY",
                    "kind": "permission_denied",
                    "label": "Non-admin action denied (403)",
                    "observation": "admin_op",
                },
            ],
            viewport="1280x720",
            wait_ms=150,
            author_provider="antigravity",
            now=5040,
        )
        assert green["ok"] is True, green
        wt_rec = green["receipt"]
        assert wt_rec["certified_eligible"] is True
        assert wt_rec["deployed_frontend_sha"] == state.revision
        assert wt_rec["deployed_backend_sha"] == state.revision
        assert wt_rec["deployment_id"] == "qa-run-42"
        assert wt_rec["contract_gen"] == 1

        # Tamper 1 byte of step 1 PNG -> disk verification and evaluator pass MUST FAIL!
        shot_path = Path(wt_rec["steps"][0]["screenshots"][0]["path"])
        orig_png = shot_path.read_bytes()
        shot_path.write_bytes(orig_png + b"\x00")
        ok_disk, disk_errs = receipts.verify_walkthrough_artifacts_on_disk(wt_rec)
        assert ok_disk is False and disk_errs
        with pytest.raises(HarnessError) as exc_tamp:
            receipts.record_walkthrough_review(
                cfg,
                ws,
                walkthrough_id=wt_rec["walkthrough_id"],
                verdict="pass",
                reviewer_provider="codex",
                reviewer_thread="t-eval-codex",
                caller_thread="t-eval-codex",
                caller_provider="codex",
                now=5045,
            )
        assert exc_tamp.value.code == "walkthrough_receipt_incomplete"
        shot_path.write_bytes(orig_png)

        # Unbiased Evaluator consult creates dispatch_id and omits celebratory PASS badges!
        eval_pkt = consult.build_consult_packet(
            cfg,
            ws,
            writer,
            mode="evaluate",
            author_provider="antigravity",
            walkthrough_receipt_id=wt_rec["walkthrough_id"],
            work_id=wid,
        )
        assert eval_pkt["ok"] is True
        disp_id = str(eval_pkt["dispatch_id"])
        target_model = str(eval_pkt["dispatch"]["target_model"])
        assert disp_id.startswith("disp-")
        assert "Independent QA Evaluation" in eval_pkt["brief"]
        assert "[PASS]" not in eval_pkt["brief"]

        # Author thread CANNOT self-record passing verdict even with valid dispatch_id + fake run_id!
        with pytest.raises(HarnessError) as exc_self:
            receipts.record_walkthrough_review(
                cfg,
                ws,
                walkthrough_id=wt_rec["walkthrough_id"],
                verdict="pass",
                reviewer_provider="codex",
                reviewer_model=target_model,
                reviewer_thread="t-eval-fake",
                reviewer_run_id="fake-run-1",
                caller_thread=writer.thread_id,
                caller_provider=writer.provider,
                dispatch_id=disp_id,
                now=5048,
            )
        assert exc_self.value.code == "self_review_rejected"

        # Copilot multi-model router CANNOT certify mandatory independence!
        with pytest.raises(HarnessError) as exc_cop:
            receipts.record_walkthrough_review(
                cfg,
                ws,
                walkthrough_id=wt_rec["walkthrough_id"],
                verdict="pass",
                reviewer_provider="acpRegistry_github_copilot",
                reviewer_model="default",
                reviewer_thread="t-copilot-1",
                caller_thread="t-copilot-1",
                caller_provider="acpRegistry_github_copilot",
                dispatch_id=disp_id,
                now=5049,
            )
        assert exc_cop.value.code == "self_review_rejected"

        # Genuine distinct-provider Evaluator (codex in distinct thread) approves against dispatch_id!
        approved = receipts.record_walkthrough_review(
            cfg,
            ws,
            walkthrough_id=wt_rec["walkthrough_id"],
            verdict="pass",
            reviewer_provider="codex",
            reviewer_model=target_model,
            reviewer_thread="t-eval-codex-1",
            reviewer_run_id="run-eval-1",
            caller_thread="t-eval-codex-1",
            caller_provider="codex",
            dispatch_id=disp_id,
            summary="Verified all 4 screenshots, Decimal partition, reload persistence, and 403 denial.",
            now=5050,
        )
        assert approved["review_verdict"] == "pass"
        assert approved["cross_provider"] is True

        # Replaying the same completed dispatch_id fails!
        with pytest.raises(HarnessError) as exc_replay:
            receipts.record_walkthrough_review(
                cfg,
                ws,
                walkthrough_id=wt_rec["walkthrough_id"],
                verdict="pass",
                reviewer_provider="codex",
                reviewer_model=target_model,
                reviewer_thread="t-eval-codex-2",
                caller_thread="t-eval-codex-2",
                caller_provider="codex",
                dispatch_id=disp_id,
                now=5051,
            )
        assert exc_replay.value.code == "review_dispatch_already_used"

        # Link walkthrough proof to AC-1 and certify Done!
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_rec["walkthrough_id"],
            candidate_sha=wt_rec["tree_sha"],
            deployed_frontend_sha=wt_rec["deployed_frontend_sha"],
            deployed_backend_sha=wt_rec["deployed_backend_sha"],
            deployment_id=wt_rec["deployment_id"],
            environment="qa",
            ok=True,
            now=5052,
        )

        # Wrong expected_frontend_sha STILL blocks done_work!
        blocked_dep = work.done_work(
            cfg,
            ws,
            writer,
            work_id=wid,
            require_proof=True,
            require_walkthrough=True,
            require_evaluator=True,
            expected_environment="qa",
            expected_frontend_sha="deadbeef0000",
            now=5055,
        )
        assert blocked_dep["ok"] is False

        done_res = work.evaluate_completion_decision(
            cfg,
            ws,
            writer,
            work_id=wid,
            require_proof=True,
            require_walkthrough=True,
            require_evaluator=True,
            expected_environment="qa",
            expected_frontend_sha=state.revision[:12],
            expected_backend_sha=state.revision[:12],
            expected_deployment_id="qa-run-42",
            now=5060,
        )
        assert done_res["ok"] is True
        assert done_res["certified_eligible"] is True
        assert (
            done_res["evaluator_receipt"]["evaluator_identity_source"]
            == "self_declared"
        )
        assert done_res["deployment_matches"]["frontend"]["match"] == "full"

        # Telemetry aggregates walkthroughs & contracts cleanly!
        stats = telemetry.summarize(cfg, workspace=ws, days=7, now=5065)
        assert stats["walkthroughs"]["captures"] >= 6
        assert stats["walkthroughs"]["captures_passed"] >= 1
        assert "walkthroughs:" in telemetry.format_stats_text(stats)
    finally:
        server.shutdown()
        server.server_close()


def test_completion_consistency_cross_thread_remote_sync_and_land_tree_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checklist #11, #12, #14: cross-thread isolation, zero mutation when blocked, remote non-auto-done, unverified_close, land_branch proof gate + integrated tree check."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "gate_ws"
    _make_demo_app_repo(ws)

    writer_a = radar.Actor("t-writer-a", "antigravity", True)
    writer_b = radar.Actor("t-writer-b", "codex", True)

    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)
    w = work.start_work(
        cfg,
        ws,
        writer_a,
        title="Protected feature",
        raw_files=["api/summary.py"],
        offline=True,
        now=6000,
    )
    wid = w["item"]["id"]
    locks.acquire_lock(cfg, ws, writer_a, "qa-deploy", now=6001)
    work.define_contract(
        cfg,
        ws,
        writer_a,
        work_id=wid,
        criteria=[
            {
                "code": "AC-1",
                "text": "Verified live walkthrough required",
                "proof_class": "walkthrough",
                "required": True,
            }
        ],
        now=6002,
    )

    # Cross-thread hijack rejected by default!
    with pytest.raises(HarnessError) as exc_ct:
        work.done_work(cfg, ws, writer_b, work_id=wid, now=6003)
    assert exc_ct.value.code == "work_item_thread_mismatch"

    # Blocked done_work does NOT release claims or locks and does NOT close item!
    blk = work.done_work(cfg, ws, writer_a, work_id=wid, require_proof=True, now=6004)
    assert blk["ok"] is False
    assert locks.list_locks(cfg, ws, now=6005) != []

    # Remote Colophon sync returning status_category='done' updates ONLY remote_status, NEVER local status='done'!
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.execute(
            "UPDATE work_items SET colophon_key='DEMO-77', colophon_workspace_id='ws-1', synced=1 WHERE id=?",
            (wid,),
        )
    monkeypatch.setattr(colophon_tickets, "whoami", _online_whoami)
    monkeypatch.setattr(colophon_tickets, "list_projects", _demo_projects)

    def _done_list_issues(
        project: str, *, limit: int = 50, binary: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (project, limit, binary)
        return [{"key": "DEMO-77", "status": "Done", "status_category": "done"}]

    monkeypatch.setattr(colophon_tickets, "list_issues", _done_list_issues)
    syn = work.sync_work(cfg, ws, writer_a, project_key="DEMO", now=6006)
    assert syn["refreshed"] == 1
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        row = conn.execute(
            "SELECT status, remote_status FROM work_items WHERE id=?", (wid,)
        ).fetchone()
        assert row is not None
        assert str(row["status"]) == "in_progress"
        assert str(row["remote_status"]) == "Done"

    # Explicit unverified_close sets status='closed_unverified', certified=0 (and requires reason)!
    with pytest.raises(HarnessError) as exc_ur:
        work.done_work(
            cfg,
            ws,
            writer_a,
            work_id=wid,
            unverified_close=True,
            unverified_reason="",
            now=6007,
        )
    assert exc_ur.value.code == "unverified_close_reason_required"

    # Check land_branch enforces require_proof & detects integrated tree change after cherry-pick!
    _git(ws, "checkout", "-q", "-b", "feat/child")
    (ws / "feature.py").write_text("X = 1\n", encoding="utf-8")
    _git(ws, "add", "feature.py")
    _git(ws, "commit", "-q", "-m", "add feature")
    _git(ws, "checkout", "-q", "main")
    (ws / "other.py").write_text("Y = 2\n", encoding="utf-8")
    _git(ws, "add", "other.py")
    _git(ws, "commit", "-q", "-m", "advance main")

    land_blk = land.land_branch(
        cfg,
        ws,
        writer_a,
        "feat/child",
        into_ref="main",
        work_id=wid,
        require_proof=True,
    )
    assert land_blk["ok"] is False
    assert land_blk["verdict"] == "BLOCKED"

    # Landing without proof gate applies cherry-pick and flags tree_changed_on_land=True!
    land_ok = land.land_branch(
        cfg, ws, writer_a, "feat/child", into_ref="main", apply=True
    )
    assert land_ok["applied"] is True
    assert land_ok["tree_changed_on_land"] is True
    assert land_ok["landed_tree_sha"] != ""

    def _noop_comment(key: str, body: str, **kwargs: Any) -> dict[str, Any]:
        _ = (key, body, kwargs)
        return {"ok": True}

    monkeypatch.setattr(colophon_tickets, "comment_issue", _noop_comment)
    uv_done = work.done_work(
        cfg,
        ws,
        writer_a,
        work_id=wid,
        unverified_close=True,
        unverified_reason="Superseded by v2 redesign",
        now=6010,
    )
    assert uv_done["ok"] is True
    assert uv_done["certified"] is False
    assert uv_done["status"] == "closed_unverified"
    assert locks.list_locks(cfg, ws, now=6011) == []


def test_scale_constant_sql_bounded_outbox_fast_routes_and_context_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checklist #13, #14: constant SQL at 1 vs 1,000 locks/migrations & criteria, bounded outbox, fast _RouteIndex, Context Pack cache & handoff leak check."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "scale_ws"
    _make_demo_app_repo(ws)
    actor = radar.Actor("t-scale-1", "antigravity", True)

    # 1. Constant SQL statement count for release_thread_resources_batch at 1 vs 1,000 locks + migrations!
    def _measure_release_sql(n: int) -> int:
        sub_ws = tmp_path / f"rel_{n}"
        _init_repo(sub_ws, "main")
        (sub_ws / "a.py").write_text("A = 1\n", encoding="utf-8")
        _git(sub_ws, "add", ".")
        _git(sub_ws, "commit", "-q", "-m", "init")
        now = 7000
        with locks.open_db(cfg, sub_ws, write=True) as conn:
            assert conn is not None
            conn.executemany(
                "INSERT INTO resource_locks(name, owner_thread, provider, checkout, note, acquired_at, expires_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"lk-{i}",
                        actor.thread_id,
                        "antigravity",
                        "root",
                        "",
                        now,
                        now + 3600,
                    )
                    for i in range(n)
                ],
            )
            conn.executemany(
                "INSERT INTO migration_slots(repo, revision, parent_revision, owner_thread, provider, checkout, slug, base_ref, status, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)",
                [
                    (
                        "r",
                        f"{i:04d}",
                        "0000",
                        actor.thread_id,
                        "antigravity",
                        "root",
                        "s",
                        "main",
                        now,
                        now,
                    )
                    for i in range(n)
                ],
            )
        stmts: list[str] = []
        orig_connect = sqlite3.connect

        def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(stmts.append)
            return c

        monkeypatch.setattr(sqlite3, "connect", _traced_connect)
        res = locks.release_thread_resources_batch(
            cfg, sub_ws, actor.thread_id, now=now + 1
        )
        monkeypatch.setattr(sqlite3, "connect", orig_connect)
        assert res["locks"] == n
        assert res["migrations"] == n
        return len(stmts)

    sql_1 = _measure_release_sql(1)
    sql_1000 = _measure_release_sql(1000)
    assert sql_1 == sql_1000

    # 2. Constant SQL statement count for define_contract at 1 vs 1,000 criteria (json_each batch)!
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    def _measure_contract_sql(n: int) -> int:
        sub_ws = tmp_path / f"ct_{n}"
        _init_repo(sub_ws, "main")
        (sub_ws / "a.py").write_text("A = 1\n", encoding="utf-8")
        _git(sub_ws, "add", ".")
        _git(sub_ws, "commit", "-q", "-m", "init")
        w = work.start_work(
            cfg, sub_ws, actor, title=f"Scale {n}", offline=True, now=7100
        )
        crit = [
            {"code": f"AC-{i}", "text": f"Criterion number {i}", "proof_class": "test"}
            for i in range(1, n + 1)
        ]
        stmts: list[str] = []
        orig_connect = sqlite3.connect

        def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(stmts.append)
            return c

        monkeypatch.setattr(sqlite3, "connect", _traced_connect)
        out = work.define_contract(
            cfg, sub_ws, actor, work_id=w["item"]["id"], criteria=crit, now=7101
        )
        monkeypatch.setattr(sqlite3, "connect", orig_connect)
        assert len(out["criteria"]) == n
        return len(stmts)

    ct_sql_1 = _measure_contract_sql(1)
    ct_sql_1000 = _measure_contract_sql(1000)
    assert ct_sql_1 == ct_sql_1000

    # 3. Bounded outbound outbox budget: sync_work(limit=1) with 50 queued comments sends AT MOST 1!
    w_out = work.start_work(
        cfg, ws, actor, title="Outbox budget", offline=True, now=7200
    )
    wid_out = w_out["item"]["id"]
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        ops = [{"op": "comment", "body": f"note-{i}"} for i in range(50)]
        conn.execute(
            "UPDATE work_items SET colophon_key='DEMO-99', colophon_workspace_id='ws-1', synced=0, pending_sync_json=? WHERE id=?",
            (json.dumps(ops), wid_out),
        )
    sent_comments: list[str] = []
    monkeypatch.setattr(colophon_tickets, "whoami", _online_whoami)
    monkeypatch.setattr(colophon_tickets, "list_projects", _demo_projects)

    def _rec_comment(key: str, body: str, **kwargs: Any) -> dict[str, Any]:
        _ = (key, kwargs)
        sent_comments.append(body)
        return {"ok": True}

    monkeypatch.setattr(colophon_tickets, "comment_issue", _rec_comment)
    syn_b = work.sync_work(cfg, ws, actor, limit=1, refresh_remote=False, now=7205)
    assert len(sent_comments) == 1
    assert syn_b["synced_items"] == 1
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        row_out = conn.execute(
            "SELECT synced, pending_sync_json FROM work_items WHERE id=?",
            (wid_out,),
        ).fetchone()
        assert row_out is not None
        assert int(row_out["synced"]) == 0
        assert len(json.loads(str(row_out["pending_sync_json"]))) == 49

    # 4. test_routes.py counts matcher calls. Only CI enforces the latency budget.
    be_routes: dict[str, set[str]] = {
        f"/api/v1/res{i}/{{id}}/items": {"GET"} for i in range(1000)
    }
    idx = routes._RouteIndex(be_routes)  # pyright: ignore[reportPrivateUsage]
    t0 = time.monotonic()
    hits = 0
    for i in range(1000):
        matched, methods = idx.match(f"/api/v1/res{i}/42/items")
        if matched and "GET" in methods:
            hits += 1
    elapsed = time.monotonic() - t0
    assert hits == 1000
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert elapsed < 1.0

    # 5. Structural Context Pack + blob-SHA cache invalidation + leak-screened handoff + pointer-only brief!
    work.define_contract(
        cfg,
        ws,
        actor,
        work_id=wid_out,
        criteria=[
            {
                "code": "AC-1",
                "text": "Summary endpoint matches UI contract",
                "proof_class": "walkthrough",
                "required": True,
            }
        ],
        now=7210,
    )
    ctx1 = context_pack.build_work_context(
        cfg,
        ws,
        actor,
        raw_targets=["api/summary.py", "src/app/dashboard/page.tsx"],
        work_id=wid_out,
        now=7211,
    )
    assert ctx1["contract"]["generation"] == 1
    assert any(r["path"] == "/api/v1/summary" for r in ctx1["backend_routes"])
    assert "/dashboard" in ctx1["ui"]["default_capture_routes"]
    syms1 = {s["file"]: [x["name"] for x in s["symbols"]] for s in ctx1["symbols"]}
    assert "get_summary" in syms1.get("api/summary.py", [])
    txt1 = context_pack.format_work_context_text(ctx1)
    assert "Structural Work Context" in txt1 and "AC-1" in txt1

    # Dirty edit invalidates blob-SHA symbol cache immediately!
    (ws / "api" / "summary.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/api/v1')\n"
        "@router.get('/summary')\n"
        "def get_summary_v2() -> dict[str, int]:\n"
        "    return {'total': 20}\n",
        encoding="utf-8",
    )
    ctx2 = context_pack.build_work_context(
        cfg, ws, actor, raw_targets=["api/summary.py"], work_id=wid_out, now=7212
    )
    syms2 = {s["file"]: [x["name"] for x in s["symbols"]] for s in ctx2["symbols"]}
    assert "get_summary_v2" in syms2.get("api/summary.py", [])
    assert "get_summary" not in syms2.get("api/summary.py", [])

    # Leak-screened handoff blocks secret patterns cleanly!
    secret_rs = leak.Ruleset.local()
    ho_ok = context_pack.build_work_handoff(
        cfg, ws, actor, work_id=wid_out, ruleset=secret_rs, now=7213
    )
    assert ho_ok["ok"] is True
    assert wid_out in ho_ok["markdown"]

    # Pointer-only brief surfaces active contract even when git tree is clean & quiet_if_clean=True!
    _git(ws, "checkout", "--", "api/summary.py")
    brief, _snap = radar.build_brief(
        cfg, ws, self_thread=actor.thread_id, quiet_if_clean=True, now=7214
    )
    assert "DEMO-99" in brief and "v1" in brief and "harness work context" in brief


def test_v33_cli_work_spec_prove_waive_context_handoff_and_ui_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify V3.3 CLI subcommands parse flags cleanly and route to core functions."""
    from harness_cli import workflow as wf_cli

    ws = tmp_path / "cli_ws"
    _make_demo_app_repo(ws)
    home = tmp_path / "cli_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cli_cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "cli_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "cli_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cli_cache"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "t-cli-writer")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-cli-1")
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    rc_start = wf_cli.run_work(
        ["--workspace", str(ws), "start", "CLI V3.3 smoke", "--offline", "--json"]
    )
    assert rc_start == 0
    started = json.loads(capsys.readouterr().out)
    wid = str(started["item"]["id"])

    rc_spec = wf_cli.run_work(
        [
            "--workspace",
            str(ws),
            "spec",
            wid,
            "--ac",
            "manual:Owner signed off copy wording",
            "--ac",
            "walkthrough:Live dashboard partition holds",
            "--spec-url",
            "https://example.com/spec/dashboard",
            "--json",
        ]
    )
    assert rc_spec == 0
    spec_out = json.loads(capsys.readouterr().out)
    assert spec_out["generation"] == 1
    assert len(spec_out["criteria"]) == 2

    rc_ctx = wf_cli.run_work(
        [
            "--workspace",
            str(ws),
            "context",
            "api/summary.py",
            "src/app/dashboard/page.tsx",
            "--work",
            wid,
        ]
    )
    assert rc_ctx == 0
    ctx_txt = capsys.readouterr().out
    assert "Structural Work Context" in ctx_txt and "AC-1" in ctx_txt

    rc_ho = wf_cli.run_work(["--workspace", str(ws), "handoff", wid])
    assert rc_ho == 0
    ho_txt = capsys.readouterr().out
    assert wid in ho_txt

    # Protected done blocks when walkthrough criterion AC-2 is unproven!
    rc_done_blk = wf_cli.run_work(
        ["--workspace", str(ws), "done", wid, "--require-proof"]
    )
    assert rc_done_blk == 3
    assert "BLOCKED" in capsys.readouterr().out

    # Grant waiver for AC-2 and manual proof for AC-1 -> done succeeds!
    fp = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    rc_prove = wf_cli.run_work(
        [
            "--workspace",
            str(ws),
            "prove",
            wid,
            "--ac",
            "AC-1",
            "--manual",
            "--candidate-sha",
            fp.tree_sha,
            "--note",
            "Signed off",
        ]
    )
    assert rc_prove == 0
    capsys.readouterr()

    # Waive AC-2 from a distinct runtime approver thread (self-waive is rejected).
    self_waiver = [
        "--workspace",
        str(ws),
        "waive",
        wid,
        "--ac",
        "AC-2",
        "--approved-by",
        "lead-reviewer",
        "--reason",
        "Attempted self-waiver",
        "--ttl",
        "1h",
    ]
    assert wf_cli.run_work(self_waiver) == 1
    refused = capsys.readouterr().out
    assert "code=self_waiver_rejected" in refused
    assert "a thread that has not worked on this item in any role" in refused

    # The owner under a new host ID is still the owner: its own ID is recorded on the item.
    monkeypatch.setenv("T3CODE_THREAD_ID", "t-cli-approver")
    assert wf_cli.run_work(self_waiver) == 1
    assert "caller_was=recorded_on_this_item" in capsys.readouterr().out
    # A waiver is another party's by design, so the override has nothing to allow there: it is refused
    # out loud instead of being taken and ignored.
    assert wf_cli.run_work([*self_waiver, "--allow-cross-thread"]) == 2
    assert "--allow-cross-thread" in capsys.readouterr().out
    # The approver is another party: none of its IDs is recorded on the item in any role.
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-cli-approver")
    rc_waive = wf_cli.run_work(
        [
            "--workspace",
            str(ws),
            "waive",
            wid,
            "--ac",
            "AC-2",
            "--reason",
            "Verified in separate E2E suite",
            "--ttl",
            "1h",
        ]
    )
    assert rc_waive == 0
    capsys.readouterr()

    rc_ui_st = wf_cli.run_ui(["--workspace", str(ws), "status", "--walkthrough"])
    assert rc_ui_st == 0
    assert "Walkthrough proof:" in capsys.readouterr().out

    rc_stats = wf_cli.run_stats(["--workspace", str(ws), "--days", "7"])
    assert rc_stats == 0
    assert "Harness Scoreboard" in capsys.readouterr().out


@pytest.mark.usefixtures("review_catalog")
def test_claude_fable_r1_security_and_gate_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comprehensive regression suite covering every P0, P1, and P2 finding from Claude Fable 5.2 R1."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "r1_reg_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    writer = radar.Actor("t-r1-writer", "antigravity", True)
    # The writer's host serves two vendors: what it saves names the model it ran.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gemini-test-1")
    lead = radar.Actor("t-r1-lead", "claudeAgent", True)
    approver = radar.Actor("t-r1-approver", "codex", True)

    # --- P1-5: Single-family host serving a foreign model family -> advisory (not cross-provider) ---
    assert (
        receipts.is_cross_provider_pair(
            "claudeAgent", "antigravity", reviewer_model="claude-sonnet-5-5"
        )
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "codex", "antigravity", reviewer_model="gpt-6.3-astra"
        )
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "claudeAgent", "antigravity", reviewer_model="gemini-4-neon"
        )
        is True
    )

    # --- P0-1 + P1-3: Proof attempts reject ux_release, author-typed overrides, wrong-work/gen, and stale walkthroughs ---
    w1 = work.start_work(
        cfg,
        ws,
        writer,
        title="Main item",
        raw_files=["api/summary.py"],
        offline=True,
        now=8000,
    )
    w2 = work.start_work(
        cfg,
        ws,
        writer,
        title="Unrelated item",
        raw_files=["api/summary.py"],
        offline=True,
        now=8001,
    )
    wid1 = w1["item"]["id"]
    wid2 = w2["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criteria=[
            {
                "code": "AC-1",
                "text": "Live walkthrough proves partition",
                "proof_class": "walkthrough",
                "required": True,
            }
        ],
        now=8002,
    )
    # P1-3: ux_release is rejected loudly.
    with pytest.raises(HarnessError) as exc_ux:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criterion_codes=["AC-1"],
            evidence_kind="ux_release",
            evidence_ref="made-up-ref",
            ok=True,
            now=8003,
        )
    assert exc_ux.value.code == "invalid_evidence_kind"

    # Build a real valid PNG and two walkthrough receipts: one on wid2 (foreign) and one on wid1.
    fp = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    shot_dir = receipts.walkthrough_proof_dir(cfg, ws) / "wt-r1-shots"
    shot_dir.mkdir(parents=True, exist_ok=True)
    png_file = shot_dir / "step1.png"
    png_bytes = _make_valid_png(1280, 720)
    png_file.write_bytes(png_bytes)
    png_sha = hashlib.sha256(png_bytes).hexdigest()
    good_step = [
        {
            "index": 1,
            "action": "goto",
            "route": "/dashboard",
            "ok": True,
            "final_url": "http://127.0.0.1:9999/dashboard",
            "status_code": 200,
            "viewport": "1280x720",
            "screenshots": [
                {
                    "kind": "fold",
                    "viewport": "1280x720",
                    "path": str(png_file),
                    "sha256": png_sha,
                }
            ],
        }
    ]
    good_asserts = [{"id": "A1", "kind": "dom_present", "ok": True, "unit": ""}]

    foreign_fp = dataclasses.replace(fp, tree_sha="0" * 40)
    wt_foreign = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=foreign_fp,
        work_id=wid2,
        contract_gen=7,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=8004,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_foreign["walkthrough_id"],
        steps=good_step,
        observations=[],
        assertions=good_asserts,
        ok=True,
        certified_eligible=True,
        now=8005,
    )
    # P0-1: Cannot attach foreign walkthrough receipt even with author-typed candidate_sha & QA env!
    with pytest.raises(HarnessError) as exc_for:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_foreign["walkthrough_id"],
            candidate_sha=fp.tree_sha,
            environment="qa",
            deployed_frontend_sha="deadbeefcafe",
            ok=True,
            now=8006,
        )
    assert exc_for.value.code == "proof_binding_mismatch"

    # Real walkthrough for wid1 v1 on local -> mismatched typed override rejected, clean attach accepted.
    wt_good = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp,
        work_id=wid1,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        deployed_frontend_sha="aaaa111122223333",
        author_provider="antigravity",
        now=8007,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_good["walkthrough_id"],
        steps=good_step,
        observations=[],
        assertions=good_asserts,
        ok=True,
        certified_eligible=True,
        now=8008,
    )
    with pytest.raises(HarnessError) as exc_ov:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_good["walkthrough_id"],
            environment="qa",
            ok=True,
            now=8009,
        )
    assert exc_ov.value.code == "proof_binding_mismatch"

    att_ok = work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criterion_codes=["AC-1"],
        evidence_kind="walkthrough",
        evidence_ref=wt_good["walkthrough_id"],
        ok=True,
        now=8010,
    )
    assert att_ok["passed"] is True
    assert att_ok["criterion_codes"] == ["AC-1"]

    # Newer FAILED walkthrough on same scope immediately invalidates decision even without require_walkthrough!
    wt_fail = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp,
        work_id=wid1,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=8011,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_fail["walkthrough_id"],
        steps=good_step,
        observations=[],
        assertions=[{"id": "A1", "kind": "dom_present", "ok": False, "unit": ""}],
        ok=False,
        certified_eligible=True,
        now=8012,
    )
    dec_stale = work.evaluate_completion_decision(
        cfg,
        ws,
        writer,
        work_id=wid1,
        subject=work.CloseSubject(fp.repo, fp.tree_sha, fp.repo_trees),
        require_proof=True,
        now=8013,
    )
    assert dec_stale["ok"] is False

    # --- P0-2: Anti-weakening (text rewrite, lead-authored contract, free-text approved_by, manual-only never certified) ---
    with pytest.raises(HarnessError) as exc_rew:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid1,
            approved_by="owner",
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Weakened trivial wording",
                    "proof_class": "walkthrough",
                    "required": True,
                }
            ],
            now=8014,
        )
    assert exc_rew.value.code == "contract_weakening_rejected"

    # Lead-authored contract (no approved_by) still blocks writer weakening!
    w_lead = work.start_work(
        cfg, ws, writer, title="Lead spec item", offline=True, now=8015
    )
    wid_lead = w_lead["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        lead,
        work_id=wid_lead,
        allow_cross_thread=True,
        criteria=[
            {
                "code": "AC-1",
                "text": "Strict walkthrough contract",
                "proof_class": "walkthrough",
                "required": True,
            }
        ],
        now=8016,
    )
    with pytest.raises(HarnessError) as exc_lw:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_lead,
            replace=True,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Strict walkthrough contract",
                    "proof_class": "manual",
                    "required": True,
                }
            ],
            now=8017,
        )
    assert exc_lw.value.code == "contract_weakening_rejected"

    # Distinct runtime approver (neither writer nor lead contract author) CAN amend!
    c_amend = work.define_contract(
        cfg,
        ws,
        approver,
        work_id=wid_lead,
        replace=True,
        allow_cross_thread=True,
        criteria=[
            {
                "code": "AC-1",
                "text": "Approved manual verification",
                "proof_class": "manual",
                "required": True,
            }
        ],
        now=8018,
    )
    assert c_amend["generation"] == 2
    # Manual-only contract CAN finish ok=True, but NEVER certified=True!
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid_lead,
        criterion_codes=["AC-1"],
        evidence_kind="manual",
        candidate_sha=fp.tree_sha,
        ok=True,
        now=8019,
    )
    done_man = work.done_work(
        cfg, ws, writer, work_id=wid_lead, require_proof=True, now=8020
    )
    assert done_man["ok"] is True
    assert done_man["certified"] is False

    # --- P1-7: Cross-thread land releases ONLY owner's locks/migrations, never Lead's ---
    w_lock = work.start_work(
        cfg,
        ws,
        writer,
        title="Lock isolation",
        raw_files=["api/summary.py"],
        offline=True,
        now=8021,
    )
    wid_lock = w_lock["item"]["id"]
    locks.acquire_lock(cfg, ws, writer, "writer-slot", now=8022)
    locks.acquire_lock(cfg, ws, lead, "qa-deploy", now=8022)
    locks.acquire_lock(cfg, ws, lead, "prod-release", now=8022)
    land_iso = work.land_work(
        cfg,
        ws,
        lead,
        work_id=wid_lock,
        landed_sha=_git(ws, "rev-parse", "HEAD"),
        allow_cross_thread=True,
        now=8023,
    )
    assert land_iso["ok"] is True
    active_lks = {lk["name"] for lk in locks.list_locks(cfg, ws, now=8024)}
    assert "qa-deploy" in active_lks and "prod-release" in active_lks
    assert "writer-slot" not in active_lks

    # --- P1-4 + P2: Dynamic template mismatch + review shopping + sticky fail ---
    vis_dir = receipts.visual_proof_dir(cfg, ws) / "vis-r1-shots"
    vis_dir.mkdir(parents=True, exist_ok=True)
    vpng = vis_dir / "cap.png"
    vpng.write_bytes(png_bytes)
    vsha = hashlib.sha256(png_bytes).hexdigest()
    # Dynamic template match check: /dashboard must NOT satisfy /accounts/[id].
    vis_wrong = receipts.save_visual_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp,
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        captures=[
            {
                "route": "/dashboard",
                "viewport": "1280x720",
                "requested_url": "http://127.0.0.1:9999/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard",
                "ok": True,
                "status_code": 200,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1280x720",
                        "path": str(vpng),
                        "sha256": vsha,
                    }
                ],
            }
        ],
        ok=True,
        author_provider="antigravity",
        now=8030,
    )
    ok_dyn_bad, dyn_errs = receipts.lookup_fresh_visual_receipt(
        cfg,
        ws,
        repo=fp.repo,
        tree_sha=fp.tree_sha,
        required_dynamic_routes=["/accounts/[id]"],
        now=8031,
    )
    assert ok_dyn_bad is None and any("/accounts/[id]" in e for e in dyn_errs)

    # Reject vis_wrong -> review shopping back to pass MUST fail!
    receipts.record_visual_review(
        cfg,
        ws,
        visual_id=vis_wrong["visual_id"],
        verdict="fail",
        reviewer_provider="codex",
        reviewer_model="gpt-5.4",
        reviewer_thread="t-rev-1",
        caller_thread="t-rev-1",
        caller_provider="codex",
        summary="Defect found",
        now=8032,
    )
    with pytest.raises(HarnessError) as exc_shop:
        receipts.record_visual_review(
            cfg,
            ws,
            visual_id=vis_wrong["visual_id"],
            verdict="pass",
            reviewer_provider="codex",
            reviewer_model="gpt-5.4",
            reviewer_thread="t-rev-2",
            caller_thread="t-rev-2",
            caller_provider="codex",
            summary="Retry pass",
            now=8033,
        )
    assert exc_shop.value.code == "review_shopping_rejected"

    # P2: Even with a failed visual receipt on tree, build_consult_packet still emits a code-review dispatch!
    pkt_cr = consult.build_consult_packet(
        cfg,
        ws,
        writer,
        raw_paths=["api/summary.py"],
        mode="review",
        author_provider="antigravity",
    )
    assert pkt_cr["ok"] is True
    assert str(pkt_cr.get("dispatch_id", "")).startswith("disp-")
    assert pkt_cr["dispatch"]["kind"] == "review"

    # P2: Unassigned code review receipt gets cross_provider=False.
    unassigned = receipts.save_review_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp,
        author_provider="antigravity",
        reviewer_provider="codex",
        verdict="pass",
        now=8034,
    )
    assert unassigned["cross_provider"] is False

    # P2: dom_absent fails closed when selector count missing or body_text_truncated;
    # sum & partition reject unit mismatches across all operands.
    res_asserts = ui_proof.evaluate_typed_assertions(
        [
            {
                "id": "D1",
                "kind": "dom_absent",
                "label": "Missing sel count",
                "selector": ".missing-sel",
            },
            {
                "id": "D2",
                "kind": "dom_absent",
                "label": "Truncated text",
                "text": "forbidden",
            },
            {
                "id": "S1",
                "kind": "sum",
                "label": "Mixed operand units",
                "fields": ["m_a.v", "m_b.v"],
                "target_field": "m_tot.v",
            },
            {
                "id": "P1",
                "kind": "partition",
                "label": "Mixed partition units",
                "total": "m_tot.v",
                "parts": ["m_a.v", "m_b.v"],
            },
        ],
        steps=[
            {
                "index": 1,
                "route": "/dashboard",
                "action": "goto",
                "selector_counts": {},
                "dom": {"body_text_sample": "hello", "body_text_truncated": True},
            }
        ],
        observations=[
            {"name": "m_a", "unit": "accounts", "data": {"v": 10}},
            {"name": "m_b", "unit": "bills", "data": {"v": 5}},
            {"name": "m_tot", "unit": "accounts", "data": {"v": 15}},
        ],
    )
    assert all(not r["ok"] for r in res_asserts), res_asserts

    # P2: handoff --json strips `context` when leak hit is detected!
    dl_file = tmp_path / "r1-denylist.txt"
    dl_file.write_text("SecretClientName\n", encoding="utf-8")
    strict_rs = leak.Ruleset.local(leak.Denylist.load(dl_file))
    w_sec = work.start_work(
        cfg,
        ws,
        writer,
        title="Investigate SecretClientName rollout",
        offline=True,
        now=8040,
    )
    ho_blocked = context_pack.build_work_handoff(
        cfg,
        ws,
        writer,
        work_id=w_sec["item"]["id"],
        ruleset=strict_rs,
        now=8041,
    )
    assert ho_blocked["ok"] is False
    assert ho_blocked["markdown"] == ""
    assert ho_blocked["context"] is None

    # P1-6 + P2: land_branch blocks require_proof without work_id, AND blocks BEFORE cherry-pick when merged tree changes!
    _git(ws, "checkout", "-b", "feat-r1-land")
    (ws / "api" / "summary.py").write_text("# feat branch change\n", encoding="utf-8")
    _git(ws, "add", "--", "api/summary.py")
    _git(ws, "commit", "-m", "feat change")
    _git(ws, "checkout", "main")
    (ws / "README_EXTRA.md").write_text("target moved ahead\n", encoding="utf-8")
    _git(ws, "add", "--", "README_EXTRA.md")
    _git(ws, "commit", "-m", "target moved ahead")
    head_before = _git(ws, "rev-parse", "HEAD")

    # Without explicit work_id -> blocked!
    no_wid = land.land_branch(
        cfg,
        ws,
        lead,
        "feat-r1-land",
        apply=False,
        require_proof=True,
    )
    assert no_wid["verdict"] == "BLOCKED"
    assert any("explicit --work" in r for r in no_wid["reasons"])

    # With contracted work_id whose source tree differs from merged tree -> blocked BEFORE cherry-pick!
    w_land = work.start_work(
        cfg,
        ws,
        writer,
        title="Drift guard item",
        raw_files=["api/summary.py"],
        offline=True,
        now=8051,
    )
    wid_land = w_land["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_land,
        criteria=[
            {
                "code": "AC-1",
                "text": "Summary endpoint test passes",
                "proof_class": "test",
                "required": True,
            }
        ],
        now=8052,
    )
    pre_blk = land.land_branch(
        cfg,
        ws,
        lead,
        "feat-r1-land",
        apply=True,
        work_id=wid_land,
    )
    assert pre_blk["verdict"] == "BLOCKED"
    assert pre_blk["applied"] is False
    assert any("predicted integrated tree" in r for r in pre_blk["reasons"])
    assert _git(ws, "rev-parse", "HEAD") == head_before


@pytest.mark.usefixtures("review_catalog")
def test_claude_fable_r2_all_nine_findings_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comprehensive regression suite covering every single P0, P1, and P2 finding from Claude Fable 5.2 R2."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "r2_reg_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    writer = radar.Actor("t-r2-writer", "antigravity", True)
    # The writer's host serves two vendors: what it saves names the model it ran.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gemini-test-1")
    lead = radar.Actor("t-r2-lead", "claudeAgent", True)

    # --- Finding 4 (P1): Ambiguous/unseparated model IDs + author_model persistence & checks ---
    assert (
        receipts.resolve_model_families("antigravity", model="google/claude-sonnet-5-5")
        is None
    )
    # A recognised model of either vendor the host offers names that vendor's family.
    assert receipts.resolve_model_families(
        "antigravity", model="claude4sonnet"
    ) == frozenset({"anthropic"})
    assert receipts.resolve_model_families(
        "antigravity", model="gemini-4-neon"
    ) == frozenset({"google"})
    assert (
        receipts.is_cross_provider_pair(
            "antigravity",
            "claudeAgent",
            author_model="claude-sonnet-5-5",
            reviewer_model="claude-fable-5-2",
        )
        is False
    )
    pkt_cross_fam_author = consult.build_consult_packet(
        cfg,
        ws,
        writer,
        raw_paths=["api/summary.py"],
        mode="review",
        author_provider="antigravity",
        author_model="claude-sonnet-5-5",
    )
    # Work written there on the other vendor's model is reviewed, and never by that vendor.
    assert pkt_cross_fam_author["selection"]["cross_provider"] is True
    assert pkt_cross_fam_author["dispatch"]["author_model"] == "claude-sonnet-5-5"
    assert "anthropic" not in (
        receipts.resolve_model_families(
            pkt_cross_fam_author["dispatch"]["target_provider"],
            model=pkt_cross_fam_author["dispatch"]["target_model"],
        )
        or {"anthropic"}
    )

    fp0 = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    disp_am = receipts.create_review_dispatch(
        cfg,
        ws,
        writer,
        repo=fp0.repo,
        tree_sha=fp0.tree_sha,
        manifest_sha=receipts.review_manifest_sha(fp0),
        author_provider="antigravity",
        author_model="gemini-4-neon",
        target_provider="codex",
        target_model="gpt-5.4",
        kind="review",
        now=9000,
    )
    assert disp_am["author_model"] == "gemini-4-neon"
    stored_disp = receipts.get_review_dispatch(cfg, ws, disp_am["dispatch_id"])
    assert stored_disp is not None and stored_disp["author_model"] == "gemini-4-neon"

    # --- Finding 1 (P0): Stale receipt, failed run override, foreign visual receipt, bogus landed_sha ---
    w1 = work.start_work(
        cfg,
        ws,
        writer,
        title="Bound completion",
        raw_files=["api/summary.py"],
        offline=True,
        now=9001,
    )
    wid1 = w1["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criteria=[
            {
                "code": "AC-1",
                "text": "Summary unit test executes cleanly",
                "proof_class": "test",
                "required": True,
            },
            {
                "code": "AC-2",
                "text": "Dashboard visual matches spec",
                "proof_class": "visual",
                "route": "/dashboard",
                "required": True,
            },
        ],
        now=9002,
    )
    # Bogus landed_sha is rejected loudly!
    with pytest.raises(HarnessError) as exc_sha:
        work.land_work(
            cfg,
            ws,
            writer,
            work_id=wid1,
            landed_sha="deadbeefdead",
            require_proof=True,
            now=9003,
        )
    assert exc_sha.value.code == "invalid_landed_sha"

    # Foreign visual receipt rejected at record time!
    png_bytes = _make_valid_png(1280, 720)
    vis_dir = receipts.visual_proof_dir(cfg, ws) / "vis-r2-foreign"
    vis_dir.mkdir(parents=True, exist_ok=True)
    vpng = vis_dir / "cap.png"
    vpng.write_bytes(png_bytes)
    vsha = hashlib.sha256(png_bytes).hexdigest()
    foreign_fp = dataclasses.replace(fp0, repo="some-other-repo", tree_sha="f" * 40)
    vis_foreign = receipts.save_visual_receipt(
        cfg,
        ws,
        lead,
        fingerprint=foreign_fp,
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        captures=[
            {
                "route": "/dashboard",
                "viewport": "1280x720",
                "requested_url": "http://127.0.0.1:9999/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard",
                "ok": True,
                "status_code": 200,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1280x720",
                        "path": str(vpng),
                        "sha256": vsha,
                    }
                ],
            }
        ],
        ok=True,
        author_provider="claudeAgent",
        now=9004,
    )
    with pytest.raises(HarnessError) as exc_fvis:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criterion_codes=["AC-2"],
            evidence_kind="visual",
            evidence_ref=vis_foreign["visual_id"],
            ok=True,
            now=9005,
        )
    assert exc_fvis.value.code == "proof_binding_mismatch"

    # Prove AC-1 + AC-2 on T1, then edit api/summary.py (T1 -> T2): done_work & non-strict submit MUST block!
    rcpt_t1 = _tested_run(
        monkeypatch,
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        targets=["api/summary.py"],
        run_tests=True,
        ok=True,
        sensor_findings=[],
        steps=[{"name": "pytest", "ok": True, "duration_ms": 5.0}],
        duration_ms=10.0,
        now=9006,
    )
    vis_t1 = receipts.save_visual_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        captures=[
            {
                "route": "/dashboard",
                "viewport": "1280x720",
                "requested_url": "http://127.0.0.1:9999/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard",
                "ok": True,
                "status_code": 200,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1280x720",
                        "path": str(vpng),
                        "sha256": vsha,
                    }
                ],
            }
        ],
        ok=True,
        author_provider="antigravity",
        now=9007,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=rcpt_t1["receipt_id"],
        ok=True,
        now=9008,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criterion_codes=["AC-2"],
        evidence_kind="visual",
        evidence_ref=vis_t1["visual_id"],
        ok=True,
        now=9009,
    )
    # Edit file -> T1 becomes stale!
    (ws / "api" / "summary.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/api/v1')\n"
        "@router.get('/summary')\n"
        "def get_summary() -> dict[str, int]:\n"
        "    return {'total': 99}\n",
        encoding="utf-8",
    )
    done_stale = work.done_work(
        cfg, ws, writer, work_id=wid1, require_proof=True, now=9010
    )
    assert done_stale["ok"] is False and done_stale["certified"] is False
    sub_stale = work.submit_work(
        cfg,
        ws,
        writer,
        work_id=wid1,
        raw_paths=["api/summary.py"],
        strict=False,
        publish_comment=False,
        now=9011,
    )
    assert sub_stale["ok"] is False
    _git(ws, "checkout", "--", "api/summary.py")

    # --- Finding 2 (P1): Lateral proof_class swap + lint-only api_calc receipt + dropping invariant_id/route ---
    for swap_code, swap_cls, swap_txt in (
        ("AC-2", "api_calc", "Dashboard visual matches spec"),
        ("AC-1", "api_calc", "Summary unit test executes cleanly"),
    ):
        with pytest.raises(HarnessError) as exc_swap:
            work.define_contract(
                cfg,
                ws,
                writer,
                work_id=wid1,
                criteria=[
                    {
                        "code": swap_code,
                        "text": swap_txt,
                        "proof_class": swap_cls,
                        "required": True,
                    }
                ],
                now=9012,
            )
        assert exc_swap.value.code == "contract_weakening_rejected"

    # Dropping route on AC-2 rejected!
    with pytest.raises(HarnessError) as exc_dr:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criteria=[
                {
                    "code": "AC-2",
                    "text": "Dashboard visual matches spec",
                    "proof_class": "visual",
                    "route": "",
                    "required": True,
                }
            ],
            now=9013,
        )
    assert exc_dr.value.code == "contract_weakening_rejected"

    # --- Finding 3 (P1) + Finding 5 (P2): Invariants enforced in proof + brief; no-op & sticky fail survive contract bump ---
    w_inv = work.start_work(
        cfg,
        ws,
        writer,
        title="Invariant bound item",
        raw_files=["api/summary.py"],
        offline=True,
        now=9020,
    )
    wid_inv = w_inv["item"]["id"]
    c_inv1 = work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_inv,
        criteria=[
            {
                "code": "AC-1",
                "text": "INR partition invariant holds live",
                "proof_class": "api_calc",
                "invariant_id": "INV-1",
                "route": "/dashboard",
                "required": True,
            }
        ],
        invariants=[
            {
                "id": "INV-1",
                "kind": "partition",
                "label": "INR totals partition",
                "unit": "INR",
                "route": "/dashboard",
                "total": "m.total",
                "parts": ["m.a", "m.b"],
            }
        ],
        now=9021,
    )
    assert c_inv1["generation"] == 1

    # No-op define_contract does NOT bump generation!
    c_noop = work.define_contract(cfg, ws, writer, work_id=wid_inv, now=9022)
    assert c_noop["generation"] == 1 and c_noop.get("noop") is True

    # Dropping invariant_id from AC-1 rejected!
    with pytest.raises(HarnessError) as exc_di:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_inv,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "INR partition invariant holds live",
                    "proof_class": "api_calc",
                    "invariant_id": "",
                    "route": "/dashboard",
                    "required": True,
                }
            ],
            now=9023,
        )
    assert exc_di.value.code == "contract_weakening_rejected"

    # Lint-only receipt (no executed tests) rejected for api_calc!
    rcpt_lint = receipts.save_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        targets=["api/summary.py"],
        run_tests=False,
        ok=True,
        sensor_findings=[],
        steps=[{"name": "ruff", "ok": True, "duration_ms": 2.0}],
        duration_ms=3.0,
        now=9024,
    )
    with pytest.raises(HarnessError) as exc_lint:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid_inv,
            criterion_codes=["AC-1"],
            evidence_kind="receipt",
            evidence_ref=rcpt_lint["receipt_id"],
            ok=True,
            now=9025,
        )
    assert exc_lint.value.code == "verification_receipt_invalid"

    # Walkthrough with only trivial dom_present (missing INV-1!) REJECTED!
    wt_dir = receipts.walkthrough_proof_dir(cfg, ws) / "wt-r2-shots"
    wt_dir.mkdir(parents=True, exist_ok=True)
    wpng = wt_dir / "s1.png"
    wpng.write_bytes(png_bytes)
    wsha = hashlib.sha256(png_bytes).hexdigest()
    wt_step = [
        {
            "index": 1,
            "action": "goto",
            "route": "/dashboard",
            "ok": True,
            "final_url": "http://127.0.0.1:9999/dashboard",
            "status_code": 200,
            "viewport": "1280x720",
            "screenshots": [
                {
                    "kind": "fold",
                    "viewport": "1280x720",
                    "path": str(wpng),
                    "sha256": wsha,
                }
            ],
        }
    ]
    wt_triv = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=wid_inv,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9026,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_triv["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[{"id": "TRIV-1", "kind": "dom_present", "ok": True, "unit": ""}],
        ok=True,
        certified_eligible=True,
        now=9027,
    )
    with pytest.raises(HarnessError) as exc_noinv:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid_inv,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_triv["walkthrough_id"],
            ok=True,
            now=9028,
        )
    assert exc_noinv.value.code == "walkthrough_assertions_failed"

    # Walkthrough that DOES prove INV-1: evaluator brief renders INV-1, and rejecting it stays sticky across contract bump!
    wt_real = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=wid_inv,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9029,
    )
    inv1_digest = receipts.invariant_spec_digest(
        kind="partition",
        unit="INR",
        route="/dashboard",
        spec={"total": "m.total", "parts": ["m.a", "m.b"]},
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_real["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[
            {
                "id": "INV-1",
                "kind": "partition",
                "ok": True,
                "unit": "INR",
                "contract_invariant_digest": inv1_digest,
            }
        ],
        ok=True,
        certified_eligible=True,
        now=9030,
    )
    eval_pkt = consult.build_consult_packet(
        cfg,
        ws,
        writer,
        raw_paths=["api/summary.py"],
        mode="evaluate",
        author_provider="antigravity",
        walkthrough_receipt_id=wt_real["walkthrough_id"],
        work_id=wid_inv,
    )
    assert "INV-1" in eval_pkt["brief"] and "INR" in eval_pkt["brief"]

    # Evaluator rejects wt_real -> bumping contract v1 -> v2 on SAME tree does NOT clear sticky rejection!
    receipts.record_walkthrough_review(
        cfg,
        ws,
        walkthrough_id=wt_real["walkthrough_id"],
        verdict="fail",
        reviewer_provider="codex",
        reviewer_model=eval_pkt["dispatch"]["target_model"],
        dispatch_id=eval_pkt["dispatch_id"],
        reviewer_run_id="run-r2",
        reviewer_thread="t-eval-r2",
        caller_thread="t-eval-r2",
        caller_provider="codex",
        summary="Defect on live totals",
        now=9031,
    )
    c_inv2 = work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_inv,
        criteria=[
            {
                "code": "AC-2",
                "text": "Additional audit log check",
                "proof_class": "test",
                "required": True,
            }
        ],
        now=9032,
    )
    assert c_inv2["generation"] == 2
    wt_v2 = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=wid_inv,
        contract_gen=2,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9033,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_v2["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[
            {
                "id": "INV-1",
                "kind": "partition",
                "ok": True,
                "unit": "INR",
                "contract_invariant_digest": inv1_digest,
            }
        ],
        ok=True,
        certified_eligible=True,
        now=9034,
    )
    with pytest.raises(HarnessError) as exc_sticky_v2:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid_inv,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_v2["walkthrough_id"],
            ok=True,
            now=9035,
        )
    assert exc_sticky_v2.value.code == "walkthrough_receipt_superseded"

    # --- Finding 6 (P2): Mixed static + dynamic UI diff blocks when dynamic route missing; literal `[id]` rejected ---
    assert (
        receipts.dynamic_template_matches("/accounts/[id]", "/accounts/[id]") is False
    )
    assert receipts.dynamic_template_matches("/accounts/[id]", "/accounts/42") is True
    (ws / "src" / "app" / "accounts" / "[id]").mkdir(parents=True)
    (ws / "src" / "app" / "accounts" / "[id]" / "page.tsx").write_text(
        "export default function AccountPage() { return <main>Account</main>; }\n",
        encoding="utf-8",
    )
    _git(ws, "add", "--", "src/app/accounts/[id]/page.tsx")
    _git(ws, "commit", "-q", "-m", "add dynamic account route")
    fp_mix = receipts.compute_tree_fingerprint(
        ws, ["src/app/dashboard/page.tsx", "src/app/accounts/[id]/page.tsx"]
    )
    receipts.save_visual_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp_mix,
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        captures=[
            {
                "route": "/dashboard",
                "viewport": "1280x720",
                "requested_url": "http://127.0.0.1:9999/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard",
                "ok": True,
                "status_code": 200,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1280x720",
                        "path": str(vpng),
                        "sha256": vsha,
                    }
                ],
            }
        ],
        ok=True,
        author_provider="antigravity",
        now=9040,
    )
    mix_gate = ui_proof.evaluate_visual_gate(
        cfg,
        ws,
        repo_key=fp_mix.repo,
        tree_sha=fp_mix.tree_sha,
        changed_files=["src/app/dashboard/page.tsx", "src/app/accounts/[id]/page.tsx"],
        require_visual=True,
        now=9041,
    )
    assert mix_gate["ok"] is False

    # --- Finding 7 (P2): dom_absent fails closed when selector count is -1 ---
    sel_err_res = ui_proof.evaluate_typed_assertions(
        [
            {
                "id": "DA-ERR",
                "kind": "dom_absent",
                "label": "Playwright pseudo-selector error",
                "selector": 'button:has-text("Legacy Export")',
            }
        ],
        steps=[
            {
                "index": 1,
                "route": "/dashboard",
                "action": "goto",
                "selector_counts": {'button:has-text("Legacy Export")': -1},
                "dom": {
                    "body_text_sample": "Legacy Export",
                    "body_text_truncated": False,
                },
            }
        ],
        observations=[],
    )
    assert len(sel_err_res) == 1 and sel_err_res[0]["ok"] is False

    # --- Finding 8 (P2): Migration slot reserved in linked worktree released by Lead landing from root ---
    (ws / "alembic" / "versions").mkdir(parents=True)
    (ws / "alembic" / "versions" / "001_init.py").write_text(
        'revision = "001_init"\ndown_revision = None\n', encoding="utf-8"
    )
    _git(ws, "add", "--", "alembic/versions/001_init.py")
    _git(ws, "commit", "-q", "-m", "add alembic init")
    wt_dir_git = tmp_path / "feat-wt-r2"
    _git(ws, "worktree", "add", "-q", "-b", "feat-wt-r2", str(wt_dir_git))
    try:
        w_wt = work.start_work(
            cfg,
            wt_dir_git,
            writer,
            title="Worktree migration item",
            raw_files=["api/summary.py"],
            offline=True,
            now=9050,
        )
        alloc = locks.allocate_migration(
            cfg, wt_dir_git, writer, slug="add_index", now=9051
        )
        assert alloc["ok"] is True
        land_wt = work.land_work(
            cfg,
            ws,
            lead,
            work_id=w_wt["item"]["id"],
            landed_sha=_git(ws, "rev-parse", "HEAD"),
            allow_cross_thread=True,
            now=9052,
        )
        assert land_wt["ok"] is True
        assert land_wt["released"]["migrations"] == 1
        assert locks.list_migrations(cfg, ws) == []
    finally:
        _git(ws, "worktree", "remove", "--force", str(wt_dir_git))

    # --- Finding 9 (P2): Handoff --json scans serialized context (e.g., invariant label outside markdown!) ---
    dl_r2 = tmp_path / "r2-denylist.txt"
    dl_r2.write_text("TopSecretInvariantToken\n", encoding="utf-8")
    rs_r2 = leak.Ruleset.local(leak.Denylist.load(dl_r2))
    w_ctx_leak = work.start_work(
        cfg, ws, writer, title="Clean title item", offline=True, now=9060
    )
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=w_ctx_leak["item"]["id"],
        criteria=[
            {
                "code": "AC-1",
                "text": "Clean criterion wording",
                "proof_class": "test",
                "required": True,
            }
        ],
        invariants=[
            {
                "id": "INV-9",
                "kind": "range",
                "label": "Check TopSecretInvariantToken bounds",
                "field": "m.v",
                "min": 0,
            }
        ],
        now=9061,
    )
    ho_ctx = context_pack.build_work_handoff(
        cfg,
        ws,
        writer,
        work_id=w_ctx_leak["item"]["id"],
        ruleset=rs_r2,
        now=9062,
    )
    assert ho_ctx["ok"] is False
    assert ho_ctx["markdown"] == ""
    assert ho_ctx["context"] is None


def test_claude_fable_r3_all_eight_findings_and_p3_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comprehensive regression suite covering R3-1..R3-8 and every P3 finding from Claude Fable 5.2 R3."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "r3_reg_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    writer = radar.Actor("t-r3-writer", "antigravity", True)
    # The writer's host serves two vendors: what it saves names the model it ran.
    monkeypatch.setenv("HARNESS_AUTHOR_MODEL", "gemini-test-1")
    lead = radar.Actor("t-r3-lead", "claudeAgent", True)

    # --- R3-6 + P3-5: Empty model on Antigravity proves no family, against any reviewer;
    # concatenated & new model patterns recognized ---
    assert (
        receipts.is_cross_provider_pair("antigravity", "claudeAgent", author_model="")
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "antigravity",
            "claudeAgent",
            author_model="gemini-4-neon",
            reviewer_model="claude-fable-5-2",
        )
        is True
    )
    assert (
        receipts.is_cross_provider_pair("antigravity", "codex", author_model="")
        is False
    )
    for offered_m in ("claudesonnet55", "mythos-5-2"):
        assert receipts.resolve_model_families(
            "antigravity", model=offered_m
        ) == frozenset({"anthropic"})
    for bad_m in ("chatgpt-4o-latest", "o5-mini"):
        assert receipts.resolve_model_families("antigravity", model=bad_m) is None

    # --- R3-1 (P1): Flow assertion colliding with contract invariant ID rejected loudly + digest binding ---
    w1 = work.start_work(
        cfg,
        ws,
        writer,
        title="Invariant collision test",
        raw_files=["api/summary.py"],
        offline=True,
        now=9100,
    )
    wid1 = w1["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid1,
        criteria=[
            {
                "code": "AC-1",
                "text": "Totals partition holds in INR",
                "proof_class": "api_calc",
                "invariant_id": "INV-1",
                "route": "/dashboard",
                "required": True,
            }
        ],
        invariants=[
            {
                "id": "INV-1",
                "kind": "partition",
                "label": "INR partition",
                "unit": "INR",
                "route": "/dashboard",
                "total": "m.total",
                "parts": ["m.a", "m.b"],
            }
        ],
        now=9101,
    )
    with pytest.raises(HarnessError) as exc_col:
        ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url="http://127.0.0.1:9999",
            routes_list=["/dashboard"],
            assertions_spec=[
                {"id": "inv-1", "kind": "dom_present", "selector": "body"}
            ],
            work_id=wid1,
            now=9102,
        )
    assert exc_col.value.code == "contract_invariant_id_collision"

    # Spoofed walkthrough with matching ID ("INV-1") but wrong kind/missing digest is REJECTED!
    fp0 = receipts.compute_tree_fingerprint(ws, ["api/summary.py"])
    png_bytes = _make_valid_png(1280, 720)
    wt_dir = receipts.walkthrough_proof_dir(cfg, ws) / "wt-r3-shots"
    wt_dir.mkdir(parents=True, exist_ok=True)
    wpng = wt_dir / "s1.png"
    wpng.write_bytes(png_bytes)
    wsha = hashlib.sha256(png_bytes).hexdigest()
    wt_step = [
        {
            "index": 1,
            "action": "goto",
            "route": "/dashboard",
            "ok": True,
            "final_url": "http://127.0.0.1:9999/dashboard",
            "status_code": 200,
            "viewport": "1280x720",
            "screenshots": [
                {
                    "kind": "fold",
                    "viewport": "1280x720",
                    "path": str(wpng),
                    "sha256": wsha,
                }
            ],
        }
    ]
    wt_spoof = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=wid1,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9103,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_spoof["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[{"id": "INV-1", "kind": "dom_present", "ok": True, "unit": ""}],
        ok=True,
        certified_eligible=True,
        now=9104,
    )
    with pytest.raises(HarnessError) as exc_spoof:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid1,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_spoof["walkthrough_id"],
            ok=True,
            now=9105,
        )
    assert exc_spoof.value.code == "walkthrough_assertions_failed"

    # --- R3-3 (P2): Literal AND percent-encoded dynamic segments rejected ---
    assert (
        receipts.dynamic_template_matches("/accounts/[id]", "/accounts/%5Bid%5D")
        is False
    )
    assert (
        receipts.dynamic_template_matches("/accounts/[id]", "/accounts/%255Bid%255D")
        is False
    )
    sat_lit, _ = work.walkthrough_satisfies_criterion(
        {
            "walkthrough_id": "wt-dyn",
            "base_url": "http://127.0.0.1:9999",
            "assertions": [{"id": "A1", "kind": "dom_present", "ok": True}],
            "steps": [
                {
                    "route": "/accounts/[id]",
                    "final_url": "http://127.0.0.1:9999/accounts/[id]",
                    "ok": True,
                }
            ],
        },
        {"proof_class": "walkthrough", "route": "/accounts/[id]", "invariant_id": ""},
        {},
    )
    assert sat_lit is False
    sat_enc, _ = work.walkthrough_satisfies_criterion(
        {
            "walkthrough_id": "wt-dyn",
            "base_url": "http://127.0.0.1:9999",
            "assertions": [{"id": "A1", "kind": "dom_present", "ok": True}],
            "steps": [
                {
                    "route": "/accounts/%5Bid%5D",
                    "final_url": "http://127.0.0.1:9999/accounts/%5Bid%5D",
                    "ok": True,
                }
            ],
        },
        {"proof_class": "walkthrough", "route": "/accounts/[id]", "invariant_id": ""},
        {},
    )
    assert sat_enc is False

    # --- R3-8 (P2): DOM-only walkthrough cannot certify `test` or un-invarianted `api_calc` ---
    w_r8 = work.start_work(
        cfg,
        ws,
        writer,
        title="R3-8 test & api_calc",
        raw_files=["api/summary.py"],
        offline=True,
        now=9110,
    )
    wid_r8 = w_r8["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_r8,
        criteria=[
            {
                "code": "AC-1",
                "text": "Pytest unit suite executes",
                "proof_class": "test",
                "required": True,
            },
            {
                "code": "AC-2",
                "text": "API calculation verified quantitatively",
                "proof_class": "api_calc",
                "required": True,
            },
        ],
        now=9111,
    )
    wt_dom = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=wid_r8,
        contract_gen=1,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9112,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_dom["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[{"id": "DOM-1", "kind": "dom_present", "ok": True, "unit": ""}],
        ok=True,
        certified_eligible=True,
        now=9113,
    )
    with pytest.raises(HarnessError) as exc_t_wt:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid_r8,
            criterion_codes=["AC-1"],
            evidence_kind="walkthrough",
            evidence_ref=wt_dom["walkthrough_id"],
            ok=True,
            now=9114,
        )
    assert exc_t_wt.value.code == "evidence_kind_insufficient"
    with pytest.raises(HarnessError) as exc_ac_dom:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=wid_r8,
            criterion_codes=["AC-2"],
            evidence_kind="walkthrough",
            evidence_ref=wt_dom["walkthrough_id"],
            ok=True,
            now=9115,
        )
    assert exc_ac_dom.value.code == "walkthrough_assertions_failed"

    # --- R3-2 (P1) + R3-7 (P2) + P3-1: Directory targets expanded, out-of-scope edits & subset submit & untracked dirs block ---
    w_dir = work.start_work(
        cfg,
        ws,
        writer,
        title="Directory target",
        raw_files=["api/"],
        offline=True,
        now=9120,
    )
    wid_dir = w_dir["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_dir,
        criteria=[
            {
                "code": "AC-1",
                "text": "API directory tests pass",
                "proof_class": "test",
                "required": True,
            }
        ],
        now=9121,
    )
    fp_dir = receipts.compute_tree_fingerprint(ws, ["api/"])
    rcpt_dir = _tested_run(
        monkeypatch,
        cfg,
        ws,
        writer,
        fingerprint=fp_dir,
        targets=["api/"],
        run_tests=True,
        ok=True,
        sensor_findings=[],
        steps=[{"name": "pytest", "ok": True, "duration_ms": 5.0}],
        duration_ms=8.0,
        now=9122,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid_dir,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=rcpt_dir["receipt_id"],
        ok=True,
        now=9123,
    )
    # Edit file inside `api/` -> MUST invalidate!
    (ws / "api" / "summary.py").write_text("# modified inside dir\n", encoding="utf-8")
    assert (
        work.done_work(cfg, ws, writer, work_id=wid_dir, require_proof=True, now=9124)[
            "ok"
        ]
        is False
    )
    # P3-1: a caller that names no subject has the live tree judged, and that blocks!
    assert (
        work.evaluate_completion_decision(
            cfg,
            ws,
            writer,
            work_id=wid_dir,
            require_proof=True,
            now=9125,
        )["ok"]
        is False
    )
    _git(ws, "checkout", "--", "api/summary.py")

    # R3-7: Edit file OUTSIDE item.files -> blocks done_work; untracked directory -> blocks; subset submit -> blocks!
    (ws / "src" / "app" / "dashboard" / "page.tsx").write_text(
        "export default function P() { return <main>Changed</main>; }\n",
        encoding="utf-8",
    )
    assert (
        work.done_work(cfg, ws, writer, work_id=wid_dir, require_proof=True, now=9126)[
            "ok"
        ]
        is False
    )
    assert (
        work.submit_work(
            cfg,
            ws,
            writer,
            work_id=wid_dir,
            raw_paths=["api/summary.py"],
            publish_comment=False,
            now=9127,
        )["ok"]
        is False
    )
    _git(ws, "checkout", "--", "src/app/dashboard/page.tsx")

    # Untracked directory `newpkg/mod.py` invalidates proof!
    (ws / "newpkg").mkdir()
    (ws / "newpkg" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    assert (
        work.done_work(cfg, ws, writer, work_id=wid_dir, require_proof=True, now=9128)[
            "ok"
        ]
        is False
    )
    (ws / "newpkg" / "mod.py").unlink()
    (ws / "newpkg").rmdir()

    # --- P3-2: dom_absent fails closed on [0, unmeasured] and non-int count without raising ---
    da_res = ui_proof.evaluate_typed_assertions(
        [
            {"id": "DA1", "kind": "dom_absent", "label": "Partial", "selector": ".old"},
            {"id": "DA2", "kind": "dom_absent", "label": "Non-int", "selector": ".bad"},
        ],
        steps=[
            {
                "index": 1,
                "route": "/dashboard",
                "action": "goto",
                "selector_counts": {".old": 0, ".bad": "0"},
                "dom": {},
            },
            {
                "index": 2,
                "route": "/dashboard",
                "action": "reload",
                "selector_counts": {},
                "dom": {},
            },
        ],
        observations=[],
    )
    assert all(not r["ok"] for r in da_res), da_res

    # --- P3-3: Sticky walkthrough rejection blocks a SECOND work item on the exact same tree ---
    rejection = receipts.latest_walkthrough_receipt(
        cfg, ws, walkthrough_id=wt_dom["walkthrough_id"]
    )
    assert rejection
    assignment = receipts.create_review_dispatch(
        cfg,
        ws,
        writer,
        kind="evaluate",
        repo=fp0.repo,
        tree_sha=fp0.tree_sha,
        work_id=wid_r8,
        contract_gen=1,
        author_provider=writer.provider,
        target_provider="codex",
        target_model="gpt-5.4",
        receipt_id=wt_dom["walkthrough_id"],
        manifest_sha=rejection["manifest_sha"],
        now=9129,
    )
    receipts.record_walkthrough_review(
        cfg,
        ws,
        walkthrough_id=wt_dom["walkthrough_id"],
        verdict="fail",
        reviewer_provider="codex",
        reviewer_model="gpt-5.4",
        reviewer_thread="t-eval-r3",
        reviewer_run_id="run-r3",
        dispatch_id=assignment["dispatch_id"],
        caller_thread="t-eval-r3",
        caller_provider="codex",
        summary="Broken tree",
        now=9130,
    )
    w_second = work.start_work(
        cfg,
        ws,
        writer,
        title="Second item same tree",
        raw_files=["api/summary.py"],
        offline=True,
        now=9131,
    )
    wt_second = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        work_id=w_second["item"]["id"],
        contract_gen=0,
        environment="local",
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        author_provider="antigravity",
        now=9132,
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=wt_second["walkthrough_id"],
        steps=wt_step,
        observations=[],
        assertions=[{"id": "A1", "kind": "dom_present", "ok": True, "unit": ""}],
        ok=True,
        certified_eligible=True,
        now=9133,
    )
    valid_second, reasons_second = receipts.lookup_fresh_walkthrough_receipt(
        cfg,
        ws,
        repo=fp0.repo,
        tree_sha=fp0.tree_sha,
        work_id=w_second["item"]["id"],
        now=9134,
    )
    assert valid_second is None and any("rejected" in r.lower() for r in reasons_second)

    # --- R3-5 (P2): Handoff --json catches unicode, quotes, and backslashes in invariant labels ---
    dl_r3 = tmp_path / "r3-denylist.txt"
    dl_r3.write_text(
        'Société Générale\nAcme "Blue" Ledger\nCORP\\finance\n', encoding="utf-8"
    )
    rs_r3 = leak.Ruleset.local(leak.Denylist.load(dl_r3))
    for idx_t, term in enumerate(
        ("Société Générale", 'Acme "Blue" Ledger', "CORP\\finance"), start=1
    ):
        w_t = work.start_work(
            cfg,
            ws,
            writer,
            title=f"Escaped leak {idx_t}",
            offline=True,
            now=9140 + idx_t,
        )
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=w_t["item"]["id"],
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Clean criterion text",
                    "proof_class": "test",
                    "required": True,
                }
            ],
            invariants=[
                {
                    "id": f"INV-{idx_t}",
                    "kind": "range",
                    "label": f"Check {term} total",
                    "field": "m.v",
                    "min": 0,
                }
            ],
            now=9145 + idx_t,
        )
        ho_t = context_pack.build_work_handoff(
            cfg, ws, writer, work_id=w_t["item"]["id"], ruleset=rs_r3, now=9150 + idx_t
        )
        assert (
            ho_t["ok"] is False and ho_t["context"] is None and ho_t["markdown"] == ""
        )

    # --- R3-4 (P2) + P3-6: Multi-repo container migration release without `--sha` & closed-slot no-collision ---
    multi_ws = tmp_path / "multi_r3"
    multi_ws.mkdir()
    be = multi_ws / "backend"
    fe = multi_ws / "frontend"
    _init_repo(be, "main")
    (be / "alembic" / "versions").mkdir(parents=True)
    (be / "alembic" / "versions" / "001_init.py").write_text(
        'revision = "001_init"\ndown_revision = None\n', encoding="utf-8"
    )
    (be / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(be, "add", ".")
    _git(be, "commit", "-q", "-m", "init be")
    _init_repo(fe, "main")
    (fe / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")
    _git(fe, "add", ".")
    _git(fe, "commit", "-q", "-m", "init fe")

    w_multi = work.start_work(
        cfg,
        multi_ws,
        writer,
        title="Cross-repo feature",
        raw_files=["backend/app.py", "frontend/index.ts"],
        offline=True,
        now=9160,
    )
    alloc1 = locks.allocate_migration(
        cfg, multi_ws, writer, slug="first_slot", now=9161
    )
    assert alloc1["ok"] is True
    done_multi = work.done_work(
        cfg,
        multi_ws,
        lead,
        work_id=w_multi["item"]["id"],
        allow_cross_thread=True,
        now=9162,
    )
    assert done_multi["ok"] is True
    assert done_multi["released"]["migrations"] == 1
    assert locks.list_migrations(cfg, multi_ws) == []
    # P3-6: Allocating next slot after previous slot was closed without creating a file on disk MUST NOT crash!
    alloc2 = locks.allocate_migration(
        cfg, multi_ws, writer, slug="second_slot", now=9163
    )
    assert alloc2["ok"] is True and alloc2["revision"] != alloc1["revision"]

    # --- R4 F-1 (P1): Live tree uses --stdin -z AND fails closed (never falls back to HEAD) on git errors ---
    w_f1 = work.start_work(
        cfg,
        ws,
        writer,
        title="F1 fail closed",
        raw_files=["api/summary.py"],
        offline=True,
        now=9170,
    )
    wid_f1 = w_f1["item"]["id"]
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=wid_f1,
        criteria=[
            {
                "code": "AC-1",
                "text": "Unit test executes on clean tree",
                "proof_class": "test",
                "required": True,
            }
        ],
        now=9171,
    )
    rcpt_f1 = _tested_run(
        monkeypatch,
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        targets=["api/summary.py"],
        run_tests=True,
        ok=True,
        sensor_findings=[],
        steps=[{"name": "pytest", "ok": True, "duration_ms": 5.0}],
        duration_ms=8.0,
        now=9172,
    )
    work.record_proof_attempt(
        cfg,
        ws,
        writer,
        work_id=wid_f1,
        criterion_codes=["AC-1"],
        evidence_kind="receipt",
        evidence_ref=rcpt_f1["receipt_id"],
        ok=True,
        now=9173,
    )

    # Simulate git status failure/timeout -> done_work MUST fail closed, NEVER fall back to HEAD!
    def _fail_dirty(_repo: Path) -> tuple[bool, list[str]]:
        return (False, [])

    monkeypatch.setattr(receipts, "_git_all_dirty_paths", _fail_dirty)
    done_f1_err = work.done_work(
        cfg, ws, writer, work_id=wid_f1, require_proof=True, now=9174
    )
    assert done_f1_err["ok"] is False and done_f1_err["certified"] is False
    assert any("live_tree_resolution_failed" in r for r in done_f1_err["reasons"])
    monkeypatch.undo()
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)

    # --- R4 F-2 (P2): Dangling criterion `invariant_id` rejected in define_contract AND fail-closed in matcher ---
    w_f2 = work.start_work(
        cfg, ws, writer, title="F2 dangling inv", offline=True, now=9180
    )
    with pytest.raises(HarnessError) as exc_dang:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=w_f2["item"]["id"],
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Ledger totals reconcile cleanly",
                    "proof_class": "walkthrough",
                    "invariant_id": "INV-9",
                    "required": True,
                }
            ],
            now=9181,
        )
    assert exc_dang.value.code == "invariant_not_found"
    sat_missing_inv, _ = work.walkthrough_satisfies_criterion(
        {
            "walkthrough_id": "wt-dangling",
            "base_url": "http://127.0.0.1:9999",
            "assertions": [{"id": "INV-9", "kind": "dom_present", "ok": True}],
            "steps": [
                {
                    "route": "/dashboard",
                    "final_url": "http://127.0.0.1:9999/dashboard",
                    "ok": True,
                }
            ],
        },
        {"proof_class": "walkthrough", "invariant_id": "INV-9", "route": ""},
        {},
    )
    assert sat_missing_inv is False

    # --- R4 F-3 (P2): Antigravity with unrecognized non-empty model proves no family (never Google-only) ---
    assert (
        receipts.resolve_model_families("antigravity", model="some-unlisted-alias")
        is None
    )
    assert (
        receipts.is_cross_provider_pair(
            "antigravity", "claudeAgent", author_model="MODEL_PLACEHOLDER_M12"
        )
        is False
    )
    assert (
        receipts.is_cross_provider_pair(
            "antigravity", "codex", author_model="MODEL_PLACEHOLDER_M12"
        )
        is False
    )

    # --- R4 P3 residuals: empty DOM dom_absent fails closed, empty tree_sha walkthrough gate fails closed,
    # query_bypass step rejected for bare route, api_calc -> walkthrough rejected for author ---
    empty_dom_res = ui_proof.evaluate_typed_assertions(
        [{"id": "DT-1", "kind": "dom_absent", "label": "Empty DOM", "text": "Legacy"}],
        steps=[{"index": 1, "route": "/dashboard", "action": "goto", "dom": {}}],
        observations=[],
    )
    assert len(empty_dom_res) == 1 and empty_dom_res[0]["ok"] is False

    wt_gate_empty = ui_proof.evaluate_walkthrough_gate(
        cfg, ws, repo_key=fp0.repo, tree_sha="", require_walkthrough=True, now=9185
    )
    assert wt_gate_empty["ok"] is False

    sat_qb, _ = work.walkthrough_satisfies_criterion(
        {
            "walkthrough_id": "wt-qb",
            "base_url": "http://127.0.0.1:9999",
            "assertions": [{"id": "A1", "kind": "dom_present", "ok": True}],
            "steps": [
                {
                    "route": "/dashboard",
                    "final_url": "http://127.0.0.1:9999/dashboard",
                    "ok": True,
                    "query_bypass": True,
                }
            ],
        },
        {"proof_class": "walkthrough", "invariant_id": "", "route": "/dashboard"},
        {},
    )
    assert sat_qb is False

    w_ac_swap = work.start_work(
        cfg, ws, writer, title="F3 api_calc swap", offline=True, now=9186
    )
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=w_ac_swap["item"]["id"],
        criteria=[
            {
                "code": "AC-1",
                "text": "API total calculation verified",
                "proof_class": "api_calc",
                "required": True,
            }
        ],
        now=9187,
    )
    with pytest.raises(HarnessError) as exc_ac_wt:
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=w_ac_swap["item"]["id"],
            criteria=[
                {
                    "code": "AC-1",
                    "text": "API total calculation verified",
                    "proof_class": "walkthrough",
                    "required": True,
                }
            ],
            now=9188,
        )
    assert exc_ac_wt.value.code == "contract_weakening_rejected"

    # --- R5 P2: Query-string / fragment variants MUST NOT certify bare-route criteria or bare-route invariants
    # (covering goto+dom_check, goto+reload, bare-route DOM invariant filter, and visual capture with query_bypass) ---
    for action_step in ("dom_check", "reload"):
        sat_q_step, _ = work.walkthrough_satisfies_criterion(
            {
                "walkthrough_id": f"wt-q-{action_step}",
                "assertions": [{"id": "A1", "kind": "dom_present", "ok": True}],
                "steps": [
                    {
                        "action": "goto",
                        "route": "/dashboard",
                        "final_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                        "query_bypass": True,
                        "ok": True,
                    },
                    {
                        "action": action_step,
                        "route": "/dashboard",
                        "final_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                        "query_bypass": False,
                        "ok": True,
                    },
                ],
            },
            {"proof_class": "walkthrough", "invariant_id": "", "route": "/dashboard"},
            {},
        )
        assert sat_q_step is False

    # Invariant scoped to bare `/dashboard` must NOT pass on `?view=legacy` step!
    inv_q_res = ui_proof.evaluate_typed_assertions(
        [
            {
                "id": "INV-BARE",
                "kind": "dom_present",
                "label": "Bare dashboard view",
                "route": "/dashboard",
                "selector": ".ready",
            }
        ],
        steps=[
            {
                "index": 1,
                "action": "dom_check",
                "route": "/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                "query_bypass": False,
                "selector_counts": {".ready": 1},
                "dom": {},
            }
        ],
        observations=[],
    )
    assert len(inv_q_res) == 1 and inv_q_res[0]["ok"] is False

    # Visual capture with query_bypass=True or `?view=legacy` MUST NOT certify a bare `/dashboard` visual criterion!
    w_vis_q = work.start_work(
        cfg,
        ws,
        writer,
        title="R5 visual query bypass",
        raw_files=["api/summary.py"],
        offline=True,
        now=9190,
    )
    work.define_contract(
        cfg,
        ws,
        writer,
        work_id=w_vis_q["item"]["id"],
        criteria=[
            {
                "code": "AC-1",
                "text": "Bare dashboard matches spec",
                "proof_class": "visual",
                "route": "/dashboard",
                "required": True,
            }
        ],
        now=9191,
    )
    vis_q = receipts.save_visual_receipt(
        cfg,
        ws,
        writer,
        fingerprint=fp0,
        base_url="http://127.0.0.1:9999",
        routes=["/dashboard"],
        captures=[
            {
                "route": "/dashboard",
                "viewport": "1280x720",
                "requested_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                "final_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                "query_bypass": True,
                "ok": True,
                "status_code": 200,
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "1280x720",
                        "path": str(wpng),
                        "sha256": wsha,
                    }
                ],
            }
        ],
        ok=True,
        author_provider="antigravity",
        now=9192,
    )
    with pytest.raises(HarnessError) as exc_vq:
        work.record_proof_attempt(
            cfg,
            ws,
            writer,
            work_id=w_vis_q["item"]["id"],
            criterion_codes=["AC-1"],
            evidence_kind="visual",
            evidence_ref=vis_q["visual_id"],
            ok=True,
            now=9193,
        )
    assert exc_vq.value.code == "visual_receipt_incomplete"

    # R5 P3: Replacing a tracked directory with a file or symlink resolves live tree cleanly without false block!
    df_repo = tmp_path / "df_replace_repo"
    _init_repo(df_repo, "main")
    (df_repo / "sub").mkdir()
    (df_repo / "sub" / "item.txt").write_text("inside\n", encoding="utf-8")
    _git(df_repo, "add", ".")
    _git(df_repo, "commit", "-q", "-m", "init dir")
    (df_repo / "sub" / "item.txt").unlink()
    (df_repo / "sub").rmdir()
    (df_repo / "sub").write_text("now a file\n", encoding="utf-8")
    _, sha_file, _ = receipts.workspace_live_repo_trees(df_repo)
    assert len(sha_file) == 40
    (df_repo / "sub").unlink()
    os.symlink("target.txt", df_repo / "sub")
    _, sha_sym, _ = receipts.workspace_live_repo_trees(df_repo)
    assert len(sha_sym) == 40 and sha_sym != sha_file

    # R6 P3-4: Replacing tracked directory with symlink to a real directory holding same filenames!
    (df_repo / "sub").unlink()
    (df_repo / "sub2").mkdir()
    (df_repo / "sub2" / "item.txt").write_text("inside\n", encoding="utf-8")
    os.symlink("sub2", df_repo / "sub")
    _, sha_dir_sym, _ = receipts.workspace_live_repo_trees(df_repo)
    assert len(sha_dir_sym) == 40
    # Verify exact equality against independent `git add -A && git write-tree` ground truth!
    _git(df_repo, "add", "-A")
    ground_truth_tree = _git(df_repo, "write-tree")
    assert sha_dir_sym == ground_truth_tree

    # R6 P3-3 + R7 F3: Non-DOM invariants scoped to `/dashboard` fail specifically on route check (not missing fields)!
    non_dom_q = ui_proof.evaluate_typed_assertions(
        [
            {
                "id": "PART-ROUTE",
                "kind": "partition",
                "label": "Scoped partition",
                "route": "/dashboard",
                "total": "m.total",
                "parts": ["m.a", "m.b"],
            },
            {
                "id": "EQ-ROUTE",
                "kind": "equals",
                "label": "Scoped equals",
                "route": "/dashboard",
                "field": "m.total",
                "expected": 10,
            },
        ],
        steps=[
            {
                "index": 1,
                "action": "goto",
                "route": "/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard?view=legacy",
                "query_bypass": True,
                "ok": True,
            }
        ],
        observations=[{"name": "m", "fields": {"total": 10, "a": 6, "b": 4}}],
        base_url="http://127.0.0.1:9999",
    )
    assert all(
        (not r["ok"]) and "required route" in r["reason"].lower() for r in non_dom_q
    ), non_dom_q
    # Same inputs on a valid bare `/dashboard` step PASS (proving the route check is non-vacuous)!
    non_dom_ok = ui_proof.evaluate_typed_assertions(
        [
            {
                "id": "PART-ROUTE",
                "kind": "partition",
                "label": "Scoped partition",
                "route": "/dashboard",
                "total": "m.total",
                "parts": ["m.a", "m.b"],
            },
            {
                "id": "EQ-ROUTE",
                "kind": "equals",
                "label": "Scoped equals",
                "route": "/dashboard",
                "field": "m.total",
                "expected": 10,
            },
        ],
        steps=[
            {
                "index": 1,
                "action": "goto",
                "route": "/dashboard",
                "final_url": "http://127.0.0.1:9999/dashboard",
                "query_bypass": False,
                "ok": True,
            }
        ],
        observations=[{"name": "m", "fields": {"total": 10, "a": 6, "b": 4}}],
        base_url="http://127.0.0.1:9999",
    )
    assert all(r["ok"] for r in non_dom_ok), non_dom_ok

    # R8 LOW-3 + P3-2: Direct table-driven unit tests pinning `receipts.verified_step_route`!
    base_u = "http://127.0.0.1:3000"
    for entry_case, b_url, req_bare, allow_att, expected_r in (
        # Valid bare HTTP(S) & default-port equivalence
        (
            {"route": "/dashboard", "final_url": "http://127.0.0.1:3000/dashboard"},
            base_u,
            True,
            False,
            "/dashboard",
        ),
        (
            {"route": "/dash", "final_url": "http://example.com:80/dash"},
            "http://example.com",
            True,
            False,
            "/dash",
        ),
        (
            {"route": "/dash", "final_url": "https://example.com/dash"},
            "https://example.com:443",
            True,
            False,
            "/dash",
        ),
        # Non-HTTP(S) / empty / malformed final_url MUST return "" (never fall back to declared `route`!)
        (
            {"route": "/", "final_url": "chrome-error://chromewebdata/"},
            base_u,
            True,
            False,
            "",
        ),
        ({"route": "/en", "final_url": "about:blank"}, base_u, True, False, ""),
        (
            {"route": "/dash", "final_url": "blob:https://example.com/1"},
            base_u,
            True,
            False,
            "",
        ),
        ({"route": "/dash", "final_url": ""}, base_u, True, False, ""),
        # Origin mismatch against base_url MUST return ""!
        (
            {"route": "/dashboard", "final_url": "http://127.0.0.1:4000/dashboard"},
            base_u,
            True,
            False,
            "",
        ),
        (
            {"route": "/dashboard", "final_url": "https://127.0.0.1:3000/dashboard"},
            base_u,
            True,
            False,
            "",
        ),
        # Declared != final pathname MUST return ""!
        (
            {"route": "/dashboard", "final_url": "http://127.0.0.1:3000/other"},
            base_u,
            True,
            False,
            "",
        ),
        # Query / fragment / semicolon / query_bypass rejected when require_bare=True
        (
            {"route": "/dashboard", "final_url": "http://127.0.0.1:3000/dashboard?v=1"},
            base_u,
            True,
            False,
            "",
        ),
        (
            {
                "route": "/dashboard",
                "requested_url": "http://127.0.0.1:3000/dashboard#old",
                "final_url": "http://127.0.0.1:3000/dashboard",
            },
            base_u,
            True,
            False,
            "",
        ),
        (
            {
                "route": "/dashboard",
                "final_url": "http://127.0.0.1:3000/dashboard",
                "query_bypass": True,
            },
            base_u,
            True,
            False,
            "",
        ),
        # Attached relative visual capture honored ONLY when allow_attached_relative=True & source=='attach'
        (
            {
                "source": "attach",
                "route": "/dashboard",
                "requested_url": "/dashboard",
                "final_url": "/dashboard",
            },
            "",
            True,
            True,
            "/dashboard",
        ),
        (
            {
                "source": "attach",
                "route": "/dashboard",
                "requested_url": "/dashboard",
                "final_url": "/dashboard",
            },
            "",
            True,
            False,
            "",
        ),
    ):
        assert (
            receipts.verified_step_route(
                entry_case,
                base_url=b_url,
                require_bare=req_bare,
                allow_attached_relative=allow_att,
            )
            == expected_r
        ), (entry_case, expected_r)

    # Criterion-level guard: even a forged `ok: True` step with `chrome-error://` and `route: "/"` is REJECTED!
    sat_forged_err, _ = work.walkthrough_satisfies_criterion(
        {
            "walkthrough_id": "wt-forged-err",
            "base_url": base_u,
            "assertions": [{"id": "A1", "kind": "dom_present", "ok": True}],
            "steps": [
                {
                    "route": "/",
                    "final_url": "chrome-error://chromewebdata/",
                    "ok": True,
                }
            ],
        },
        {"proof_class": "walkthrough", "invariant_id": "", "route": "/"},
        {},
    )
    assert sat_forged_err is False


def test_claude_fable_r6_live_chrome_bare_route_and_query_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drive real sandboxed host Chrome to verify route spoofing, query bypass, replaceState, chrome-error, about:blank, and cross-origin rejection."""
    rt = ui_proof.probe_browser_runtime()
    if not rt["ready"]:
        pytest.skip(f"Browser runtime unavailable: {rt['reason']}")

    cfg = _cfg(tmp_path)
    ws = tmp_path / "r6_chrome_ws"
    _make_demo_app_repo(ws)
    monkeypatch.setattr(colophon_tickets, "whoami", _offline_whoami)
    writer = radar.Actor("t-r6-writer", "antigravity", True)

    class _ForeignHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            raw = b"<html><body><main id='foreign-dash'>Foreign Dashboard</main></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    foreign_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ForeignHandler)
    foreign_port = foreign_srv.server_address[1]
    foreign_base = f"http://127.0.0.1:{foreign_port}"
    t_for = threading.Thread(target=foreign_srv.serve_forever, daemon=True)
    t_for.start()

    class _R6Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path.startswith("/dashboard?view=legacy"):
                html = "<html><body><main id='legacy'>LEGACY VIEW</main></body></html>"
            elif self.path == "/dashboard":
                html = (
                    "<html><body><main id='bare'>New default view</main></body></html>"
                )
            elif self.path.startswith("/strip?view=legacy"):
                html = (
                    "<html><body><main id='stripped'>LEGACY STRIPPED</main>"
                    "<script>history.replaceState({}, '', '/strip');</script>"
                    "</body></html>"
                )
            elif self.path == "/strip":
                html = (
                    "<html><body><main id='bare-strip'>Clean strip</main></body></html>"
                )
            elif self.path.startswith("/srv?view=legacy"):
                self.send_response(302)
                self.send_header("Location", "/srv")
                self.send_header("Set-Cookie", "view=legacy; Path=/")
                self.end_headers()
                return
            elif self.path == "/srv":
                cookie = self.headers.get("Cookie", "")
                if "view=legacy" in cookie:
                    html = "<html><body><main id='srv-legacy'>SRV LEGACY</main></body></html>"
                else:
                    html = "<html><body><main id='srv-clean'>SRV CLEAN</main></body></html>"
            else:
                html = (
                    "<html><body><main id='other'>Other page</main>"
                    "<a id='ext-blocked' href='http://198.51.100.1/'>Blocked external</a>"
                    "<a id='click-strip' href='/strip?view=legacy'>Legacy click</a>"
                    "<a id='click-srv-302' href='/srv?view=legacy'>302 Legacy click</a>"
                    f"<a id='foreign-link' href='{foreign_base}/dashboard'>Foreign dash</a>"
                    "</body></html>"
                )
            raw = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _R6Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Spoofed non-goto route (`goto /other` + `dom_check` declaring `route: /dashboard`) MUST fail!
        w_spoof = work.start_work(
            cfg,
            ws,
            writer,
            title="R6 spoof route",
            raw_files=["api/summary.py"],
            offline=True,
            now=9200,
        )
        wid_s = w_spoof["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_s,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Dashboard bare view renders",
                    "proof_class": "walkthrough",
                    "route": "/dashboard",
                    "required": True,
                }
            ],
            now=9201,
        )
        res_spoof = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_s,
            steps_spec=[
                {"action": "goto", "route": "/other"},
                {"action": "dom_check", "route": "/dashboard"},
            ],
            assertions_spec=[
                {
                    "id": "A-OTHER",
                    "kind": "dom_present",
                    "label": "Check dashboard",
                    "route": "/dashboard",
                    "selector": "#other",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9202,
        )
        assert res_spoof["ok"] is False
        assert res_spoof["receipt"]["steps"][1]["route"] == "/other"
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_s, require_proof=True, now=9203
            )["ok"]
            is False
        )

        # 2. `goto /dashboard?view=legacy` (allow_query=True) + `dom_check` + `reload`: ALL steps flagged query_bypass!
        res_q = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_s,
            steps_spec=[
                {
                    "action": "goto",
                    "route": "/dashboard?view=legacy",
                    "allow_query": True,
                },
                {"action": "dom_check"},
                {"action": "reload"},
            ],
            assertions_spec=[
                {
                    "id": "A-LEG",
                    "kind": "dom_present",
                    "label": "Legacy",
                    "selector": "#legacy",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9204,
        )
        assert all(s["query_bypass"] is True for s in res_q["receipt"]["steps"])
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_s, require_proof=True, now=9205
            )["ok"]
            is False
        )

        # 3. `goto /strip?view=legacy` where app strips query via history.replaceState + `dom_check`:
        # step 2 MUST STILL carry query_bypass=True and NEVER certify bare `/strip`!
        w_strip = work.start_work(
            cfg,
            ws,
            writer,
            title="R6 replaceState strip",
            raw_files=["api/summary.py"],
            offline=True,
            now=9210,
        )
        wid_st = w_strip["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_st,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Bare strip route renders cleanly",
                    "proof_class": "walkthrough",
                    "route": "/strip",
                    "required": True,
                }
            ],
            now=9211,
        )
        res_strip = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_st,
            steps_spec=[
                {"action": "goto", "route": "/strip?view=legacy", "allow_query": True},
                {"action": "dom_check"},
            ],
            assertions_spec=[
                {
                    "id": "A-STR",
                    "kind": "dom_present",
                    "label": "Stripped",
                    "selector": "#stripped",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9212,
        )
        assert all(s["query_bypass"] is True for s in res_strip["receipt"]["steps"])
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_st, require_proof=True, now=9213
            )["ok"]
            is False
        )

        # 4. R7 F2: Click navigating to `/strip?view=legacy` (app strips query) MUST flag query_bypass=True!
        res_click_strip = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_st,
            steps_spec=[
                {"action": "goto", "route": "/other"},
                {"action": "click", "selector": "#click-strip"},
            ],
            assertions_spec=[
                {
                    "id": "A-STR2",
                    "kind": "dom_present",
                    "label": "Stripped after click",
                    "selector": "#stripped",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9214,
        )
        assert res_click_strip["receipt"]["steps"][1]["query_bypass"] is True
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_st, require_proof=True, now=9215
            )["ok"]
            is False
        )

        # 5. R7 F1: Click to blocked external URL (`chrome-error://chromewebdata/`) MUST fail & persist route=""!
        w_root = work.start_work(
            cfg,
            ws,
            writer,
            title="R7 root chrome-error",
            raw_files=["api/summary.py"],
            offline=True,
            now=9220,
        )
        wid_root = w_root["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_root,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Root homepage renders cleanly",
                    "proof_class": "walkthrough",
                    "route": "/",
                    "required": True,
                }
            ],
            now=9221,
        )
        res_err = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_root,
            steps_spec=[
                {"action": "goto", "route": "/other"},
                {"action": "click", "selector": "#ext-blocked"},
            ],
            assertions_spec=[
                {
                    "id": "A-BODY",
                    "kind": "dom_present",
                    "label": "Body",
                    "selector": "body",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9222,
        )
        assert res_err["ok"] is False
        assert res_err["receipt"]["steps"][1]["route"] == ""
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_root, require_proof=True, now=9223
            )["ok"]
            is False
        )

        # 6. R7 F1: Single `dom_check` with no `goto` (`about:blank`) MUST fail & persist route="" (never match `/[locale]`)!
        w_blank = work.start_work(
            cfg,
            ws,
            writer,
            title="R7 about:blank",
            raw_files=["api/summary.py"],
            offline=True,
            now=9230,
        )
        wid_blank = w_blank["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_blank,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Localized page renders cleanly",
                    "proof_class": "walkthrough",
                    "route": "/[locale]",
                    "required": True,
                }
            ],
            now=9231,
        )
        res_blank = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_blank,
            steps_spec=[{"action": "dom_check"}],
            assertions_spec=[
                {
                    "id": "A-B",
                    "kind": "dom_present",
                    "label": "Body",
                    "selector": "body",
                }
            ],
            viewport="1280x720",
            wait_ms=50,
            author_provider="antigravity",
            now=9232,
        )
        assert res_blank["ok"] is False
        assert res_blank["receipt"]["steps"][0]["route"] == ""
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_blank, require_proof=True, now=9233
            )["ok"]
            is False
        )

        # 7. R7 F1: Cross-origin click to a second origin in `[ui].allowed_origins` MUST fail & persist route=""!
        (ws / ".harness.toml").write_text(
            f'[ui]\nallowed_origins = ["{base}", "{foreign_base}"]\n',
            encoding="utf-8",
        )
        res_for = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_s,
            steps_spec=[
                {"action": "goto", "route": "/other"},
                {"action": "click", "selector": "#foreign-link"},
            ],
            assertions_spec=[
                {
                    "id": "A-FD",
                    "kind": "dom_present",
                    "label": "Foreign dash",
                    "selector": "#foreign-dash",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9240,
        )
        assert res_for["ok"] is False
        assert res_for["receipt"]["steps"][1]["route"] == ""
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_s, require_proof=True, now=9241
            )["ok"]
            is False
        )

        # 8. R8 P3-1: Server-side 302 stripping `?view=legacy` during click MUST flag query_bypass=True!
        w_srv = work.start_work(
            cfg,
            ws,
            writer,
            title="R8 302 query strip",
            raw_files=["api/summary.py"],
            offline=True,
            now=9245,
        )
        wid_srv = w_srv["item"]["id"]
        work.define_contract(
            cfg,
            ws,
            writer,
            work_id=wid_srv,
            criteria=[
                {
                    "code": "AC-1",
                    "text": "Bare /srv view renders cleanly",
                    "proof_class": "walkthrough",
                    "route": "/srv",
                    "required": True,
                }
            ],
            now=9246,
        )
        res_srv = ui_proof.capture_walkthrough_proof(
            cfg,
            ws,
            writer,
            base_url=base,
            work_id=wid_srv,
            steps_spec=[
                {"action": "goto", "route": "/other"},
                {"action": "click", "selector": "#click-srv-302"},
            ],
            assertions_spec=[
                {
                    "id": "A-SRV",
                    "kind": "dom_present",
                    "label": "Srv view",
                    "route": "/srv",
                    "selector": "#srv-legacy",
                }
            ],
            viewport="1280x720",
            wait_ms=100,
            author_provider="antigravity",
            now=9247,
        )
        assert res_srv["receipt"]["steps"][1]["query_bypass"] is True
        assert (
            work.evaluate_completion_decision(
                cfg, ws, writer, work_id=wid_srv, require_proof=True, now=9248
            )["ok"]
            is False
        )
    finally:
        server.shutdown()
        server.server_close()
        foreign_srv.shutdown()
        foreign_srv.server_close()


def test_deployment_cannot_certify_without_landed_expectation(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "repo"
    _make_demo_app_repo(ws)
    (ws / ".harness.toml").write_text(
        '[ui]\nbase_url = "https://app.example.test/store"\n'
    )
    actor = radar.Actor("writer", "codex", True)
    wid = work.start_work(cfg, ws, actor, title="Deploy change", offline=True)["item"][
        "id"
    ]
    parent = _git(ws, "rev-parse", "HEAD")
    (ws / "app.txt").write_text("candidate")
    _git(ws, "add", "app.txt")
    _git(ws, "commit", "-qm", "Candidate")
    landed = _git(ws, "rev-parse", "HEAD")
    fp = receipts.compute_tree_fingerprint(ws, ["app.txt"])
    image = tmp_path / "evidence.png"
    image.write_bytes(_make_valid_png(2, 2))
    rec = receipts.save_walkthrough_receipt(
        cfg,
        ws,
        actor,
        work_id=wid,
        fingerprint=fp,
        base_url="https://app.example.test/store",
        routes=["/"],
    )
    original = receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=rec["walkthrough_id"],
        steps=[
            {
                "ok": True,
                "route": "/",
                "screenshots": [
                    {
                        "kind": "fold",
                        "viewport": "2x2",
                        "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                        "path": str(image),
                    }
                ],
            }
        ],
        observations=[],
        assertions=[{"id": "total", "ok": True}],
        ok=True,
        deployed_frontend_sha=parent,
    )

    def decide(**kwargs: Any) -> dict[str, Any]:
        return work.evaluate_completion_decision(
            cfg,
            ws,
            actor,
            work_id=wid,
            subject=work.CloseSubject(fp.repo, fp.tree_sha, fp.repo_trees),
            require_walkthrough=True,
            **kwargs,
        )

    def deployed(commit: str) -> dict[str, Any]:
        """The gate, where this commit must be shown deployed."""
        return ui_proof.evaluate_walkthrough_gate(
            cfg,
            ws,
            repo_key=fp.repo,
            tree_sha=fp.tree_sha,
            work_id=wid,
            require_walkthrough=True,
            tree_commits={fp.repo: commit},
            require_deployed=[fp.repo],
        )

    assert not decide(expected_frontend_sha=landed)["ok"]
    assert not decide()["certified_eligible"]
    assert not deployed(landed)["ok"]
    assert deployed(parent)["ok"]
    policy = ws / ".harness.toml"
    policy.write_text('[ui]\nbase_url = "https://APP.example.test:443/store/"\n')
    assert deployed(parent)["ok"]
    policy.write_text('[ui]\nbase_url = "https://app.example.test/other"\n')
    mismatch = deployed(parent)
    assert not mismatch["ok"] and "deployment_base_mismatch" in mismatch["reasons"][0]
    policy.write_text("[ui]\n")
    missing = deployed(parent)
    assert not missing["ok"] and "[ui].base_url" in missing["reasons"][0]

    # Legacy captures can have an empty recorded base, even with an observed revision.
    policy.write_text('[ui]\nbase_url = "https://app.example.test/store"\n')
    legacy = receipts.save_walkthrough_receipt(
        cfg, ws, actor, work_id=wid, fingerprint=fp, base_url="", routes=["/"]
    )
    receipts.finalize_walkthrough_receipt(
        cfg,
        ws,
        walkthrough_id=legacy["walkthrough_id"],
        steps=original["steps"],
        observations=[],
        assertions=original["assertions"],
        ok=True,
        deployed_frontend_sha=parent,
    )
    empty = deployed(parent)
    assert not empty["ok"] and "deployment_base_mismatch" in empty["reasons"][0]


def test_deployment_mapping_and_missing_roles() -> None:
    expected = {"web": "a" * 40, "api": "b" * 40}
    observed = {
        "repo": "web",
        "deployed_frontend_sha": "a" * 40,
        "deployed_backend_sha": "b" * 40,
    }
    roles = {"frontend_repo": "web", "backend_repo": "api"}
    matches, errors = receipts.deployment_matches(observed, expected, **roles)
    assert not errors
    assert {role: (m["match"], m["length"]) for role, m in matches.items()} == {
        "frontend": ("full", 40),
        "backend": ("full", 40),
    }
    assert receipts.deployment_matches(observed, expected)[1]
    assert receipts.deployment_matches(
        observed, expected, frontend_repo="api", backend_repo="web"
    )[1]
    for bad in ("", "b" * 6, "b" * 7, "b" * 39, "invalid", "a" * 40, "b" * 41):
        assert receipts.deployment_matches(
            {**observed, "deployed_backend_sha": bad}, expected, **roles
        )[1]
    assert receipts.deployment_matches(observed, {"web": "a" * 7}, **roles)[1]
    assert not receipts.sha_matches("abc", "abc")
    assert not receipts.sha_matches("not-hex", "not-hex")
    assert receipts.sha_matches("a" * 7, "a" * 40)
