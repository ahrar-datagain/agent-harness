"""Default-Route UI Visual Proof, Colophon Design-Spec Comparison & Multimodal Review Gate.

Prevents UI changes from passing code/unit checks while shipping a legacy default view,
bolted-on top bar, or broken layout:
- Zero-boot AST/reverse-import frontend route impact analyzer (working tree & `--ref`).
- Default-view query-param trap detector (e.g. `searchParams.get("view") === ...` hiding
  new UI behind a query string while bare `/route` still renders the old view).
- Colophon design-spec discovery (`colophon list`, `colophon search`, `colophon context view`,
  plus `.harness.toml` `[ui].route_specs`).
- Isolated host Chrome / Playwright visual capture of bare default routes (never touching
  shared user Chrome sessions; strictly closing page/context/browser in `finally`),
  detecting auth redirects, console/page errors, overflow, and broken images, and rendering
  zero-dependency side-by-side Spec vs Actual comparison PNGs.
- Deterministic Tree-SHA Visual Proof Receipts stored in SQLite (`receipts.py`) for
  `harness consult --visual`, `harness land --require-visual`, and `harness work submit`.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import urlparse

from harness_core import (
    colophon_tickets,
    files,
    paths,
    radar,
    receipts,
    routes,
    telemetry,
)
from harness_core.errors import HarnessError

_UI_EXTENSIONS: Final[tuple[str, ...]] = (
    ".tsx",
    ".jsx",
    ".ts",
    ".js",
    ".mjs",
    ".css",
    ".scss",
    ".sass",
    ".less",
)
_JS_TS_EXTENSIONS: Final[tuple[str, ...]] = (".tsx", ".ts", ".jsx", ".js", ".mjs")
_PAGE_NAMES: Final[frozenset[str]] = frozenset(
    {"page.tsx", "page.ts", "page.jsx", "page.js"}
)
_LAYOUT_NAMES: Final[frozenset[str]] = frozenset(
    {"layout.tsx", "layout.ts", "layout.jsx", "layout.js"}
)
_TEST_FILE_RE: Final = re.compile(
    r"(^|/)(__tests__|e2e|playwright|stories)/|\.(test|spec|stories)\.[a-z]+$",
    re.IGNORECASE,
)
_IMPORT_RE: Final = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|import\(\s*['"]([^'"]+)['"]\s*\)"""
)
_DEFAULT_VIEW_TRAP_RES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "query_param_view_gate",
        re.compile(
            r"""\b(?:searchParams|params|query)\s*\.\s*(?:get|has)\(\s*['"](?:view|mode|tab|screen|panel|layout|ui|version|manage|registry|new|legacy)['"]\s*\)"""
        ),
    ),
    (
        "query_param_boolean_branch",
        re.compile(
            r"""\b(?:searchParams|params)\s*\.\s*has\(\s*['"][^'"]+['"]\s*\)\s*(?:\|\||&&|\?)"""
        ),
    ),
)
_TOKEN_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
_VIEWPORT_RE: Final = re.compile(r"^(\d{3,4})x(\d{3,4})$")
_BLOCKED_METADATA_HOSTS: Final[frozenset[str]] = frozenset(
    {"metadata.google.internal", "metadata.goog", "169.254.169.254"}
)
_DEFAULT_AUTH_PATTERNS: Final[tuple[str, ...]] = (
    "/login",
    "/sign-in",
    "/signin",
    "/auth/login",
    "/sso",
)


@dataclass(frozen=True)
class UiPolicy:
    require_visual_proof: bool = False
    require_visual_review: bool = False
    base_url: str = ""
    storage_state: str = ""
    spec_storage_state: str = ""
    viewports: tuple[tuple[int, int], ...] = ((1440, 900),)
    has_explicit_viewports: bool = False
    route_specs: tuple[tuple[str, str], ...] = ()
    ignore_routes: tuple[str, ...] = ()
    wait_ms: int = 800
    max_console_errors: int = 0
    auth_path_patterns: tuple[str, ...] = _DEFAULT_AUTH_PATTERNS
    source: str = "default"

    def route_specs_map(self) -> dict[str, str]:
        return dict(self.route_specs)


def parse_viewport(raw: str) -> tuple[int, int]:
    m = _VIEWPORT_RE.match(raw.strip().lower())
    if not m:
        raise HarnessError(
            "invalid_viewport",
            detail={"viewport": raw, "expected": "WIDTHxHEIGHT (e.g. 1440x900)"},
        )
    w, h = int(m.group(1)), int(m.group(2))
    if not (320 <= w <= 3840 and 320 <= h <= 2160):
        raise HarnessError(
            "invalid_viewport",
            detail={"viewport": raw, "bounds": "320..3840 x 320..2160"},
        )
    return (w, h)


def normalize_route(route: str) -> str:
    cleaned = route.strip()
    if not cleaned:
        return "/"
    base = cleaned.split("?", 1)[0].split("#", 1)[0].strip()
    if not base.startswith("/"):
        base = "/" + base
    if len(base) > 1:
        base = base.rstrip("/")
    return base or "/"


def validate_http_url(url: str, *, field: str = "url") -> str:
    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise HarnessError("invalid_http_url", detail={"field": field})
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        raise HarnessError(
            "invalid_http_url", detail={"field": field, "url": cleaned[:160]}
        ) from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not host:
        raise HarnessError(
            "invalid_http_url",
            detail={"field": field, "url": cleaned[:160]},
        )
    if host in _BLOCKED_METADATA_HOSTS:
        raise HarnessError("invalid_http_url", detail={"field": field, "host": host})
    try:
        ip = ipaddress.ip_address(host)
        check_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                check_ips.append(ip.ipv4_mapped)
            # RFC 2765 IPv4-translated IPv6 (::ffff:0:0:0/96) — matches JS guard parity.
            if ip in ipaddress.IPv6Network("::ffff:0:0:0/96"):
                check_ips.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        for cand_ip in check_ips:
            if (
                cand_ip.is_link_local
                or cand_ip.is_unspecified
                or cand_ip.is_multicast
                or (
                    isinstance(cand_ip, ipaddress.IPv4Address)
                    and (cand_ip.is_reserved or cand_ip.packed[0] == 0)
                )
            ):
                raise HarnessError(
                    "invalid_http_url", detail={"field": field, "host": host}
                )
    except ValueError:
        pass
    return cleaned


def load_ui_policy(workspace: Path) -> UiPolicy:
    """Load optional `[ui]` policy from workspace `.harness.toml` (zero hardcoded private URLs)."""
    ws = workspace.resolve()
    for cand in (ws / ".harness.toml", ws / ".agent-harness" / "config.toml"):
        if not cand.is_file():
            continue
        try:
            data = tomllib.loads(cand.read_text(encoding="utf-8"))
        except OSError, tomllib.TOMLDecodeError:
            continue
        ui_raw: Any = data.get("ui")
        if not isinstance(ui_raw, dict):
            continue
        ui = cast(dict[str, Any], ui_raw)
        vps: list[tuple[int, int]] = []
        raw_vps = ui.get("viewports")
        if isinstance(raw_vps, list):
            for item in cast(list[Any], raw_vps):
                if isinstance(item, str):
                    try:
                        vps.append(parse_viewport(item))
                    except HarnessError:
                        continue
        route_specs_list: list[tuple[str, str]] = []
        raw_rs = ui.get("route_specs")
        if isinstance(raw_rs, dict):
            for k, v in cast(dict[str, Any], raw_rs).items():
                if isinstance(v, str) and v.strip():
                    route_specs_list.append((normalize_route(k), v.strip()))
        ignore_list: list[str] = []
        raw_ign = ui.get("ignore_routes")
        if isinstance(raw_ign, list):
            for item in cast(list[Any], raw_ign):
                if isinstance(item, str) and item.strip():
                    ignore_list.append(normalize_route(item))
        auth_pats: list[str] = []
        raw_auth = ui.get("auth_path_patterns")
        if isinstance(raw_auth, list):
            for item in cast(list[Any], raw_auth):
                if isinstance(item, str) and item.strip():
                    auth_pats.append(item.strip())
        wait_ms_raw = ui.get("wait_ms", 800)
        wait_ms = (
            max(0, min(15000, int(wait_ms_raw)))
            if isinstance(wait_ms_raw, (int, float))
            else 800
        )
        max_ce_raw = ui.get("max_console_errors", 0)
        max_ce = (
            max(0, min(50, int(max_ce_raw)))
            if isinstance(max_ce_raw, (int, float))
            else 0
        )
        return UiPolicy(
            require_visual_proof=bool(ui.get("require_visual_proof", False)),
            require_visual_review=bool(ui.get("require_visual_review", False)),
            base_url=str(ui.get("base_url") or "").strip(),
            storage_state=str(ui.get("storage_state") or "").strip(),
            spec_storage_state=str(ui.get("spec_storage_state") or "").strip(),
            viewports=tuple(vps) if vps else ((1440, 900),),
            has_explicit_viewports=bool(vps),
            route_specs=tuple(route_specs_list),
            ignore_routes=tuple(ignore_list),
            wait_ms=wait_ms,
            max_console_errors=max_ce,
            auth_path_patterns=tuple(auth_pats)
            if auth_pats
            else _DEFAULT_AUTH_PATTERNS,
            source=str(cand),
        )
    return UiPolicy()


def _strip_jsonc_comments(text: str) -> str:
    # Strip // and /* */ comments outside string literals cleanly for tsconfig.json.
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    cleaned = "".join(out)
    # Remove trailing commas before } or ]
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def _read_tsconfig_text(repo: Path, rel_path: str, *, ref: str = "") -> str | None:
    if ref.strip():
        proc = subprocess.run(
            ["git", "-C", str(repo), "show", f"{ref.strip()}:{rel_path}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None
    full = repo / rel_path
    if not full.is_file():
        return None
    try:
        return full.read_text(encoding="utf-8")
    except OSError:
        return None


def _load_ts_path_aliases(repo: Path, *, ref: str = "") -> list[tuple[str, str, str]]:
    """Return `(tsconfig_dir_rel, prefix, target_prefix)` mappings from tsconfig.json files."""
    aliases: list[tuple[str, str, str]] = []
    candidates = (
        "tsconfig.json",
        "apps/web/tsconfig.json",
        "frontend/tsconfig.json",
        "web/tsconfig.json",
    )
    for rel_cfg in candidates:
        raw_text = _read_tsconfig_text(repo, rel_cfg, ref=ref)
        if raw_text is None:
            continue
        try:
            raw = json.loads(_strip_jsonc_comments(raw_text))
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        raw_map = cast(dict[str, Any], raw)
        co = cast(dict[str, Any], raw_map.get("compilerOptions") or {})
        paths_map = co.get("paths")
        if not isinstance(paths_map, dict):
            continue
        base_url = str(co.get("baseUrl") or ".").strip()
        cfg_dir = rel_cfg.rsplit("/", 1)[0] if "/" in rel_cfg else ""
        for pat, targets in cast(dict[str, Any], paths_map).items():
            if not isinstance(targets, list) or not targets:
                continue
            first_t: Any = cast(list[Any], targets)[0]
            if not isinstance(first_t, str):
                continue
            p_clean = pat[:-1] if pat.endswith("*") else pat
            t_clean = first_t[:-1] if first_t.endswith("*") else first_t
            if base_url and base_url != ".":
                joined = f"{base_url.rstrip('/')}/{t_clean.lstrip('./')}"
            else:
                joined = t_clean.lstrip("./")
            full_target = (
                f"{cfg_dir}/{joined}".strip("/") if cfg_dir else joined.strip("/")
            )
            aliases.append((cfg_dir, p_clean, full_target))
    # Default Next.js convention fallback `@/` -> `src/` or `apps/web/src/`
    aliases.extend(
        [
            ("apps/web", "@/", "apps/web/src/"),
            ("", "@/", "src/"),
            ("", "~/", "src/"),
        ]
    )
    return aliases


def _resolve_js_import(
    importer_rel: str,
    specifier: str,
    known_files: set[str],
    aliases: Sequence[tuple[str, str, str]],
) -> str | None:
    """Resolve a relative or TS-alias import specifier to a known repo-relative JS/TS file."""
    candidates_base: list[str] = []
    if specifier.startswith("."):
        imp_dir = importer_rel.rsplit("/", 1)[0] if "/" in importer_rel else ""
        parts = [p for p in f"{imp_dir}/{specifier}".split("/") if p and p != "."]
        norm: list[str] = []
        for seg in parts:
            if seg == "..":
                if norm:
                    norm.pop()
            else:
                norm.append(seg)
        if norm:
            candidates_base.append("/".join(norm))
    else:
        for cfg_dir, prefix, target in aliases:
            if cfg_dir and not importer_rel.startswith(cfg_dir + "/"):
                continue
            if specifier.startswith(prefix):
                rest = specifier[len(prefix) :].lstrip("/")
                joined = f"{target.rstrip('/')}/{rest}" if target else rest
                candidates_base.append(joined)
    for base in candidates_base:
        if base in known_files:
            return base
        for ext in _JS_TS_EXTENSIONS:
            if f"{base}{ext}" in known_files:
                return f"{base}{ext}"
            if f"{base}/index{ext}" in known_files:
                return f"{base}/index{ext}"
    return None


def detect_default_view_traps(
    js_sources: Mapping[str, str],
    target_files: Sequence[str],
    *,
    repo_label: str = "",
) -> list[dict[str, Any]]:
    """Flag query-param default-view gates on modified UI files (advisory, zero blocking)."""
    traps: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for rel in sorted(set(target_files)):
        if _TEST_FILE_RE.search(rel):
            continue
        text = js_sources.get(rel)
        if not text:
            continue
        if (
            "searchParams" not in text
            and "params." not in text
            and "query." not in text
        ):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for kind, rx in _DEFAULT_VIEW_TRAP_RES:
                if rx.search(line):
                    key = (rel, lineno, kind)
                    if key in seen:
                        continue
                    seen.add(key)
                    display_path = f"{repo_label}/{rel}" if repo_label else rel
                    traps.append(
                        {
                            "rule": f"ui.{kind}",
                            "path": display_path,
                            "line": lineno,
                            "snippet": stripped[:140],
                            "message": (
                                "UI component branches on query parameter (`searchParams`/`params`) — "
                                "verify bare default route (ZERO query params) renders the intended new UI, "
                                "not a legacy fallback screen."
                            ),
                            "fix": (
                                "Capture bare default route with `harness ui capture --url <base> --auto-routes` "
                                "without `?view=...` query params and inspect visually."
                            ),
                        }
                    )
                    break
    return traps


def _collect_js_sources_for_repo(repo: Path, *, ref: str = "") -> dict[str, str]:
    """Load JS/TS source files for a repo from working tree or `--ref <git-sha>`."""
    if ref.strip():
        _, js_src = routes.load_repo_sources_at_ref(repo, ref.strip())
        return js_src
    _, js_src = routes.load_repo_sources_from_fs(repo)
    return js_src


def analyze_ui_impact(
    workspace: Path,
    raw_paths: Sequence[str] = (),
    *,
    repo_filter: str = "",
    ref: str = "",
) -> dict[str, Any]:
    """Map changed frontend files to affected bare default UI routes and default-view traps."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    ignored = set(policy.ignore_routes)
    repos = radar.discover_repos(ws)
    if repo_filter:
        repos = [
            r
            for r in repos
            if repo_filter
            in (
                r.name,
                "" if r == ws else r.relative_to(ws).as_posix(),
                receipts.canonical_repo_key(r, ws),
            )
        ]

    # Normalize changed paths per repo
    by_repo: dict[Path, list[str]] = {}
    if raw_paths:
        for raw in raw_paths:
            norm = radar.normalize_claim_path(ws, raw)
            if not norm:
                continue
            full = (ws / norm).resolve(strict=False)
            for r in sorted(repos, key=lambda p: len(p.parts), reverse=True):
                try:
                    rel = full.relative_to(r.resolve()).as_posix()
                    by_repo.setdefault(r, []).append(rel)
                    break
                except ValueError:
                    continue
    else:
        for r in repos:
            st = radar.git_repo_status(r, r)
            dirty = [d.path for d in st.dirty if d.path.endswith(_UI_EXTENSIONS)]
            if dirty:
                by_repo[r] = sorted(set(dirty))

    affected: list[dict[str, Any]] = []
    traps: list[dict[str, Any]] = []
    ui_files_changed: list[str] = []
    seen_route_keys: set[tuple[str, str]] = set()

    for repo in sorted(by_repo, key=lambda p: str(p)):
        repo_label = "" if repo == ws else repo.relative_to(ws).as_posix()
        display_repo = receipts.canonical_repo_key(repo, ws)
        changed = sorted(
            {
                p
                for p in by_repo[repo]
                if p.endswith(_UI_EXTENSIONS) and not _TEST_FILE_RE.search(p)
            }
        )
        if not changed:
            continue
        for c in changed:
            ui_files_changed.append(f"{repo_label}/{c}" if repo_label else c)

        js_sources = _collect_js_sources_for_repo(repo, ref=ref)
        if not js_sources:
            continue

        traps.extend(
            detect_default_view_traps(js_sources, changed, repo_label=repo_label)
        )

        # Index all Next.js App Router pages & layouts
        page_files: dict[str, str] = {}
        for rel in js_sources:
            fname = Path(rel).name
            if fname in _PAGE_NAMES:
                url = routes.nextjs_url_from_rel(rel)
                if url is not None:
                    page_files[rel] = normalize_route(url)

        if not page_files:
            continue

        known_files = set(js_sources) | set(changed)
        aliases = _load_ts_path_aliases(repo, ref=ref)
        # Build reverse import graph: target_file -> set of files that import it
        rev_graph: dict[str, set[str]] = {}
        for rel, text in js_sources.items():
            if "import" not in text and "export" not in text:
                continue
            for m in _IMPORT_RE.finditer(text):
                spec = (m.group(1) or m.group(2) or "").strip()
                if not spec or (
                    not spec.startswith(".")
                    and not spec.startswith("@/")
                    and not spec.startswith("~/")
                    and not any(spec.startswith(pref) for _, pref, _ in aliases)
                ):
                    continue
                target = _resolve_js_import(rel, spec, known_files, aliases)
                if target:
                    rev_graph.setdefault(target, set()).add(rel)

        sorted_pages = sorted(
            page_files.items(), key=lambda kv: ("[" in kv[1], kv[1], kv[0])
        )

        # Single O(V+E) multi-source BFS seeded with all changed files at once!
        # Continues traversing importers even after reaching a page or layout (catches page->page re-exports).
        parent: dict[str, str | None] = {}
        queue: deque[str] = deque()
        for src_file in changed:
            if src_file not in parent:
                parent[src_file] = None
                queue.append(src_file)

        def _reconstruct_chain(node: str) -> list[str]:
            rev: list[str] = []
            cur_n: str | None = node
            while cur_n is not None and len(rev) < 64:
                rev.append(cur_n)
                cur_n = parent.get(cur_n)
            rev.reverse()
            return rev

        def _record_page(p_rel: str, via_chain: list[str]) -> None:
            url = page_files[p_rel]
            if url not in ignored and (display_repo, url) not in seen_route_keys:
                seen_route_keys.add((display_repo, url))
                affected.append(
                    {
                        "repo": display_repo,
                        "route": url,
                        "dynamic": "[" in url,
                        "page_file": p_rel,
                        "via": via_chain,
                    }
                )

        # Collect reached layout directories during BFS in O(1), then resolve layout->page
        # coverage in ONE O(pages * path_depth) ancestor lookup pass (eliminates O(layouts * pages) scan!).
        reached_layouts: dict[str, list[str]] = {}
        while queue:
            cur = queue.popleft()
            if cur in page_files:
                _record_page(cur, _reconstruct_chain(cur))
            elif Path(cur).name in _LAYOUT_NAMES:
                layout_dir = cur.rsplit("/", 1)[0] if "/" in cur else ""
                if layout_dir not in reached_layouts:
                    reached_layouts[layout_dir] = _reconstruct_chain(cur)
            for importer in sorted(rev_graph.get(cur, ())):
                if importer not in parent:
                    parent[importer] = cur
                    queue.append(importer)

        if reached_layouts:
            for p_rel, _p_url in sorted_pages:
                anc = p_rel.rsplit("/", 1)[0] if "/" in p_rel else ""
                while True:
                    via_l = reached_layouts.get(anc)
                    if via_l is not None:
                        _record_page(p_rel, [*via_l, p_rel])
                        break
                    if not anc:
                        break
                    anc = anc.rsplit("/", 1)[0] if "/" in anc else ""

    affected.sort(key=lambda item: (bool(item["dynamic"]), str(item["route"])))
    default_capture_routes = [str(a["route"]) for a in affected if not a.get("dynamic")]
    dynamic_routes = [str(a["route"]) for a in affected if a.get("dynamic")]

    return {
        "workspace": str(ws),
        "ui_files_changed": sorted(set(ui_files_changed)),
        "affected_routes": affected,
        "default_capture_routes": default_capture_routes,
        "dynamic_routes": dynamic_routes,
        "default_view_traps": traps,
        "policy": {
            "require_visual_proof": policy.require_visual_proof,
            "require_visual_review": policy.require_visual_review,
            "base_url": policy.base_url,
            "source": policy.source,
        },
    }


def _route_tokens(route: str) -> set[str]:
    norm = normalize_route(route).strip("/")
    if not norm:
        return set()
    return {
        tok
        for tok in _TOKEN_SPLIT_RE.split(norm.lower())
        if len(tok) >= 3 and tok not in ("app", "api", "web", "new", "edit", "view")
    }


def discover_design_specs(
    workspace: Path,
    *,
    routes_list: Sequence[str] = (),
    ticket_key: str = "",
    query: str = "",
    binary: str | None = None,
) -> dict[str, Any]:
    """Discover Colophon design prototypes/specs matching routes, workspace config, or a ticket."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    configured = policy.route_specs_map()

    colophon_sites: list[dict[str, str]] = []
    colophon_available = False
    colophon_error = ""
    try:
        status = colophon_tickets.whoami(binary=binary)
        if status.authenticated:
            colophon_available = True
            colophon_sites = colophon_tickets.list_sites(binary=binary)
        else:
            colophon_error = status.reason or "not signed in"
    except HarnessError as exc:
        colophon_error = exc.code

    site_by_slug = {s["slug"]: s for s in colophon_sites}
    specs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    # 1. Explicit `.harness.toml` `[ui].route_specs` mappings
    norm_routes = [normalize_route(r) for r in routes_list if r.strip()]
    for r_key, target in configured.items():
        if norm_routes and r_key not in norm_routes:
            continue
        url = target
        slug = ""
        visibility = "configured"
        if not target.startswith(("http://", "https://")):
            slug = target
            matched_site = site_by_slug.get(slug)
            if matched_site:
                url = matched_site["url"]
                visibility = matched_site["visibility"]
            else:
                continue
        if url not in seen_urls:
            seen_urls.add(url)
            specs.append(
                {
                    "route": r_key,
                    "slug": slug,
                    "url": url,
                    "visibility": visibility,
                    "source": "workspace_config",
                }
            )

    # 2. Ticket context URLs (`colophon context view <KEY>`)
    if ticket_key.strip() and colophon_available:
        try:
            ctx = colophon_tickets.context_view(ticket_key.strip(), binary=binary)
            for u in cast(list[str], ctx.get("extracted_urls", [])):
                if u not in seen_urls:
                    seen_urls.add(u)
                    specs.append(
                        {
                            "route": "",
                            "slug": "",
                            "url": u,
                            "visibility": "ticket_context",
                            "source": f"ticket:{ticket_key.strip()}",
                        }
                    )
        except HarnessError:
            pass

    # 3. Auto-match Colophon sites against route tokens (highest overlap first, prefer unlisted/public)
    if norm_routes and colophon_sites:
        for r in norm_routes:
            r_toks = _route_tokens(r)
            if not r_toks:
                continue
            scored: list[tuple[int, int, dict[str, str]]] = []
            for site in colophon_sites:
                s_toks = set(_TOKEN_SPLIT_RE.split(site["slug"].lower()))
                overlap = len(r_toks.intersection(s_toks))
                if overlap == 0:
                    # Also match singular/plural prefix (e.g. registry vs registries)
                    for rt in r_toks:
                        stem = rt[:5] if len(rt) >= 6 else rt
                        if any(st.startswith(stem) for st in s_toks if len(st) >= 4):
                            overlap += 1
                if overlap > 0:
                    vis_bonus = 2 if site["visibility"] in ("unlisted", "public") else 0
                    design_bonus = (
                        1
                        if any(
                            w in site["slug"].lower()
                            for w in (
                                "ux",
                                "ui",
                                "mock",
                                "design",
                                "plan",
                                "proto",
                                "workbench",
                            )
                        )
                        else 0
                    )
                    scored.append(
                        (overlap * 10 + vis_bonus + design_bonus, overlap, site)
                    )
            scored.sort(key=lambda t: (-t[0], t[2]["slug"]))
            for _, _, site in scored[:3]:
                if site["url"] not in seen_urls:
                    seen_urls.add(site["url"])
                    specs.append(
                        {
                            "route": r,
                            "slug": site["slug"],
                            "url": site["url"],
                            "visibility": site["visibility"],
                            "source": "colophon_auto_match",
                        }
                    )

    # 4. Explicit search query (`colophon search`)
    if query.strip() and colophon_available:
        try:
            hits = colophon_tickets.search_sites(query.strip(), limit=8, binary=binary)
            for h in hits:
                u = h.get("url", "")
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    specs.append(
                        {
                            "route": "",
                            "slug": "",
                            "title": h.get("title", ""),
                            "url": u,
                            "visibility": "search",
                            "source": f"colophon_search:{query.strip()}",
                        }
                    )
        except HarnessError:
            pass

    return {
        "ok": True,
        "workspace": str(ws),
        "colophon_available": colophon_available,
        "colophon_error": colophon_error,
        "specs": specs,
    }


def probe_browser_runtime(workspace: Path | None = None) -> dict[str, Any]:
    """Detect available Node, Playwright module, and host Chrome/Chromium executable."""
    node_bin = shutil.which("node") or ""
    pw_module = ""
    env_pw = os.environ.get("HARNESS_PLAYWRIGHT_MODULE", "").strip()
    pw_candidates: list[Path] = []
    if env_pw:
        pw_candidates.append(Path(env_pw))
    if workspace is not None:
        ws = workspace.resolve()
        search_roots = [ws, *radar.discover_repos(ws)]
        for root in search_roots:
            for sub in (
                "node_modules/playwright-core",
                "node_modules/playwright",
                "node_modules/.pnpm/node_modules/playwright-core",
                "node_modules/.pnpm/node_modules/playwright",
                "apps/web/node_modules/playwright-core",
                "apps/web/node_modules/playwright",
            ):
                pw_candidates.append(root / sub)
    home = Path.home()
    pw_candidates.extend(
        [
            home / ".local/lib/node_modules/agent-browser/node_modules/playwright-core",
            home / ".local/lib/node_modules/playwright-core",
            home / ".local/lib/node_modules/playwright",
            Path("/usr/local/lib/node_modules/playwright-core"),
            Path("/usr/lib/node_modules/playwright-core"),
        ]
    )
    for cand in pw_candidates:
        if cand.exists() and (cand / "package.json").is_file():
            pw_module = str(cand.resolve())
            break

    chrome_bin = ""
    env_chrome = os.environ.get("HARNESS_CHROME_BIN", "").strip()
    if env_chrome and Path(env_chrome).is_file():
        chrome_bin = env_chrome
    else:
        for name in (
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ):
            found = (
                name
                if (name.startswith("/") and Path(name).is_file())
                else shutil.which(name)
            )
            if found:
                chrome_bin = found
                break

    ready = bool(node_bin and pw_module)
    return {
        "ready": ready,
        "node": node_bin,
        "playwright_module": pw_module,
        "chrome_executable": chrome_bin,
        "reason": (
            ""
            if ready
            else "Missing Node.js or playwright-core (install playwright-core in workspace or set HARNESS_PLAYWRIGHT_MODULE)."
        ),
    }


def _sha256_file(path: Path) -> tuple[str, int, int, int]:
    data = path.read_bytes()
    valid, w, h = receipts.is_valid_png_bytes(data)
    if not valid:
        raise HarnessError("invalid_png_artifact", detail={"path": str(path)})
    return (hashlib.sha256(data).hexdigest(), len(data), w, h)


_PLAYWRIGHT_RUNNER_JS: Final = r"""
const fs = require('fs');
const path = require('path');

function loadPlaywright(modPath) {
  return require(modPath);
}

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

async function extractDomOutline(page) {
  return await page.evaluate(() => {
    const visible = (el) => {
      if (!el) return false;
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 1 && rect.height > 1;
    };
    const texts = (selector, limit) => {
      const out = [];
      const seen = new Set();
      for (const el of document.querySelectorAll(selector)) {
        if (!visible(el)) continue;
        const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!t || t.length > 90 || seen.has(t)) continue;
        seen.add(t);
        out.push(t);
        if (out.length >= limit) break;
      }
      return out;
    };
    let brokenImages = 0;
    for (const img of document.querySelectorAll('img')) {
      if (visible(img) && img.complete && img.naturalWidth === 0) brokenImages += 1;
    }
    const overflowPx = Math.max(0, Math.round((document.documentElement.scrollWidth || 0) - window.innerWidth));
    const bodySample = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim().slice(0, 240);
    return {
      title: document.title || '',
      headings: texts('h1, h2', 12),
      top_nav_items: texts('[role="tab"], header a, header button, nav a, nav button', 20),
      sidebar_items: texts('aside a, aside button, [data-sidebar] a, [data-sidebar] button', 25),
      action_buttons: texts('main button, main [role="button"]', 15),
      horizontal_overflow: overflowPx > 2,
      overflow_px: overflowPx,
      broken_images: brokenImages,
      body_text_sample: bodySample,
    };
  });
}

async function renderComparisonPng(browser, outPath, specPngPath, actualPngPath, meta) {
  let ctx;
  try {
    ctx = await browser.newContext({ viewport: { width: 1600, height: 1000 }, deviceScaleFactor: 1 });
    const page = await ctx.newPage();
    const specB64 = fs.readFileSync(specPngPath).toString('base64');
    const actualB64 = fs.readFileSync(actualPngPath).toString('base64');
    const html = `<!doctype html><html><head><meta charset="utf-8"><style>
      body{margin:0;padding:20px;background:#0f172a;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;}
      .hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;padding:10px 14px;background:#1e293b;border-radius:8px;font-size:13px;}
      .grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;align-items:start;}
      .card{background:#1e293b;border:1px solid #334155;border-radius:8px;overflow:hidden;}
      .bar{padding:8px 12px;font-weight:600;font-size:13px;background:#0b1220;border-bottom:1px solid #334155;}
      .bar.spec{color:#38bdf8;} .bar.actual{color:#4ade80;} .bar.err{color:#f87171;}
      img{display:block;width:100%;height:auto;background:#fff;}
    </style></head><body>
      <div class="hdr">
        <div><strong>Visual Proof Comparison</strong> · Route <code>${escapeHtml(meta.route)}</code> · Viewport ${escapeHtml(meta.viewport)} · Tree <code>${escapeHtml(meta.tree_sha)}</code></div>
        <div>HTTP ${escapeHtml(meta.status_code)} · Console errors: ${escapeHtml(meta.console_errors)} · Page errors: ${escapeHtml(meta.page_errors)}</div>
      </div>
      <div class="grid">
        <div class="card"><div class="bar spec">DESIGN SPEC · ${escapeHtml(meta.spec_label)}</div><img src="data:image/png;base64,${specB64}" /></div>
        <div class="card"><div class="bar ${meta.ok ? 'actual' : 'err'}">ACTUAL DEFAULT ROUTE · ${escapeHtml(meta.route)}</div><img src="data:image/png;base64,${actualB64}" /></div>
      </div>
    </body></html>`;
    await page.setContent(html, { waitUntil: 'load' });
    await page.screenshot({ path: outPath, fullPage: true, type: 'png' });
  } finally {
    if (ctx) await ctx.close().catch(() => {});
  }
}

function isRestrictedIpv4Octets(a, b, c, d) {
  if ([a, b, c, d].some((v) => !Number.isInteger(v) || v < 0 || v > 255)) return true;
  if (a === 169 && b === 254) return true; // link-local / cloud metadata
  if (a === 0) return true; // 0.0.0.0/8 unspecified
  if (a >= 224) return true; // multicast & reserved
  return false;
}

function parseIpv6ToHextets(addr) {
  let s = addr.toLowerCase();
  const zoneIdx = s.indexOf('%');
  if (zoneIdx !== -1) s = s.slice(0, zoneIdx);
  // Convert embedded IPv4 suffix if present (e.g. ::ffff:169.254.169.254)
  const lastColon = s.lastIndexOf(':');
  if (lastColon !== -1 && s.slice(lastColon + 1).includes('.')) {
    const parts = s.slice(lastColon + 1).split('.');
    if (parts.length !== 4) return null;
    const nums = parts.map((x) => Number(x));
    if (nums.some((v) => !Number.isInteger(v) || v < 0 || v > 255)) return null;
    const hi = ((nums[0] << 8) | nums[1]).toString(16);
    const lo = ((nums[2] << 8) | nums[3]).toString(16);
    s = s.slice(0, lastColon + 1) + hi + ':' + lo;
  }
  const dbl = s.split('::');
  if (dbl.length > 2) return null;
  const left = dbl[0] ? dbl[0].split(':') : [];
  const right = dbl.length === 2 && dbl[1] ? dbl[1].split(':') : [];
  const missing = dbl.length === 2 ? 8 - (left.length + right.length) : 0;
  if (missing < 0 || (dbl.length === 1 && left.length !== 8)) return null;
  const full = [...left, ...Array(missing).fill('0'), ...right];
  if (full.length !== 8) return null;
  const out = [];
  for (const h of full) {
    if (!/^[0-9a-f]{1,4}$/.test(h)) return null;
    out.push(parseInt(h, 16));
  }
  return out;
}

function isBlockedRequestUrl(rawUrl, isNavigation) {
  let u;
  try { u = new URL(rawUrl); } catch (_) { return true; }
  if (u.protocol === 'data:' || u.protocol === 'blob:') {
    // Allow inline data/blob subresources (fonts/images), NEVER document navigations!
    return Boolean(isNavigation);
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return true;
  const host = (u.hostname || '').toLowerCase().replace(/^\[|\]$/g, '').replace(/\.$/, '');
  if (!host) return true;
  if (host === 'metadata.google.internal' || host === 'metadata.goog' || host === '169.254.169.254') return true;
  const m4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (m4) {
    return isRestrictedIpv4Octets(Number(m4[1]), Number(m4[2]), Number(m4[3]), Number(m4[4]));
  }
  if (host.includes(':')) {
    const h = parseIpv6ToHextets(host);
    if (!h) return true;
    // Unspecified (::)
    if (h.every((v) => v === 0)) return true;
    // Multicast (ff00::/8) or link-local (fe80::/10)
    if ((h[0] & 0xff00) === 0xff00 || (h[0] & 0xffc0) === 0xfe80) return true;
    // IPv4-mapped IPv6 (::ffff:0:0/96) or IPv4-compatible/translated (0:0:0:0:0:0:x:y / ::ffff:0:x:y)
    const isMapped = h[0] === 0 && h[1] === 0 && h[2] === 0 && h[3] === 0 && h[4] === 0 && h[5] === 0xffff;
    const isTranslated = h[0] === 0 && h[1] === 0 && h[2] === 0 && h[3] === 0 && h[4] === 0xffff && h[5] === 0;
    if (isMapped || isTranslated) {
      const a = (h[6] >> 8) & 0xff;
      const b = h[6] & 0xff;
      const c = (h[7] >> 8) & 0xff;
      const d = h[7] & 0xff;
      if (isRestrictedIpv4Octets(a, b, c, d)) return true;
    }
  }
  return false;
}

async function installNetworkGuard(context) {
  if (!context || typeof context.route !== 'function') return;
  await context.route('**/*', (route) => {
    const req = route.request();
    const reqUrl = req.url();
    const isNav = typeof req.isNavigationRequest === 'function' ? req.isNavigationRequest() : false;
    if (isBlockedRequestUrl(reqUrl, isNav)) {
      return route.abort('blockedbyclient');
    }
    return route.continue();
  });
}

(async () => {
  const cfgPath = process.argv[2];
  const cfg = JSON.parse(fs.readFileSync(cfgPath, 'utf8'));
  const { chromium } = loadPlaywright(cfg.playwright_module);
  const launchArgs = ['--disable-dev-shm-usage'];
  if (cfg.no_sandbox) launchArgs.push('--no-sandbox');
  const launchOpts = {
    headless: !cfg.headed,
    chromiumSandbox: !cfg.no_sandbox,
    args: launchArgs,
  };
  if (cfg.chrome_executable) {
    launchOpts.executablePath = cfg.chrome_executable;
  }

  let browserServer = null;
  let browser = null;
  const results = [];
  const specCache = {};
  const shutdown = async () => {
    if (browser) await browser.close().catch(() => {});
    if (browserServer) await browserServer.close().catch(() => {});
  };
  process.on('SIGTERM', () => { shutdown().finally(() => process.exit(143)); });
  try {
    if (typeof chromium.launchServer === 'function' && typeof chromium.connect === 'function') {
      browserServer = await chromium.launchServer(launchOpts);
      const bProc = typeof browserServer.process === 'function' ? browserServer.process() : null;
      if (bProc && bProc.pid && cfg.pid_file) {
        fs.writeFileSync(cfg.pid_file, String(bProc.pid), { mode: 0o600 });
      }
      browser = await chromium.connect(browserServer.wsEndpoint());
    } else {
      browser = await chromium.launch(launchOpts);
    }

    for (const vp of cfg.viewports) {
      const vpLabel = `${vp.width}x${vp.height}`;
      const ctxOpts = { viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1 };
      if (cfg.storage_state) {
        ctxOpts.storageState = cfg.storage_state;
      }
      let context;
      try {
        context = await browser.newContext(ctxOpts);
        await installNetworkGuard(context);
        const page = await context.newPage();

        for (const item of cfg.targets) {
          const consoleErrors = [];
          const pageErrors = [];
          const failedRequests = [];
          let captureStarted = false;
          let navigatedDuringCapture = false;
          const onConsole = (msg) => {
            if (msg.type() === 'error') {
              const loc = (msg.location && msg.location()) ? String(msg.location().url || '') : '';
              const txt = msg.text() || '';
              if (/\/favicon\.ico(?:$|\?)/i.test(loc) && /404/.test(txt)) return;
              consoleErrors.push(txt.slice(0, 300));
            }
          };
          const onPageError = (err) => {
            pageErrors.push(String(err && err.message ? err.message : err).slice(0, 300));
          };
          const onResponse = (resp) => {
            if (resp.status() >= 500) {
              failedRequests.push(`${resp.status()} ${resp.url().slice(0, 180)}`);
            }
          };
          const onFrameNav = (frame) => {
            if (captureStarted && (!page.mainFrame || frame === page.mainFrame())) {
              navigatedDuringCapture = true;
            }
          };
          page.on('console', onConsole);
          page.on('pageerror', onPageError);
          page.on('response', onResponse);
          if (typeof page.on === 'function') page.on('framenavigated', onFrameNav);

          let statusCode = 0;
          let urlBeforeCapture = item.url;
          let navError = '';
          try {
            const resp = await page.goto(item.url, { waitUntil: 'domcontentloaded', timeout: cfg.timeout_ms });
            if (resp) statusCode = resp.status();
            await page.waitForLoadState('networkidle', { timeout: Math.min(5000, cfg.timeout_ms) }).catch(() => {});
            if (cfg.wait_selector) {
              await page.waitForSelector(cfg.wait_selector, { timeout: Math.min(8000, cfg.timeout_ms) }).catch(() => {});
            }
            if (cfg.wait_ms > 0) {
              await page.waitForTimeout(cfg.wait_ms);
            }
            urlBeforeCapture = page.url();
          } catch (err) {
            navError = String(err && err.message ? err.message : err).slice(0, 300);
          }

          captureStarted = true;
          let dom = { title: '', headings: [], top_nav_items: [], sidebar_items: [], action_buttons: [], horizontal_overflow: false, overflow_px: 0, broken_images: 0, body_text_sample: '' };
          try {
            dom = await extractDomOutline(page);
          } catch (_) {}

          const safeSlug = item.slug;
          const foldPath = path.join(cfg.out_dir, `${safeSlug}_${vpLabel}_fold.png`);
          const fullPath = path.join(cfg.out_dir, `${safeSlug}_${vpLabel}_full.png`);
          const shots = [];
          if (!navError) {
            await page.screenshot({ path: foldPath, fullPage: false, type: 'png' });
            shots.push({ kind: 'fold', viewport: vpLabel, path: foldPath });
            await page.screenshot({ path: fullPath, fullPage: true, type: 'png' });
            shots.push({ kind: 'full', viewport: vpLabel, path: fullPath });
          }

          // Sample final URL AFTER DOM extraction and screenshots so late JS/meta redirects are caught!
          const finalUrl = page.url();
          if (finalUrl !== urlBeforeCapture) {
            navigatedDuringCapture = true;
          }

          page.off('console', onConsole);
          page.off('pageerror', onPageError);
          page.off('response', onResponse);
          if (typeof page.off === 'function') page.off('framenavigated', onFrameNav);

          let redirected = false;
          let authRedirected = false;
          let originChanged = false;
          let pathChanged = false;
          let queryAdded = false;
          let hashAdded = false;
          let unexpectedRedirect = false;
          try {
            const reqU = new URL(item.url);
            const checkUrl = (cand) => {
              const finU = new URL(cand);
              const reqPath = reqU.pathname.replace(/\/+$/, '') || '/';
              const finPath = finU.pathname.replace(/\/+$/, '') || '/';
              if (reqU.origin !== finU.origin) originChanged = true;
              if (reqPath !== finPath) pathChanged = true;
              if (!item.query_bypass && Boolean(finU.search && finU.search !== '?')) queryAdded = true;
              if (!item.query_bypass && Boolean(finU.hash && finU.hash !== '#')) hashAdded = true;
              const reqIsAuth = cfg.auth_path_patterns.some((p) => reqPath.toLowerCase().startsWith(p.toLowerCase()));
              const finIsAuth = cfg.auth_path_patterns.some((p) => finPath.toLowerCase().startsWith(p.toLowerCase()));
              if (!reqIsAuth && finIsAuth) authRedirected = true;
            };
            checkUrl(urlBeforeCapture);
            checkUrl(finalUrl);
            redirected = originChanged || pathChanged || queryAdded || hashAdded || navigatedDuringCapture;
            unexpectedRedirect = redirected && !authRedirected;
          } catch (_) {
            unexpectedRedirect = true;
          }

          const effectiveQueryBypass = Boolean(item.query_bypass || queryAdded);
          let routeOk = !navError && statusCode >= 200 && statusCode < 400 && !authRedirected && !unexpectedRedirect && !navigatedDuringCapture && pageErrors.length === 0 && consoleErrors.length <= cfg.max_console_errors;

          // Optional isolated Colophon design-spec capture + side-by-side comparison PNG.
          let specStatus = '';
          let specOk = !item.spec_url;
          if (item.spec_url && !navError) {
            const cacheKey = `${item.spec_url}::${vpLabel}`;
            if (!(cacheKey in specCache)) {
              let specCtx;
              try {
                const sOpts = { viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1 };
                if (cfg.spec_storage_state) sOpts.storageState = cfg.spec_storage_state;
                specCtx = await browser.newContext(sOpts);
                await installNetworkGuard(specCtx);
                const sPage = await specCtx.newPage();
                let specCaptureStarted = false;
                let specNavigatedDuringCapture = false;
                const onSpecFrameNav = (frame) => {
                  if (specCaptureStarted && (!sPage.mainFrame || frame === sPage.mainFrame())) {
                    specNavigatedDuringCapture = true;
                  }
                };
                if (typeof sPage.on === 'function') sPage.on('framenavigated', onSpecFrameNav);
                const sResp = await sPage.goto(item.spec_url, { waitUntil: 'domcontentloaded', timeout: cfg.timeout_ms });
                const sCode = sResp ? sResp.status() : 0;
                await sPage.waitForLoadState('networkidle', { timeout: 4000 }).catch(() => {});
                if (cfg.wait_ms > 0) await sPage.waitForTimeout(Math.min(cfg.wait_ms, 1000));
                const sUrlBeforeShot = sPage.url();
                const checkSpecAuth = (candUrl) => {
                  try {
                    const sReqU = new URL(item.spec_url);
                    const sFinU = new URL(candUrl);
                    const sReqP = sReqU.pathname.replace(/\/+$/, '') || '/';
                    const sFinP = sFinU.pathname.replace(/\/+$/, '') || '/';
                    const reqWasAuth = cfg.auth_path_patterns.some((p) => sReqP.toLowerCase().startsWith(p.toLowerCase()));
                    const finIsAuth = cfg.auth_path_patterns.some((p) => sFinP.toLowerCase().startsWith(p.toLowerCase()));
                    return !reqWasAuth && finIsAuth;
                  } catch (_) {
                    return true;
                  }
                };
                if (sCode === 401 || sCode === 403 || checkSpecAuth(sUrlBeforeShot)) {
                  specCache[cacheKey] = { ok: false, status: 'auth_required', code: sCode, path: '' };
                } else if (sCode >= 200 && sCode < 400) {
                  specCaptureStarted = true;
                  const sPath = path.join(cfg.out_dir, `${safeSlug}_${vpLabel}_spec.png`);
                  await sPage.screenshot({ path: sPath, fullPage: false, type: 'png' });
                  const sUrlAfterShot = sPage.url();
                  if (typeof sPage.off === 'function') sPage.off('framenavigated', onSpecFrameNav);
                  const lateSpecAuth = checkSpecAuth(sUrlAfterShot);
                  if (lateSpecAuth) {
                    try { fs.unlinkSync(sPath); } catch (_) {}
                    specCache[cacheKey] = { ok: false, status: 'auth_required', code: sCode, path: '' };
                  } else if (specNavigatedDuringCapture || sUrlAfterShot !== sUrlBeforeShot) {
                    try { fs.unlinkSync(sPath); } catch (_) {}
                    specCache[cacheKey] = { ok: false, status: 'navigated_during_capture', code: sCode, path: '' };
                  } else {
                    specCache[cacheKey] = { ok: true, status: 'captured', code: sCode, path: sPath };
                  }
                } else {
                  specCache[cacheKey] = { ok: false, status: `http_${sCode}`, code: sCode, path: '' };
                }
                if (typeof sPage.off === 'function') sPage.off('framenavigated', onSpecFrameNav);
              } catch (err) {
                specCache[cacheKey] = { ok: false, status: 'error', code: 0, path: '', error: String(err).slice(0, 180) };
              } finally {
                if (specCtx) await specCtx.close().catch(() => {});
              }
            }
            const sc = specCache[cacheKey];
            specStatus = sc.status;
            specOk = Boolean(sc.ok && sc.path);
            if (specOk) {
              shots.push({ kind: 'spec', viewport: vpLabel, path: sc.path });
              const cmpPath = path.join(cfg.out_dir, `${safeSlug}_${vpLabel}_compare.png`);
              await renderComparisonPng(browser, cmpPath, sc.path, foldPath, {
                route: item.route,
                viewport: vpLabel,
                tree_sha: cfg.tree_sha_short,
                status_code: statusCode,
                console_errors: consoleErrors.length,
                page_errors: pageErrors.length,
                spec_label: item.spec_label || item.spec_url,
                ok: routeOk && specOk,
              });
              shots.push({ kind: 'compare', viewport: vpLabel, path: cmpPath });
            }
          }
          if (!specOk) routeOk = false;

          results.push({
            source: 'browser',
            route: item.route,
            viewport: vpLabel,
            requested_url: item.url,
            final_url: finalUrl,
            status_code: statusCode,
            redirected,
            origin_changed: originChanged,
            path_changed: pathChanged,
            query_added: queryAdded,
            hash_added: hashAdded,
            unexpected_redirect: unexpectedRedirect,
            navigated_during_capture: navigatedDuringCapture,
            auth_redirected: authRedirected,
            query_bypass: effectiveQueryBypass,
            nav_error: navError,
            console_errors: consoleErrors.slice(0, 20),
            page_errors: pageErrors.slice(0, 20),
            failed_requests: failedRequests.slice(0, 20),
            dom,
            spec_url: item.spec_url || '',
            spec_status: specStatus,
            screenshots: shots,
            ok: routeOk,
          });
        }
      } finally {
        if (context) await context.close().catch(() => {});
      }
    }
    process.stdout.write(JSON.stringify({ ok: true, results }));
  } catch (err) {
    process.stderr.write(String(err && err.stack ? err.stack : err));
    process.exitCode = 1;
  } finally {
    await shutdown();
  }
})();
"""


def _route_to_slug(route: str, index: int = 0) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", route.strip("/")).strip("_") or "root"
    digest = hashlib.sha256(route.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[:32]}_{index:02d}_{digest}"


def _resolve_repo_for_capture(
    workspace: Path, repo_filter: str = ""
) -> tuple[Path, str]:
    ws = workspace.resolve()
    repos = radar.discover_repos(ws)
    if repo_filter:
        for r in repos:
            rel = "" if r == ws else r.relative_to(ws).as_posix()
            canon = receipts.canonical_repo_key(r, ws)
            if repo_filter in (r.name, rel, canon):
                return r, canon
        raise HarnessError("repo_not_found", detail={"repo": repo_filter})
    # Prefer a frontend repo (has package.json or app/ pages) when multi-repo
    for r in repos:
        if (r / "package.json").is_file() or (
            r / "apps" / "web" / "package.json"
        ).is_file():
            return r, receipts.canonical_repo_key(r, ws)
    if repos:
        r = repos[0]
        return r, receipts.canonical_repo_key(r, ws)
    return ws, receipts.canonical_repo_key(ws, ws)


def capture_visual_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    base_url: str = "",
    routes_list: Sequence[str] = (),
    auto_routes: bool = False,
    raw_paths: Sequence[str] = (),
    repo_filter: str = "",
    spec_url: str = "",
    spec_slug: str = "",
    viewports: Sequence[str] = (),
    storage_state: str = "",
    spec_storage_state: str = "",
    wait_selector: str = "",
    wait_ms: int | None = None,
    allow_query: bool = False,
    headed: bool = False,
    timeout_s: int = 30,
    author_provider: str = "",
    binary: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Capture isolated real-browser screenshots of bare default routes + optional Colophon spec."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    eff_base_url = validate_http_url(
        base_url or policy.base_url, field="base_url"
    ).rstrip("/")

    # Determine target routes
    raw_routes: list[str] = [r.strip() for r in routes_list if r.strip()]
    impact: dict[str, Any] | None = None
    if auto_routes or not raw_routes:
        impact = analyze_ui_impact(ws, raw_paths, repo_filter=repo_filter)
        for r in cast(list[str], impact.get("default_capture_routes", [])):
            if r not in raw_routes:
                raw_routes.append(r)
    if not raw_routes:
        raise HarnessError(
            "no_ui_routes_to_capture",
            detail={
                "hint": "Pass --routes /path,... or modify a UI page/component and pass --auto-routes."
            },
        )

    # Enforce bare default-route guard (no accidental `?view=manage` bypass!)
    prepared_routes: list[tuple[str, str, bool]] = []
    for raw_r in raw_routes:
        has_query = "?" in raw_r
        if has_query and not allow_query:
            raise HarnessError(
                "query_param_not_allowed_on_default_route",
                detail={
                    "route": raw_r,
                    "hint": "Default-route visual proof must capture the bare route without query params (or pass --allow-query explicitly).",
                },
            )
        norm_r = normalize_route(raw_r)
        req_path = raw_r if raw_r.startswith("/") else "/" + raw_r
        prepared_routes.append((norm_r, req_path if allow_query else norm_r, has_query))

    # Resolve spec URLs (explicit --spec-url, --spec-slug, or `.harness.toml` route_specs)
    global_spec_url = ""
    global_spec_label = ""
    if spec_url.strip():
        global_spec_url = validate_http_url(spec_url, field="spec_url")
        global_spec_label = urlparse(global_spec_url).path.strip("/") or global_spec_url
    elif spec_slug.strip():
        sites = colophon_tickets.list_sites(binary=binary)
        matched = next((s for s in sites if s["slug"] == spec_slug.strip()), None)
        if matched is None:
            raise HarnessError(
                "colophon_spec_slug_not_found", detail={"slug": spec_slug}
            )
        global_spec_url = validate_http_url(matched["url"], field="spec_url")
        global_spec_label = matched["slug"]

    route_specs_cfg = policy.route_specs_map()
    colophon_sites_cache: dict[str, str] | None = None

    def _resolve_spec_for_route(norm_r: str) -> tuple[str, str]:
        nonlocal colophon_sites_cache
        if global_spec_url:
            return global_spec_url, global_spec_label
        cfg_val = route_specs_cfg.get(norm_r, "")
        if not cfg_val:
            return "", ""
        if cfg_val.startswith(("http://", "https://")):
            return validate_http_url(cfg_val, field="route_spec"), norm_r
        if colophon_sites_cache is None:
            colophon_sites_cache = {
                s["slug"]: s["url"] for s in colophon_tickets.list_sites(binary=binary)
            }
        u = colophon_sites_cache.get(cfg_val, "")
        if not u:
            raise HarnessError(
                "colophon_spec_slug_not_found",
                detail={"route": norm_r, "slug": cfg_val},
            )
        return validate_http_url(u, field="route_spec"), cfg_val

    # Probe browser runtime
    runtime = probe_browser_runtime(ws)
    if not runtime["ready"]:
        raise HarnessError("browser_runtime_unavailable", detail=runtime)

    # Parse viewports
    eff_vps: list[tuple[int, int]] = (
        [parse_viewport(v) for v in viewports if v.strip()]
        if viewports
        else list(policy.viewports)
    )
    if not eff_vps:
        eff_vps = [(1440, 900)]

    # Validate optional storageState files
    eff_storage = (storage_state or policy.storage_state).strip()
    if eff_storage:
        sp = Path(eff_storage).expanduser()
        if not sp.is_file():
            raise HarnessError("storage_state_not_found", detail={"path": str(sp)})
        eff_storage = str(sp.resolve())
    eff_spec_storage = (spec_storage_state or policy.spec_storage_state).strip()
    if eff_spec_storage:
        ssp = Path(eff_spec_storage).expanduser()
        if not ssp.is_file():
            raise HarnessError(
                "spec_storage_state_not_found", detail={"path": str(ssp)}
            )
        eff_spec_storage = str(ssp.resolve())

    # Compute git tree fingerprint on target repo (include dirty UI files when none explicitly passed)
    target_repo, repo_key = _resolve_repo_for_capture(ws, repo_filter=repo_filter)
    fp_targets = list(raw_paths)
    if not fp_targets and impact is not None:
        fp_targets = list(cast(list[str], impact.get("ui_files_changed", [])))
    if not fp_targets:
        st = radar.git_repo_status(target_repo, target_repo)
        prefix = (
            "" if target_repo == ws else target_repo.relative_to(ws).as_posix() + "/"
        )
        fp_targets = [
            f"{prefix}{d.path}" for d in st.dirty if d.path.endswith(_UI_EXTENSIONS)
        ]
    fp = receipts.compute_tree_fingerprint(ws, fp_targets)
    # Bind repo to the resolved UI repo tree SHA when available
    repo_tree = fp.repo_trees.get(repo_key) or receipts.git_tree_sha_for_commit(
        target_repo, "HEAD"
    )
    if repo_tree:
        fp = receipts.TreeFingerprint(
            repo=repo_key,
            tree_sha=repo_tree,
            targets_hash=fp.targets_hash,
            files_digest=fp.files_digest,
            policy_hash=fp.policy_hash,
            repo_trees=fp.repo_trees,
        )

    ts = int(time.time()) if now is None else now
    vid_seed = f"vis:{fp.repo}:{fp.tree_sha}:{ts}:{secrets.token_hex(4)}"
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)

    targets_payload: list[dict[str, Any]] = []
    spec_refs: list[dict[str, str]] = []
    seen_specs: set[str] = set()
    for idx, (norm_r, req_path, q_bypass) in enumerate(prepared_routes):
        s_url, s_label = _resolve_spec_for_route(norm_r)
        if s_url and s_url not in seen_specs:
            seen_specs.add(s_url)
            spec_refs.append({"route": norm_r, "url": s_url, "label": s_label})
        targets_payload.append(
            {
                "route": norm_r,
                "url": f"{eff_base_url}{req_path}",
                "slug": _route_to_slug(norm_r, index=idx),
                "query_bypass": q_bypass,
                "spec_url": s_url,
                "spec_label": s_label,
            }
        )

    # Persist an initial `ok=False` attempt BEFORE starting the browser so ANY timeout, crash,
    # or malformed exit immediately invalidates any prior passing receipt on `(repo, tree_sha)`!
    receipts.save_visual_receipt(
        config,
        ws,
        actor,
        fingerprint=fp,
        base_url=eff_base_url,
        routes=[r for r, _, _ in prepared_routes],
        captures=[],
        spec_refs=spec_refs,
        ok=False,
        author_provider=author_provider or actor.provider,
        visual_id=visual_id,
        now=ts,
    )

    pid_file = str(out_dir / ".browser.pid")
    runner_cfg = {
        "playwright_module": runtime["playwright_module"],
        "chrome_executable": runtime["chrome_executable"],
        "headed": bool(headed),
        "no_sandbox": os.environ.get("HARNESS_CHROME_NO_SANDBOX", "").strip() == "1",
        "pid_file": pid_file,
        "viewports": [{"width": w, "height": h} for w, h in eff_vps],
        "storage_state": eff_storage,
        "spec_storage_state": eff_spec_storage,
        "wait_selector": wait_selector.strip(),
        "wait_ms": policy.wait_ms
        if wait_ms is None
        else max(0, min(15000, int(wait_ms))),
        "timeout_ms": max(5000, min(120000, int(timeout_s) * 1000)),
        "max_console_errors": policy.max_console_errors,
        "auth_path_patterns": list(policy.auth_path_patterns),
        "out_dir": str(out_dir),
        "tree_sha_short": fp.tree_sha[:12],
        "targets": targets_payload,
    }

    def _terminate_pid_file(path_str: str) -> None:
        pf = Path(path_str)
        if not pf.is_file():
            return
        try:
            bpid = int(pf.read_text(encoding="utf-8").strip())
        except OSError, ValueError:
            bpid = 0
        if bpid > 1 and bpid != os.getpid():
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(bpid, sig)
                except OSError:
                    try:
                        os.kill(bpid, sig)
                    except OSError:
                        pass
                if sig == signal.SIGTERM:
                    time.sleep(0.25)

    script_file = ""
    cfg_file = ""
    t0 = time.monotonic()
    runner_timeout = max(
        30, int(timeout_s) * max(2, len(targets_payload) * len(eff_vps) + 1)
    )
    proc_stdout = ""
    proc_stderr = ""
    proc_rc = 1
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".cjs", prefix="harness-ui-", delete=False, encoding="utf-8"
        ) as sf:
            sf.write(_PLAYWRIGHT_RUNNER_JS)
            script_file = sf.name
        os.chmod(script_file, 0o600)
        with tempfile.NamedTemporaryFile(
            "w",
            suffix=".json",
            prefix="harness-ui-cfg-",
            delete=False,
            encoding="utf-8",
        ) as cf:
            json.dump(runner_cfg, cf)
            cfg_file = cf.name
        os.chmod(cfg_file, 0o600)

        proc = subprocess.Popen(
            [runtime["node"], script_file, cfg_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            proc_stdout, proc_stderr = proc.communicate(timeout=runner_timeout)
            proc_rc = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=2)
            _terminate_pid_file(pid_file)
            shutil.rmtree(out_dir, ignore_errors=True)
            telemetry.record(
                config,
                ws,
                actor,
                "ui_visual_capture",
                ok=False,
                duration_ms=round((time.monotonic() - t0) * 1000.0, 1),
                count=0,
                meta={"visual_id": visual_id, "error": "timeout"},
                now=ts,
            )
            raise HarnessError("ui_capture_timeout") from None
    finally:
        # Always reap any surviving detached Chromium browser on nonzero exit or exception BEFORE removing pid_file!
        if proc_rc != 0:
            _terminate_pid_file(pid_file)
        for tmp_p in (script_file, cfg_file, pid_file):
            if tmp_p and os.path.exists(tmp_p):
                try:
                    os.unlink(tmp_p)
                except OSError:
                    pass

    duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
    if proc_rc != 0:
        shutil.rmtree(out_dir, ignore_errors=True)
        telemetry.record(
            config,
            ws,
            actor,
            "ui_visual_capture",
            ok=False,
            duration_ms=duration_ms,
            count=0,
            meta={"visual_id": visual_id, "error": "runner_failed"},
            now=ts,
        )
        raise HarnessError(
            "ui_capture_failed",
            detail={"stderr": (proc_stderr or proc_stdout).strip()[:400]},
        )
    try:
        parsed = json.loads(proc_stdout)
    except ValueError:
        shutil.rmtree(out_dir, ignore_errors=True)
        telemetry.record(
            config,
            ws,
            actor,
            "ui_visual_capture",
            ok=False,
            duration_ms=duration_ms,
            count=0,
            meta={"visual_id": visual_id, "error": "invalid_output"},
            now=ts,
        )
        raise HarnessError(
            "ui_capture_invalid_output",
            detail={"stdout": proc_stdout[:300]},
        ) from None

    raw_results = cast(list[dict[str, Any]], parsed.get("results") or [])
    verified_captures: list[dict[str, Any]] = []
    expected_count = len(targets_payload) * len(eff_vps)
    all_ok = len(raw_results) == expected_count and expected_count > 0
    for item in raw_results:
        shots_verified: list[dict[str, Any]] = []
        for s in cast(list[dict[str, Any]], item.get("screenshots") or []):
            p = Path(str(s["path"]))
            if p.is_file():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
                digest, size_b, w, h = _sha256_file(p)
                shots_verified.append(
                    {
                        "kind": str(s.get("kind", "fold")),
                        "viewport": str(s.get("viewport", "")),
                        "path": str(p.resolve()),
                        "sha256": digest,
                        "bytes": size_b,
                        "width": w,
                        "height": h,
                    }
                )
        cap_ok = bool(item.get("ok")) and bool(shots_verified)
        if not cap_ok:
            all_ok = False
        verified_captures.append({**item, "screenshots": shots_verified, "ok": cap_ok})

    receipt = receipts.finalize_visual_receipt(
        config,
        ws,
        visual_id=visual_id,
        captures=verified_captures,
        spec_refs=spec_refs,
        ok=all_ok,
        now=ts,
    )
    telemetry.record(
        config,
        ws,
        actor,
        "ui_visual_capture",
        ok=all_ok,
        duration_ms=duration_ms,
        count=len(verified_captures),
        meta={
            "visual_id": visual_id,
            "routes": [r for r, _, _ in prepared_routes],
            "specs": len(spec_refs),
            "viewports": [f"{w}x{h}" for w, h in eff_vps],
            "auth_redirects": sum(
                1 for c in verified_captures if c.get("auth_redirected")
            ),
            "console_errors": sum(
                len(cast(list[Any], c.get("console_errors", [])))
                for c in verified_captures
            ),
            "page_errors": sum(
                len(cast(list[Any], c.get("page_errors", [])))
                for c in verified_captures
            ),
        },
        now=ts,
    )
    return {
        "ok": all_ok,
        "visual_id": visual_id,
        "duration_ms": duration_ms,
        "artifact_dir": str(out_dir),
        "receipt": receipt,
        "default_view_traps": impact.get("default_view_traps", []) if impact else [],
    }


def attach_visual_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    route: str,
    image_path: Path,
    spec_image_path: Path | None = None,
    compare_image_path: Path | None = None,
    base_url: str = "",
    spec_url: str = "",
    viewport: str = "",
    repo_filter: str = "",
    raw_paths: Sequence[str] = (),
    author_provider: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Attach pre-captured PNG screenshot(s) into a verified Tree-SHA visual proof receipt."""
    ws = workspace.resolve()
    if "?" in route:
        raise HarnessError(
            "query_param_not_allowed_on_default_route",
            detail={"route": route},
        )
    norm_r = normalize_route(route)

    src_main = image_path.expanduser()
    if src_main.is_symlink() or not src_main.is_file():
        raise HarnessError("invalid_png_artifact", detail={"path": str(src_main)})
    _, _, main_w, main_h = _sha256_file(
        src_main
    )  # validates full decodable PNG before creating dir

    if viewport.strip():
        vp = parse_viewport(viewport)
        vp_label = f"{vp[0]}x{vp[1]}"
        if not receipts.fold_dims_match_viewport(main_w, main_h, vp_label):
            raise HarnessError(
                "invalid_png_dimensions",
                detail={
                    "viewport": vp_label,
                    "actual": f"{main_w}x{main_h}",
                },
            )
    else:
        vp_label = f"{main_w}x{main_h}"

    target_repo, repo_key = _resolve_repo_for_capture(ws, repo_filter=repo_filter)
    fp_targets = list(raw_paths)
    if not fp_targets:
        st = radar.git_repo_status(target_repo, target_repo)
        prefix = (
            "" if target_repo == ws else target_repo.relative_to(ws).as_posix() + "/"
        )
        fp_targets = [
            f"{prefix}{d.path}" for d in st.dirty if d.path.endswith(_UI_EXTENSIONS)
        ]
    fp = receipts.compute_tree_fingerprint(ws, fp_targets)
    repo_tree = fp.repo_trees.get(repo_key) or receipts.git_tree_sha_for_commit(
        target_repo, "HEAD"
    )
    if repo_tree:
        fp = receipts.TreeFingerprint(
            repo=repo_key,
            tree_sha=repo_tree,
            targets_hash=fp.targets_hash,
            files_digest=fp.files_digest,
            policy_hash=fp.policy_hash,
            repo_trees=fp.repo_trees,
        )

    ts = int(time.time()) if now is None else now
    vid_seed = (
        f"vis-attach:{fp.repo}:{fp.tree_sha}:{norm_r}:{ts}:{secrets.token_hex(4)}"
    )
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)

    slug = _route_to_slug(norm_r)
    shots: list[dict[str, Any]] = []
    for kind, src in (
        ("fold", src_main),
        ("spec", spec_image_path.expanduser() if spec_image_path else None),
        ("compare", compare_image_path.expanduser() if compare_image_path else None),
    ):
        if src is None:
            continue
        if src.is_symlink() or not src.is_file():
            shutil.rmtree(out_dir, ignore_errors=True)
            raise HarnessError("invalid_png_artifact", detail={"path": str(src)})
        dest = out_dir / f"{slug}_{vp_label}_{kind}.png"
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o600)
        digest, size_b, w, h = _sha256_file(dest)
        if kind in ("fold", "spec") and not receipts.fold_dims_match_viewport(
            w, h, vp_label
        ):
            shutil.rmtree(out_dir, ignore_errors=True)
            raise HarnessError(
                "invalid_png_dimensions",
                detail={"kind": kind, "viewport": vp_label, "actual": f"{w}x{h}"},
            )
        shots.append(
            {
                "kind": kind,
                "viewport": vp_label,
                "path": str(dest.resolve()),
                "sha256": digest,
                "bytes": size_b,
                "width": w,
                "height": h,
            }
        )

    eff_base = validate_http_url(base_url, field="base_url") if base_url.strip() else ""
    spec_refs = (
        [
            {
                "route": norm_r,
                "url": validate_http_url(spec_url, field="spec_url"),
                "label": "attached",
            }
        ]
        if spec_url.strip()
        else []
    )
    capture: dict[str, Any] = {
        "source": "attached",
        "route": norm_r,
        "viewport": vp_label,
        "requested_url": f"{eff_base.rstrip('/')}{norm_r}" if eff_base else norm_r,
        "final_url": f"{eff_base.rstrip('/')}{norm_r}" if eff_base else norm_r,
        "status_code": 200,
        "redirected": False,
        "auth_redirected": False,
        "query_bypass": False,
        "nav_error": "",
        "console_errors": [],
        "page_errors": [],
        "failed_requests": [],
        "dom": {},
        "spec_url": spec_url.strip(),
        "spec_status": "attached" if spec_image_path else "",
        "screenshots": shots,
        "ok": True,
    }
    receipt = receipts.save_visual_receipt(
        config,
        ws,
        actor,
        fingerprint=fp,
        base_url=eff_base,
        routes=[norm_r],
        captures=[capture],
        spec_refs=spec_refs,
        ok=True,
        author_provider=author_provider or actor.provider,
        visual_id=visual_id,
        now=ts,
    )
    telemetry.record(
        config,
        ws,
        actor,
        "ui_visual_capture",
        ok=True,
        count=1,
        meta={"visual_id": visual_id, "routes": [norm_r], "attached": True},
        now=ts,
    )
    return {
        "ok": True,
        "visual_id": visual_id,
        "artifact_dir": str(out_dir),
        "receipt": receipt,
    }


def evaluate_visual_gate(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_key: str,
    tree_sha: str,
    changed_files: Sequence[str],
    ref: str = "",
    require_visual: bool = False,
    require_review: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Evaluate UI route impact & Tree-SHA visual proof compliance for `land` / `land-check`."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    eff_require_review = bool(require_review or policy.require_visual_review)
    # Requiring visual review ALWAYS implies requiring visual proof (never fail open!).
    eff_require_visual = bool(
        require_visual or policy.require_visual_proof or eff_require_review
    )

    impact = analyze_ui_impact(ws, changed_files, repo_filter=repo_key, ref=ref)
    default_routes = cast(list[str], impact["default_capture_routes"])
    traps = cast(list[dict[str, Any]], impact["default_view_traps"])
    ui_changed = cast(list[str], impact["ui_files_changed"])

    latest_any = (
        receipts.latest_visual_receipt(config, ws, repo=repo_key, tree_sha=tree_sha)
        if tree_sha
        else None
    )
    # A recorded `fail` visual review verdict ALWAYS blocks even for dynamic-only UI changes!
    explicitly_rejected = bool(
        latest_any is not None and latest_any.get("review_verdict") == "fail"
    )

    if not default_routes and not traps and not explicitly_rejected:
        return {
            "ui_touched": bool(ui_changed),
            "required": False,
            "ok": True,
            "affected_routes": impact["affected_routes"],
            "default_capture_routes": [],
            "dynamic_routes": impact["dynamic_routes"],
            "default_view_traps": [],
            "visual_receipt": latest_any,
            "reasons": [],
            "warnings": [],
            "visual_issues": [],
        }

    req_viewports = (
        [f"{w}x{h}" for w, h in policy.viewports]
        if policy.has_explicit_viewports
        else []
    )
    route_specs_cfg = policy.route_specs_map()
    req_spec_routes = [r for r in default_routes if r in route_specs_cfg]

    valid_receipt: dict[str, Any] | None = None
    reasons: list[str] = []
    if tree_sha and default_routes:
        valid_receipt, reasons = receipts.lookup_fresh_visual_receipt(
            config,
            ws,
            repo=repo_key,
            tree_sha=tree_sha,
            required_routes=default_routes,
            required_viewports=req_viewports,
            required_spec_routes=req_spec_routes,
            require_review=eff_require_review,
            now=now,
        )
    elif default_routes:
        reasons = ["Could not resolve git tree SHA to match a visual proof receipt."]
    elif explicitly_rejected and latest_any is not None:
        reasons = [
            f"Visual receipt {latest_any['visual_id']} was rejected by reviewer "
            f"({latest_any.get('reviewer_provider') or 'unknown'}): "
            f"{latest_any.get('review_summary') or 'VISUAL_CHANGES_REQUESTED'}."
        ]

    warnings: list[str] = []
    visual_issues: list[dict[str, Any]] = []

    routes_arg = ",".join(default_routes[:6])
    base_hint = policy.base_url or "http://localhost:3000"
    capture_cmd = f"harness ui capture --url {base_hint} --routes {routes_arg}"

    for trap in traps:
        warnings.append(
            f"Default-view query-param trap at {trap['path']}:{trap['line']} — verify bare default route without query params."
        )
        visual_issues.append(
            {
                "rule": trap["rule"],
                "path": trap["path"],
                "line": trap["line"],
                "message": trap["message"],
                "fix": trap["fix"],
                "command": capture_cmd if default_routes else "harness ui routes",
            }
        )

    if valid_receipt is not None and valid_receipt.get("review_verdict") == "pass":
        if not valid_receipt.get("cross_provider", True):
            warnings.append(
                f"Visual review on {valid_receipt['visual_id']} came from same provider "
                f"({valid_receipt['reviewer_provider']}) as author ({valid_receipt['author_provider']}); "
                "recommend opposite-provider visual review via `harness consult --visual`."
            )

    if (default_routes and valid_receipt is None) or explicitly_rejected:
        msg = (
            f"UI diff affects bare default route(s) ({', '.join(default_routes[:6])}): "
            + "; ".join(reasons[:2])
            if default_routes
            else "; ".join(reasons[:2])
        )
        warnings.append(msg)
        visual_issues.append(
            {
                "rule": "ui.visual_proof_required"
                if (eff_require_visual or explicitly_rejected)
                else "ui.visual_proof_advisory",
                "path": str(impact["affected_routes"][0]["page_file"])
                if impact["affected_routes"]
                else repo_key,
                "line": 1,
                "message": msg,
                "fix": f"Run `{capture_cmd}` and visually verify screenshots with `harness consult --visual`."
                if default_routes
                else "Address the visual review findings and re-record a passing visual proof receipt.",
                "command": capture_cmd if default_routes else "harness ui status",
            }
        )

    blocking = (
        eff_require_visual and bool(default_routes) and valid_receipt is None
    ) or explicitly_rejected
    return {
        "ui_touched": True,
        "required": eff_require_visual,
        "ok": not blocking,
        "affected_routes": impact["affected_routes"],
        "default_capture_routes": default_routes,
        "dynamic_routes": impact["dynamic_routes"],
        "default_view_traps": traps,
        "visual_receipt": valid_receipt or latest_any,
        "reasons": reasons if blocking else [],
        "warnings": warnings,
        "visual_issues": visual_issues,
    }


def format_ui_routes_text(
    impact: Mapping[str, Any], specs: Sequence[Mapping[str, Any]] = ()
) -> str:
    affected = cast(list[dict[str, Any]], impact.get("affected_routes", []))
    traps = cast(list[dict[str, Any]], impact.get("default_view_traps", []))
    lines = [
        f"UI Impact ({Path(str(impact.get('workspace', '.'))).name}): "
        f"{len(cast(list[Any], impact.get('ui_files_changed', [])))} UI file(s) -> "
        f"{len(affected)} affected route(s), {len(traps)} default-view trap(s)"
    ]
    if affected:
        for a in affected[:20]:
            tag = " [dynamic]" if a.get("dynamic") else " [default]"
            via = " -> ".join(cast(list[str], a.get("via", []))[:4])
            lines.append(f"  {a['route']}{tag}  ({a['repo']}: {via})")
    else:
        lines.append("  No affected page routes detected.")
    if traps:
        lines.append("Default-view query-param traps:")
        for t in traps[:10]:
            lines.append(f"  [!] {t['path']}:{t['line']} — {t['message']}")
    if specs:
        lines.append("Matching Colophon design specs:")
        for s in specs[:8]:
            label = s.get("slug") or s.get("title") or s.get("source")
            route_p = f" [{s['route']}]" if s.get("route") else ""
            lines.append(
                f"  - {label}{route_p} ({s.get('visibility', '')}) -> {s.get('url', '')}"
            )
    return "\n".join(lines)


def format_visual_receipt_text(rec: Mapping[str, Any] | None) -> str:
    if rec is None:
        return "Visual proof: none recorded yet. Run `harness ui capture --url <base-url> --auto-routes`."
    status = "OK" if rec.get("ok") else "FAILED"
    routes_s = ", ".join(cast(list[str], rec.get("routes", []))) or "(none)"
    review = str(rec.get("review_verdict", "pending"))
    if rec.get("reviewer_provider"):
        xp = "cross-provider" if rec.get("cross_provider") else "same-provider"
        review = f"{review} ({rec['reviewer_provider']}, {xp})"
    lines = [
        f"Visual Receipt {rec['visual_id']} [{status}] ({rec['repo']} @ {str(rec['tree_sha'])[:12]}):",
        f"  routes:  {routes_s}",
        f"  review:  {review}",
    ]
    if rec.get("base_url"):
        lines.append(f"  base:    {rec['base_url']}")
    for cap in cast(list[dict[str, Any]], rec.get("captures", [])):
        ce = len(cast(list[Any], cap.get("console_errors", [])))
        pe = len(cast(list[Any], cap.get("page_errors", [])))
        flags: list[str] = []
        if cap.get("auth_redirected"):
            flags.append("AUTH-REDIRECTED")
        if cap.get("query_bypass"):
            flags.append("QUERY-BYPASS")
        dom = cast(dict[str, Any], cap.get("dom") or {})
        if dom.get("horizontal_overflow"):
            flags.append(f"OVERFLOW+{dom.get('overflow_px', 0)}px")
        if dom.get("broken_images"):
            flags.append(f"BROKEN-IMG={dom['broken_images']}")
        flag_str = (" [" + ", ".join(flags) + "]") if flags else ""
        lines.append(
            f"  - {cap['route']} ({cap.get('viewport', '')}): HTTP {cap.get('status_code', 0)}, "
            f"console_err={ce}, page_err={pe}{flag_str}"
        )
        for shot in cast(list[dict[str, Any]], cap.get("screenshots", [])):
            lines.append(
                f"      {shot['kind']}: {shot['path']} ({shot.get('width', 0)}x{shot.get('height', 0)}, sha256={str(shot.get('sha256', ''))[:12]})"
            )
    return "\n".join(lines)
