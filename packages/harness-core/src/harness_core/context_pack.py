"""Structural Context Pack & Clean Context-Reset Handoff (`harness work context` / `handoff`).

Gives Claude (Fable 5.2 / Opus 5.5), Codex (GPT-6.3 Astra), and Antigravity instant
cross-repository architectural visibility in a compact ~1,500-2,500 token map so agents
stay in the "Smart Zone" instead of burning 40+ turns on naive grepping:
- Loads selected repository source snapshots once and shares them across route, schema,
  and caller analyses (while UI impact and blob-SHA symbol outlines stay scoped to targets).
- Caches per-file AST symbol summaries in SQLite keyed by `(repo_key, rel_path, blob_sha256,
  parser_version)` so dirty, untracked, and deleted working-tree files stay exact.
- Surfaces the active immutable work contract (generation, unresolved required criteria,
  typed invariants, approved references — zero raw prompt replay), affected UI routes +
  query-param traps + configured design specs, mounted backend handlers + payload schemas,
  direct callers, mapped tests, architecture docs, known evidence gaps, and ranked next
  `file:line` pointers.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, Literal, cast

from harness_core import (
    consult,
    files,
    leak,
    paths,
    radar,
    receipts,
    routes,
    ui_proof,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan

_PARSER_VERSION: Final = "v1"
_MAX_CACHE_ROWS: Final = 20_000
_TS_SYMBOL_RE: Final = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

_CACHE_DDL: Final = """
CREATE TABLE IF NOT EXISTS file_symbols(
  repo_key TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  blob_sha TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  symbols_json TEXT NOT NULL DEFAULT '[]',
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(repo_key, rel_path, blob_sha, parser_version)
) STRICT;
CREATE INDEX IF NOT EXISTS file_symbols_time ON file_symbols(updated_at);
"""


def _cache_db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "context-cache" / (radar.workspace_id(workspace) + ".sqlite3")


@contextmanager
def _open_cache_db(
    config: paths.HarnessPaths, workspace: Path, *, write: bool = False
) -> Any:
    path = _cache_db_path(config, workspace)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=3.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=3000")
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_CACHE_DDL)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def _extract_symbols(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Extract top-level exported symbols (`name`, `kind`, `line`) without importing target code."""
    out: list[dict[str, Any]] = []
    low = rel_path.lower()
    if low.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    out.append(
                        {"name": node.name, "kind": "func", "line": int(node.lineno)}
                    )
            elif isinstance(node, ast.ClassDef):
                if not node.name.startswith("_"):
                    out.append(
                        {"name": node.name, "kind": "class", "line": int(node.lineno)}
                    )
            if len(out) >= 24:
                break
        return out
    if low.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):
        for m in _TS_SYMBOL_RE.finditer(text):
            line_no = text.count("\n", 0, m.start()) + 1
            out.append({"name": m.group(1), "kind": "export", "line": line_no})
            if len(out) >= 24:
                break
    return out


def cached_file_facts(
    config: paths.HarnessPaths,
    workspace: Path,
    file_entries: Sequence[tuple[str, str, str]],  # (repo_key, rel_path, source_text)
    *,
    parser_version: str,
    extract: Callable[[str, str], list[dict[str, Any]]],
    now: int | None = None,
    read_only: bool = False,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Batch-read and batch-write file facts keyed by parser, path and blob SHA-256."""
    if not file_entries:
        return {}
    ts = int(time.time()) if now is None else now
    digests: dict[tuple[str, str], tuple[str, str]] = {}
    for repo_key, rel_path, text in file_entries:
        sha = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:32]
        digests[(repo_key, rel_path)] = (sha, text)

    results: dict[tuple[str, str], list[dict[str, Any]]] = {}
    lookup_keys = [
        {"repo_key": rk, "rel_path": rp, "blob_sha": sha}
        for (rk, rp), (sha, _) in digests.items()
    ]

    try:
        with _open_cache_db(config, workspace, write=False) as ro:
            if ro is not None:
                rows = ro.execute(
                    """SELECT fs.repo_key, fs.rel_path, fs.blob_sha, fs.symbols_json
                       FROM json_each(?) j
                       CROSS JOIN file_symbols fs
                         ON fs.repo_key = json_extract(j.value, '$.repo_key')
                        AND fs.rel_path = json_extract(j.value, '$.rel_path')
                        AND fs.blob_sha = json_extract(j.value, '$.blob_sha')
                       WHERE fs.parser_version = ?""",
                    (json.dumps(lookup_keys, separators=(",", ":")), parser_version),
                ).fetchall()
                for r in rows:
                    results[(str(r["repo_key"]), str(r["rel_path"]))] = cast(
                        list[dict[str, Any]], json.loads(str(r["symbols_json"]))
                    )
    except sqlite3.Error:
        pass

    misses: list[dict[str, Any]] = []
    for (rk, rp), (sha, text) in digests.items():
        if (rk, rp) in results:
            continue
        syms = extract(rp, text)
        results[(rk, rp)] = syms
        if read_only:
            continue
        misses.append(
            {
                "repo_key": rk,
                "rel_path": rp,
                "blob_sha": sha,
                "symbols_json": json.dumps(syms, separators=(",", ":")),
            }
        )

    if misses:
        try:
            with _open_cache_db(config, workspace, write=True) as rw:
                assert rw is not None
                rw.execute(
                    """INSERT OR REPLACE INTO file_symbols(
                         repo_key, rel_path, blob_sha, parser_version, symbols_json, updated_at
                       )
                       SELECT json_extract(j.value, '$.repo_key'),
                              json_extract(j.value, '$.rel_path'),
                              json_extract(j.value, '$.blob_sha'),
                              ?,
                              json_extract(j.value, '$.symbols_json'),
                              ?
                       FROM json_each(?) AS j""",
                    (
                        parser_version,
                        ts,
                        json.dumps(misses, separators=(",", ":")),
                    ),
                )
                cnt_row = rw.execute("SELECT COUNT(*) FROM file_symbols").fetchone()
                if cnt_row is not None and int(cnt_row[0]) > _MAX_CACHE_ROWS:
                    rw.execute(
                        """DELETE FROM file_symbols WHERE rowid IN (
                             SELECT rowid FROM file_symbols ORDER BY updated_at ASC LIMIT ?
                           )""",
                        (int(cnt_row[0]) - _MAX_CACHE_ROWS,),
                    )
        except sqlite3.Error, OSError:
            pass
    return results


@workspace_policy.only_shows()
def build_work_context(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    raw_targets: Sequence[str] = (),
    route_filter: str = "",
    work_id: str = "",
    include_remote_specs: bool = False,
    full: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Assemble a compact Structural Context Pack for any provider (Claude, Codex, Antigravity)."""
    t0 = time.monotonic()
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now

    # 1. Resolve active work contract & approved references (read-only, zero raw prompt replay).
    contract_spec: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    undecided = ""
    active_item: dict[str, Any] | None = None
    try:
        contract_spec = work.get_contract_spec(
            config, ws, actor, work_id=work_id, now=ts
        )
        active_item = cast(dict[str, Any], contract_spec["item"])
        # Whether a close would pass is a decision, also where it is only shown.
        workspace_policy.settled(ws)
        decision = work.evaluate_completion_decision(
            config,
            ws,
            actor,
            work_id=str(active_item["id"]),
            allow_cross_thread=True,
            now=ts,
        )
    except workspace_policy.InDoubt as exc:
        undecided = f"Nobody can say whether a close would pass. {exc.said}"
    except HarnessError, sqlite3.Error:
        contract_spec = None
        decision = None

    # 2. Resolve target file paths (explicit targets > active work files > thread Radar claims > dirty files).
    norm_targets: list[str] = []
    route_queries: list[str] = []
    if route_filter.strip():
        route_queries.append(route_filter.strip())
    for raw in raw_targets:
        s = raw.strip()
        if not s:
            continue
        if s.startswith("/") and not Path(s).exists():
            route_queries.append(s)
            continue
        norm = radar.normalize_claim_path(ws, s)
        if norm and norm not in norm_targets:
            norm_targets.append(norm)

    if not norm_targets and active_item is not None:
        for f in cast(list[str], active_item.get("files", [])):
            if f not in norm_targets:
                norm_targets.append(f)
    if not norm_targets:
        claims, _ = radar.active_claims(config, ws)
        norm_targets = radar.owned_paths(claims, radar.actor_ids(actor))

    # 3. Shared repository source snapshot reused across route, schema, and caller analyses.
    snapshot = routes.load_workspace_source_snapshot(ws, include_schemas=True)

    # Filter routes cleanly by route query or target file stems.
    eff_route_filter = route_queries[0] if route_queries else ""
    route_scan = routes.scan_routes(
        ws,
        filter_text=eff_route_filter,
        include_schema=True,
        preloaded_sources=snapshot,
    )
    all_routes = cast(list[dict[str, Any]], route_scan.get("routes", []))
    target_stems = {Path(t).stem.lower() for t in norm_targets if Path(t).stem}
    relevant_backend_routes: list[dict[str, Any]] = []
    for r_entry in all_routes:
        if str(r_entry.get("method", "")).upper() == "PAGE":
            continue
        if eff_route_filter:
            relevant_backend_routes.append(r_entry)
        elif target_stems:
            rf = str(r_entry.get("file", "")).lower()
            rp = str(r_entry.get("path", "")).lower()
            if any(
                t.lower().endswith(rf) or rf.endswith(t.lower()) for t in norm_targets
            ) or any(stem in rp for stem in target_stems if len(stem) >= 4):
                relevant_backend_routes.append(r_entry)
    max_routes = 40 if full else 12
    relevant_backend_routes = relevant_backend_routes[:max_routes]

    # 4. UI impact, default-view query-param traps, and configured Colophon specs (static-first!).
    ui_impact: dict[str, Any] = (
        ui_proof.analyze_ui_impact(ws, norm_targets)
        if norm_targets
        else {
            "ui_files_changed": [],
            "affected_routes": [],
            "default_capture_routes": [],
            "dynamic_routes": [],
            "default_view_traps": [],
        }
    )
    capture_routes = cast(list[str], ui_impact.get("default_capture_routes", []))
    spec_query_routes = list(capture_routes)
    for rq in route_queries:
        if rq.startswith("/") and rq not in spec_query_routes:
            spec_query_routes.append(rq)
    design_specs = ui_proof.discover_design_specs(
        ws,
        routes_list=spec_query_routes,
        include_remote=include_remote_specs,
    )

    # 5. Architecture docs, direct callers, and mapped tests (reusing consult helpers).
    review_ctx = consult.gather_review_context(
        ws, norm_targets, max_doc_chars=1200 if not full else 3200
    )

    # 6. Cached AST symbol outline for target files (keyed by content blob SHA-256!).
    sym_inputs: list[tuple[str, str, str]] = []
    repos_disc = sorted(
        radar.discover_repos(ws), key=lambda p: len(p.parts), reverse=True
    )
    for rel in norm_targets[: (30 if full else 12)]:
        full_p = ws / rel
        if not full_p.is_file() or full_p.is_symlink():
            continue
        owner_repo = ws
        for r in repos_disc:
            try:
                full_p.resolve().relative_to(r)
                owner_repo = r
                break
            except ValueError:
                continue
        r_key = receipts.canonical_repo_key(owner_repo, ws)
        r_rel = full_p.resolve().relative_to(owner_repo).as_posix()
        try:
            text = full_p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sym_inputs.append((r_key, r_rel, text))
    sym_map = cached_file_facts(
        config,
        ws,
        sym_inputs,
        parser_version=_PARSER_VERSION,
        extract=_extract_symbols,
        now=ts,
    )
    symbol_entries = [
        {"repo": rk, "file": rp, "symbols": syms[:10]}
        for (rk, rp), syms in sorted(sym_map.items())
        if syms
    ]

    # 7. Evidence status & gaps (verification, visual proof, walkthrough proof, review).
    evidence_gaps: list[str] = []
    latest_visual: dict[str, Any] | None = None
    latest_walkthrough: dict[str, Any] | None = None
    fp = receipts.compute_tree_fingerprint(ws, norm_targets) if norm_targets else None
    if fp is not None:
        latest_visual = receipts.latest_visual_receipt(
            config, ws, repo=fp.repo, tree_sha=fp.tree_sha
        )
        latest_walkthrough = receipts.latest_walkthrough_receipt(
            config, ws, repo=fp.repo, tree_sha=fp.tree_sha
        )
    if active_item is not None and latest_walkthrough is None:
        latest_walkthrough = receipts.latest_walkthrough_receipt(
            config, ws, work_id=str(active_item["id"])
        )
    if capture_routes and (latest_visual is None or not latest_visual.get("ok")):
        evidence_gaps.append(
            f"Missing passing visual proof for bare route(s): {', '.join(capture_routes[:5])}."
        )
    if undecided:
        evidence_gaps.append(undecided)
    if decision is not None and not decision.get("ok"):
        for r in cast(list[str], decision.get("reasons", []))[:6]:
            evidence_gaps.append(r)
    elif decision is not None:
        # The close would pass. Say before it what it would lack to be certified.
        stated = cast(dict[str, Any], decision["certification"])
        if decision["judged_at"]:
            evidence_gaps.append(decision["judged_at"])
        worth = (
            "certified" if stated["state"] == "certified" else "verified, not certified"
        )
        evidence_gaps.extend(
            f"A close now would be {worth}: {r}"
            for r in cast(list[str], stated["reasons"])[:3]
        )

    # 8. Ranked suggested next files (two-step query pattern: inspect map -> read exact 4-6 files).
    suggested_files: list[str] = []
    for rel in norm_targets[:6]:
        if rel not in suggested_files:
            suggested_files.append(rel)
    for caller in cast(list[str], review_ctx.get("callers", []))[:4]:
        if caller not in suggested_files:
            suggested_files.append(caller)
    for test_f in cast(list[str], review_ctx.get("mapped_tests", []))[:3]:
        if test_f not in suggested_files:
            suggested_files.append(test_f)

    duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "workspace": str(ws),
        "targets": norm_targets,
        "route_queries": route_queries,
        "duration_ms": duration_ms,
        "active_work": active_item,
        "contract": {
            "generation": contract_spec["generation"] if contract_spec else 0,
            "criteria": contract_spec["criteria"] if contract_spec else [],
            "invariants": contract_spec["invariants"] if contract_spec else [],
            "references": contract_spec["references"] if contract_spec else [],
            "decision": decision,
        },
        "ui": {
            "affected_routes": ui_impact.get("affected_routes", []),
            "default_capture_routes": capture_routes,
            "dynamic_routes": ui_impact.get("dynamic_routes", []),
            "default_view_traps": ui_impact.get("default_view_traps", []),
            "design_specs": design_specs.get("specs", []),
        },
        "backend_routes": relevant_backend_routes,
        "symbols": symbol_entries,
        "callers": review_ctx.get("callers", []),
        "mapped_tests": review_ctx.get("mapped_tests", []),
        "architecture_docs": review_ctx.get("architecture_docs", []),
        "evidence": {
            "visual_receipt": latest_visual,
            "walkthrough_receipt": latest_walkthrough,
            "gaps": evidence_gaps,
        },
        "suggested_files": suggested_files[:10],
    }


def format_work_context_text(ctx: Mapping[str, Any], *, max_chars: int = 9000) -> str:
    """Format a compact ~1,500-2,500 token structural context pack for any provider."""
    lines: list[str] = [
        f"# Structural Work Context ({Path(str(ctx['workspace'])).name}, {ctx['duration_ms']}ms)"
    ]
    aw = cast(dict[str, Any] | None, ctx.get("active_work"))
    contract = cast(dict[str, Any], ctx.get("contract") or {})
    if aw is not None:
        lines.append(
            f"- Active Work: `{aw['id']}` v{contract.get('generation', 0)} [{aw['status']}] — {aw['title']}"
        )
    criteria = cast(list[dict[str, Any]], contract.get("criteria", []))
    open_c = [
        c for c in criteria if c.get("derived_status") not in ("proved", "waived")
    ]
    if criteria:
        lines.append(
            f"## Contract Criteria ({len(criteria) - len(open_c)}/{len(criteria)} satisfied)"
        )
        for c in (open_c or criteria)[:10]:
            lines.append(
                f"  - [{str(c['derived_status']).upper()}] {c['code']} ({c['proof_class']}): {c['text']}"
            )
    invs = cast(list[dict[str, Any]], contract.get("invariants", []))
    if invs:
        lines.append(f"## Typed Invariants ({len(invs)})")
        for inv in invs[:8]:
            u = f" unit={inv['unit']}" if inv.get("unit") else ""
            lines.append(f"  - {inv['id']} [{inv['kind']}{u}]: {inv['label']}")
    refs = cast(list[dict[str, Any]], contract.get("references", []))
    if refs:
        lines.append(f"## Approved References ({len(refs)})")
        for r in refs[:8]:
            lines.append(f"  - {r['id']} ({r['kind']}) {r['label']}: {r['uri']}")

    ui = cast(dict[str, Any], ctx.get("ui") or {})
    aff = cast(list[dict[str, Any]], ui.get("affected_routes", []))
    traps = cast(list[dict[str, Any]], ui.get("default_view_traps", []))
    specs = cast(list[dict[str, Any]], ui.get("design_specs", []))
    if aff or traps or specs:
        lines.append("## Frontend Routes, Traps & Design Specs")
        for a in aff[:8]:
            tag = "dynamic" if a.get("dynamic") else "default"
            lines.append(f"  - `{a['route']}` [{tag}] ({a.get('page_file', '')})")
        for t in traps[:5]:
            lines.append(f"  - [TRAP] `{t['path']}:{t['line']}` — {t['message']}")
        for s in specs[:5]:
            lines.append(
                f"  - [SPEC] `{s.get('route') or s.get('slug')}` -> {s.get('url', '')}"
            )

    be_routes = cast(list[dict[str, Any]], ctx.get("backend_routes", []))
    if be_routes:
        lines.append(f"## Mounted Backend Routes & Schemas ({len(be_routes)})")
        for r in be_routes[:10]:
            req_m = f" req={r['request_model']}" if r.get("request_model") else ""
            resp_m = f" resp={r['response_model']}" if r.get("response_model") else ""
            lines.append(
                f"  - {r['method']} `{r['path']}` -> `{r['handler']}`{req_m}{resp_m} (`{r['file']}:{r['line']}`)"
            )

    syms = cast(list[dict[str, Any]], ctx.get("symbols", []))
    if syms:
        lines.append("## Target Symbol Map")
        for s in syms[:8]:
            names = ", ".join(
                f"{it['name']}:{it['line']}"
                for it in cast(list[dict[str, Any]], s.get("symbols", []))[:6]
            )
            lines.append(f"  - `{s['file']}`: {names}")

    callers = cast(list[str], ctx.get("callers", []))
    tests_l = cast(list[str], ctx.get("mapped_tests", []))
    docs_l = cast(list[str], ctx.get("architecture_docs", []))
    if callers or tests_l or docs_l:
        lines.append("## Callers, Tests & Architecture Docs")
        if docs_l:
            lines.append("  - Docs: " + ", ".join(f"`{d}`" for d in docs_l[:6]))
        if callers:
            lines.append("  - Callers: " + ", ".join(f"`{c}`" for c in callers[:8]))
        if tests_l:
            lines.append("  - Tests: " + ", ".join(f"`{t}`" for t in tests_l[:8]))

    ev = cast(dict[str, Any], ctx.get("evidence") or {})
    gaps = cast(list[str], ev.get("gaps", []))
    if gaps:
        lines.append("## Known Evidence Gaps")
        for g in gaps[:6]:
            lines.append(f"  - [GAP] {g}")

    sugg = cast(list[str], ctx.get("suggested_files", []))
    if sugg:
        lines.append("## Suggested Next Files (Two-Step Read)")
        lines.append("  " + ", ".join(f"`{p}`" for p in sugg[:8]))

    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = (
            rendered[: max_chars - 40] + "\n... (truncated; pass --full for more)"
        )
    return rendered


def build_work_handoff(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    raw_targets: Sequence[str] = (),
    ruleset: leak.Ruleset | None = None,
    now: int | None = None,
    mode: Literal["work", "lead", "check"] = "work",
    draft: bool = False,
    in_flight: Sequence[str] = (),
    carry: Sequence[str] = (),
    notes: Mapping[str, str] | None = None,
    source: Path | None = None,
) -> dict[str, Any]:
    """Build a leak-screened structured clean-reset handoff packet for seeding a fresh thread."""
    from harness_core.memory import notice

    ws = workspace.resolve()
    if ruleset is None:
        ruleset = WorkspaceScan(config).ruleset(ws)
    if mode != "work":
        from harness_core import handoff

        if (
            mode not in ("lead", "check")
            or work_id
            or raw_targets
            or (mode == "check" and (notes is not None or source is not None or draft))
        ):
            raise HarnessError("handoff_invalid_selection")
        if notes is not None and (
            notes.keys() != handoff.NOTES.keys()
            or not all(type(v) is str and v.strip() for v in notes.values())
        ):
            raise HarnessError("handoff_invalid_notes")
        ctx = handoff.collect_state(
            config,
            ws,
            actor,
            full=mode == "lead",
            named=in_flight,
            source=source,
            now=now,
        )
        in_flight = [radar.actor_ref(value) for value in in_flight]
        verdict = handoff.safe_point(ctx, in_flight=in_flight, carry=carry)
        if mode == "check":
            hits = _handoff_hits(ws, verdict, "", "", (), ruleset)
            if hits:
                return {
                    "safe": False,
                    "reasons": [{"code": "leak_detected", "subject": "verdict"}],
                }
            return verdict
        peers, carried = set(in_flight), set(carry)
        for owner in ctx["threads"]:
            owner["in_flight"] = owner["thread_id"] in peers
        for item in (*ctx["work"], *ctx["tasks"]):
            item["carried"] = item["id"] in carried
        ctx.update(
            notes=notes,
            safe_point=verdict,
            draft=draft or notes is None or not verdict["safe"],
        )
        markdown = handoff.render(ctx, verdict, notes)
        if asking := notice.hint(config, ws):
            markdown += f"\n## Project notes\n\n{asking}\n"
        hits = _handoff_hits(ws, ctx, markdown, markdown, (), ruleset)
        if hits:
            return {
                "ok": False,
                "mode": mode,
                "leak_hits": hits,
                "markdown": "",
                "context": None,
            }
        return {
            "ok": bool(verdict["safe"] or draft),
            "mode": mode,
            "leak_hits": [],
            "workspace": ws.name,
            "work_id": "",
            "draft": ctx["draft"],
            "safe_point": verdict,
            "markdown": markdown,
            "context": ctx,
        }
    if in_flight or carry or notes is not None or source is not None or draft:
        raise HarnessError("handoff_invalid_selection")
    ctx = build_work_context(
        config, ws, actor, raw_targets=raw_targets, work_id=work_id, full=False, now=now
    )
    brief_lines: list[str] = []
    scan_lines: list[str] = []

    def _add(raw_ln: str, scan_ln: str | None = None) -> None:
        brief_lines.append(raw_ln)
        scan_lines.append(raw_ln if scan_ln is None else scan_ln)

    _add(f"# Clean Context-Reset Handoff Packet ({ws.name})")
    _add("")
    _add(
        f"- Workspace: `{ws}`",
        scan_ln=f"- Workspace: `<WORKSPACE_ROOT:{ws.name}>`",
    )
    aw = cast(dict[str, Any] | None, ctx.get("active_work"))
    contract = cast(dict[str, Any], ctx.get("contract") or {})
    if aw is not None:
        _add(
            f"- Work Item: `{aw['id']}` v{contract.get('generation', 0)} [{aw['status']}] — {aw['title']}"
        )
        if aw.get("branch"):
            _add(f"- Branch/Checkout: `{aw['branch']}` ({aw.get('checkout', 'root')})")
        if aw.get("last_receipt_id"):
            _add(
                f"- Last Verification Receipt: `{aw['last_receipt_id']}` (tree `{str(aw.get('last_tree_sha', ''))[:12]}`)"
            )
    criteria = cast(list[dict[str, Any]], contract.get("criteria", []))
    if criteria:
        _add("")
        _add("## Immutable Contract Obligations")
        for c in criteria:
            _add(
                f"- [{str(c['derived_status']).upper()}] `{c['code']}` (proof={c['proof_class']}): {c['text']}"
            )
    refs = cast(list[dict[str, Any]], contract.get("references", []))
    if refs:
        _add("")
        _add("## Approved Reference Artifacts")
        for r in refs:
            uri = str(r["uri"])
            if uri.startswith(("http://", "https://")):
                _add(f"- `{r['id']}` ({r['kind']}) {r['label']}: {uri}")
            else:
                _add(
                    f"- `{r['id']}` ({r['kind']}) {r['label']}: `{uri}` (sha256={str(r.get('sha256', ''))[:12]})",
                    scan_ln=f"- `{r['id']}` ({r['kind']}) {r['label']}: `<APPROVED_LOCAL_REF:{Path(uri).name}>` (sha256={str(r.get('sha256', ''))[:12]})",
                )
    ev = cast(dict[str, Any], ctx.get("evidence") or {})
    gaps = cast(list[str], ev.get("gaps", []))
    if gaps:
        _add("")
        _add("## Remaining Evidence Gaps Before Completion")
        for g in gaps:
            _add(f"- {g}")
    sugg = cast(list[str], ctx.get("suggested_files", []))
    if sugg:
        _add("")
        _add("## Key Files to Inspect First")
        for p in sugg:
            _add(f"- `{p}`")
    _add("")
    _add("## Next Commands in Fresh Session")
    _add("- `harness work context` — reload structural route/schema/contract map")
    _add(
        "- `harness work spec` — inspect active contract criteria & approved references"
    )
    _add(
        "- `harness consult --mode evaluate` — dispatch independent cross-provider evaluation"
    )
    if asking := notice.hint(config, ws):
        _add(f"- {asking}")

    markdown = "\n".join(brief_lines)
    scan_text = "\n".join(scan_lines)
    hits = _handoff_hits(ws, ctx, markdown, scan_text, refs, ruleset)
    return {
        "ok": len(hits) == 0,
        "workspace": str(ws),
        "work_id": str(aw["id"]) if aw else "",
        "leak_hits": hits,
        "markdown": markdown if not hits else "",
        "context": ctx if not hits else None,
    }


def _handoff_hits(
    ws: Path,
    ctx: dict[str, Any],
    markdown: str,
    scan_text: str,
    refs: Sequence[dict[str, Any]],
    rs: leak.Ruleset,
) -> list[dict[str, Any]]:
    scan_res = leak.scan_text(rs, scan_text, path="work_handoff.md")
    hits = [
        {"pattern": h.pattern_id, "line": h.line, "col": h.col} for h in scan_res.hits
    ]
    # Also scan unmasked markdown for non-path.home secrets/denylist terms.
    raw_scan = leak.scan_text(rs, markdown, path="work_handoff.md")
    for h in raw_scan.hits:
        if h.pattern_id == "path.home":
            continue
        hd = {"pattern": h.pattern_id, "line": h.line, "col": h.col}
        if hd not in hits:
            hits.append(hd)
    # Scan EVERY raw string field in `ctx` directly via `leak.scan_fields` (never via JSON-escaped
    # strings, so unicode, quotes, and backslashes in denylist terms are never missed)!
    ctx_fields_scan = leak.scan_fields(rs, ctx, path="work_handoff_context")
    for h in ctx_fields_scan.hits:
        if h.pattern_id == "path.home":
            continue
        hd = {"pattern": h.pattern_id, "line": h.line, "col": h.col}
        if hd not in hits:
            hits.append(hd)
    # Also scan `ctx` fields for foreign `path.home` leaks after masking ONLY exact trusted
    # workspace root and approved local reference paths.
    trusted_local_uris = [
        str(r.get("uri", "")).strip()
        for r in refs
        if str(r.get("uri", "")).strip()
        and not str(r.get("uri", "")).strip().startswith(("http://", "https://"))
    ]
    ws_str = str(ws)

    def _mask_trusted(val: Any) -> Any:
        if isinstance(val, str):
            out = val.replace(ws_str, "<WORKSPACE>")
            for u in trusted_local_uris:
                out = out.replace(u, "<APPROVED_LOCAL_REF>")
            return out
        if isinstance(val, list):
            return [_mask_trusted(x) for x in cast(list[Any], val)]
        if isinstance(val, dict):
            return {k: _mask_trusted(v) for k, v in cast(dict[str, Any], val).items()}
        return val

    ctx_home_scan = leak.scan_fields(
        rs, _mask_trusted(ctx), path="work_handoff_context"
    )
    for h in ctx_home_scan.hits:
        if h.pattern_id == "path.home":
            hd = {"pattern": h.pattern_id, "line": h.line, "col": h.col}
            if hd not in hits:
                hits.append(hd)
    return hits
