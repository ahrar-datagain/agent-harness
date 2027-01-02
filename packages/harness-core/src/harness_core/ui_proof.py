from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, NoReturn, cast
from urllib.parse import urlparse

from harness_core import (
    colophon_tickets,
    files,
    parity,
    paths,
    radar,
    receipts,
    routes,
    ui_config_inputs,
    ui_exports,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline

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
_PAGE_NAMES: Final[frozenset[str]] = frozenset({"page.tsx", "page.ts", "page.jsx", "page.js"})
_LAYOUT_NAMES: Final[frozenset[str]] = frozenset({"layout.tsx", "layout.ts", "layout.jsx", "layout.js"})
_TEST_FILE_RE: Final = re.compile(
    r"(^|/)(__tests__|e2e|playwright|stories)/|\.(test|spec|stories)\.[a-z]+$",
    re.IGNORECASE,
)
_IMPORT_RE: Final = re.compile(r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|import\(\s*['"]([^'"]+)['"]\s*\)""")
_DEFAULT_VIEW_TRAP_RES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "query_param_view_gate",
        re.compile(
            r"""\b(?:searchParams|params|query)\s*\.\s*(?:get|has)\(\s*['"](?:view|mode|tab|screen|panel|layout|ui|version|manage|registry|new|legacy)['"]\s*\)"""
        ),
    ),
    (
        "query_param_boolean_branch",
        re.compile(r"""\b(?:searchParams|params)\s*\.\s*has\(\s*['"][^'"]+['"]\s*\)\s*(?:\|\||&&|\?)"""),
    ),
)
_TOKEN_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
_VIEWPORT_RE: Final = re.compile(r"^(\d{3,4})x(\d{3,4})$")
_BLOCKED_METADATA_HOSTS: Final[frozenset[str]] = frozenset({"metadata.google.internal", "metadata.goog", "169.254.169.254"})
_UNREAD: Final = (
    "require_evaluator",
    "version_url",
    "allowed_origins",
    "frontend_repo",
    "backend_repo",
    "require_walkthrough",
    "assertions",
    "storage_state",
    "spec_storage_state",
    "frontend_sha_field",
    "backend_sha_field",
    "deployment_id_field",
    "wait_ms",
    "max_console_errors",
    "auth_path_patterns",
    "require_visual_review",
)


@dataclass(frozen=True)
class UiPolicy:
    require_visual_proof: bool = False
    base_url: str = ""
    viewports: tuple[tuple[int, int], ...] = ((1440, 900),)
    has_explicit_viewports: bool = False
    route_specs: tuple[tuple[str, str], ...] = ()
    ignore_routes: tuple[str, ...] = ()
    source: str = "default"
    unread: tuple[str, ...] = ()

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
        raise HarnessError("invalid_http_url", detail={"field": field, "url": cleaned[:160]}) from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not host:
        raise HarnessError(
            "invalid_http_url",
            detail={"field": field, "url": cleaned[:160]},
        )
    if parsed.username is not None or parsed.password is not None:
        raise HarnessError(
            "invalid_http_url",
            detail={"field": field, "reason": "userinfo_not_allowed"},
        )
    if host in _BLOCKED_METADATA_HOSTS:
        raise HarnessError("invalid_http_url", detail={"field": field, "host": host})
    try:
        ip = ipaddress.ip_address(host)
        check_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                check_ips.append(ip.ipv4_mapped)
            # An IPv4 address can also be written like this: https://www.rfc-editor.org/rfc/rfc2765#section-2.1
            if ip in ipaddress.IPv6Network("::ffff:0:0:0/96"):
                check_ips.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        for cand_ip in check_ips:
            if (
                cand_ip.is_link_local
                or cand_ip.is_unspecified
                or cand_ip.is_multicast
                or (isinstance(cand_ip, ipaddress.IPv4Address) and (cand_ip.is_reserved or cand_ip.packed[0] == 0))
            ):
                raise HarnessError("invalid_http_url", detail={"field": field, "host": host})
    except ValueError:
        pass
    return cleaned


def load_ui_policy(workspace: Path) -> UiPolicy:
    ui, path = workspace_policy.section_with_source(workspace, "ui")
    if path is None:
        return UiPolicy()
    defaults = UiPolicy()

    def bad(key: str, reason: str = "invalid_value") -> NoReturn:
        raise HarnessError(
            "workspace_policy_invalid",
            detail={"file": path.name, "key": f"ui.{key}", "reason": reason},
        )

    for key in ui:
        if key not in (*UiPolicy.__dataclass_fields__, *_UNREAD) or key in (
            "source",
            "has_explicit_viewports",
            "unread",
        ):
            bad(key, "unknown_key")

    def text(key: str) -> str:
        value = ui.get(key)
        if key not in ui:
            return getattr(defaults, key)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            bad(key, "expected_nonempty_string")
        return value.strip()

    def flag(key: str) -> bool:
        value = ui.get(key, False)
        if type(value) is not bool:
            bad(key, "expected_bool")
        return value

    def strings(key: str) -> tuple[str, ...]:
        raw = ui.get(key, [])
        if not isinstance(raw, list):
            bad(key, "expected_array")
        values: list[str] = []
        for i, item in enumerate(cast(list[object], raw)):
            if not isinstance(item, str) or not item.strip():
                bad(f"{key}.{i}", "expected_nonempty_string")
            values.append(item.strip())
        return tuple(values)

    def http(value: str, key: str) -> str:
        if "\\" in value or any(ch.isspace() or not ch.isprintable() for ch in value):
            bad(key, "invalid_http_url")
        try:
            return validate_http_url(value, field=key)
        except HarnessError:
            bad(key, "invalid_http_url")

    base = text("base_url")
    if base:
        base = http(base, "base_url")
        if "?" in base or "#" in base:
            bad("base_url", "expected_base_url")

    viewports: list[tuple[int, int]] = []
    for idx, raw in enumerate(strings("viewports")):
        try:
            viewports.append(parse_viewport(raw))
        except HarnessError:
            bad(f"viewports.{idx}", "invalid_viewport")
    if "viewports" in ui and not viewports:
        bad("viewports", "empty_array")

    def route(value: str, key: str) -> str:
        if not value.strip() or "?" in value or "#" in value:
            bad(key, "expected_bare_route")
        return normalize_route(value)

    specs = ui.get("route_specs", {})
    if not isinstance(specs, dict):
        bad("route_specs", "expected_table")
    routes: dict[str, str] = {}
    for raw_route, target in cast(dict[str, object], specs).items():
        name = route(raw_route, "route_specs")
        if name in routes or not isinstance(target, str) or not target.strip():
            bad("route_specs")
        target = target.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", target):
            http(target, "route_specs")
        routes[name] = target

    return UiPolicy(
        require_visual_proof=flag("require_visual_proof"),
        base_url=base,
        viewports=tuple(viewports) or defaults.viewports,
        has_explicit_viewports=bool(viewports),
        route_specs=tuple(routes.items()),
        ignore_routes=tuple(route(r, "ignore_routes") for r in strings("ignore_routes")),
        source=str(path),
        unread=tuple(key for key in _UNREAD if key in ui),
    )


_NOT_JSON: Final = re.compile(
    r"""("(?:\\.|[^"\\])*"?)|//[^\n]*|/\*.*?(?:\*/|\Z)|,(?=(?:\s|//[^\n]*|/\*(?>.*?\*/))*+[}\]])""",
    re.DOTALL,
)


def _strip_jsonc_comments(text: str) -> str:
    return _NOT_JSON.sub(lambda found: found[1] or "", text)


def _read_tsconfig_text(repo: Path, rel_path: str, *, ref: str = "") -> str | None:
    if ref.strip():
        proc = subprocess.run(
            ["git", "-C", str(repo), "show", f"{ref.strip()}:{rel_path}"],
            capture_output=True,
            text=True,
            timeout=10,
            env=offline(),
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
            full_target = f"{cfg_dir}/{joined}".strip("/") if cfg_dir else joined.strip("/")
            aliases.append((cfg_dir, p_clean, full_target))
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
    traps: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for rel in sorted(set(target_files)):
        if _TEST_FILE_RE.search(rel):
            continue
        text = js_sources.get(rel)
        if not text:
            continue
        if "searchParams" not in text and "params." not in text and "query." not in text:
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
                            "fix": ("Capture the bare default route, without `?view=...` query params, and inspect it visually."),
                        }
                    )
                    break
    return traps


def _collect_js_sources_for_repo(repo: Path, *, ref: str = "") -> dict[str, str]:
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
    tree_sha: str | None = None,
    config_inputs: ui_config_inputs.Inputs | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    ignored = set(policy.ignore_routes)
    repos = radar.discover_repos(ws)
    inputs = config_inputs or ui_config_inputs.inspect(ws, repos, ref)
    selected: set[str] = set()
    unread: dict[Path, parity.Broken] = {}
    if raw_paths:
        selected.update(norm for raw in raw_paths if (norm := radar.normalize_claim_path(ws, raw)))
    else:
        states, unread = parity.apart(repos, lambda r: radar.git_repo_status(r, r))
        selected.update((r / d.path).relative_to(ws).as_posix() for r, st in states.items() for d in st.dirty)
    configured = inputs.affected(selected)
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

    by_repo: dict[Path, list[str]] = {r: [] for r in repos if r in configured}
    for norm in selected:
        full = ws / norm
        for r in sorted(repos, key=lambda p: len(p.parts), reverse=True):
            if full.is_relative_to(r):
                by_repo.setdefault(r, []).append(full.relative_to(r).as_posix())
                break

    affected: list[dict[str, Any]] = []
    config_problems: list[str] = []
    config_causes: list[str] = []
    traps: list[dict[str, Any]] = []
    ui_files_changed: list[str] = []
    seen_route_keys: set[tuple[str, str]] = set()

    for repo in sorted(by_repo, key=lambda p: str(p)):
        repo_label = "" if repo == ws else repo.relative_to(ws).as_posix()
        display_repo = receipts.canonical_repo_key(repo, ws)
        changed = sorted({p for p in by_repo[repo] if p.endswith(_UI_EXTENSIONS) and not _TEST_FILE_RE.search(p)})
        triggers = configured.get(repo, {})
        config_problems.extend(inputs.origins(repo, triggers))
        config_causes.extend(inputs.causes(repo, triggers))
        if not changed and not triggers:
            continue
        ui_files_changed.extend(triggers.values())
        for c in changed:
            ui_files_changed.append(f"{repo_label}/{c}" if repo_label else c)

        path = changed[0] if changed else ""
        base = None
        if not ref and len(changed) == 1 and path.endswith(_JS_TS_EXTENSIONS) and Path(path).name not in _PAGE_NAMES | _LAYOUT_NAMES:
            base = ui_exports.baseline(repo, path)
        js_sources = _collect_js_sources_for_repo(repo, ref=ref)
        if not js_sources:
            continue

        traps.extend(detect_default_view_traps(js_sources, changed, repo_label=repo_label))

        page_files: dict[str, str] = {}
        for rel in js_sources:
            if Path(rel).name in _PAGE_NAMES and (location := inputs.locate(rel)):
                page_files[rel] = normalize_route(location.url)

        if not page_files:
            continue

        known_files = set(js_sources) | set(changed)
        aliases = _load_ts_path_aliases(repo, ref=ref)
        rev_graph: dict[str, set[str]] = {}
        check_types = (
            not ref and any(name.endswith((".ts", ".tsx")) for name in changed) and any("import" in text and "type" in text for text in js_sources.values())
        )
        occurrences: dict[str, dict[tuple[int, int], str]] = {}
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
                    if check_types:
                        occurrences.setdefault(rel, {})[m.span()] = target

        if base and path in rev_graph:
            rev_graph[path].difference_update(ui_exports.independent_pages(repo, base, tree_sha, path, js_sources, page_files, rev_graph, _JS_TS_EXTENSIONS))
            ui_exports.remove_fixed_calls(repo, base, tree_sha, path, js_sources, page_files, rev_graph, _JS_TS_EXTENSIONS)

        if occurrences:
            ui_exports.remove_type_imports(repo, tree_sha, changed, js_sources, page_files, rev_graph, occurrences, _JS_TS_EXTENSIONS)

        sorted_pages = sorted(page_files.items(), key=lambda kv: ("[" in kv[1], kv[1], kv[0]))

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

        if triggers:
            apps = {config.parent: (config, trigger) for config, trigger in triggers.items()}
            for page in page_files:
                if (location := inputs.locate(page)) and (app := apps.get(repo / location.root)):
                    config_path, trigger = app
                    _record_page(page, list(dict.fromkeys((trigger, config_path.relative_to(repo).as_posix(), page))))

    affected.sort(key=lambda item: (bool(item["dynamic"]), str(item["route"])))
    default_capture_routes = [str(a["route"]) for a in affected if not a.get("dynamic")]
    dynamic_routes = [str(a["route"]) for a in affected if a.get("dynamic")]

    return {
        "workspace": str(ws),
        "ui_files_changed": sorted(set(ui_files_changed)),
        "config_problems": config_problems,
        "config_causes": config_causes,
        "unread": [repo.name for repo in unread],
        "affected_routes": affected,
        "default_capture_routes": default_capture_routes,
        "dynamic_routes": dynamic_routes,
        "default_view_traps": traps,
        "policy": {
            "require_visual_proof": policy.require_visual_proof,
            "base_url": policy.base_url,
            "viewports": [f"{w}x{h}" for w, h in policy.viewports] if policy.has_explicit_viewports else [],
            "source": policy.source,
        },
    }


# harness: commands-about screens
def attach_command(pages: Sequence[Mapping[str, Any]], sizes: Sequence[str], files: Sequence[str], *, spec_routes: Collection[str] | None = None) -> str:
    pictures: list[str] = []
    for page in pages:
        said = f"<a page of {page['route']}>" if page["dynamic"] else str(page["route"])
        for size in sizes or [""]:
            at = f" at {size}" if size else ""
            pictures += [f"--route={said}", f"--image=<PNG of {page['route']}{at}>"]
            if size:
                pictures.append(f"--viewport={size}")
            if spec_routes is None:
                pictures.append(f"--spec-image=<design PNG of {page['route']}{at} or nothing if optional>")
            elif spec_routes:
                spec = f"<design PNG of {page['route']}{at}>" if page["route"] in spec_routes else NOTHING
                pictures.append(f"--spec-image={spec}")
    return shlex.join(
        [
            *("harness", "ui", "attach", f"--repo={pages[0]['repo']}", *pictures),
            *("--", *files),
        ]
    )


def routes_said(routes: Sequence[str]) -> str:
    more = len(routes) - 6
    return ", ".join(routes[:6]) + (f" and {more} more" if more > 0 else "")


def _route_tokens(route: str) -> set[str]:
    norm = normalize_route(route).strip("/")
    if not norm:
        return set()
    return {tok for tok in _TOKEN_SPLIT_RE.split(norm.lower()) if len(tok) >= 3 and tok not in ("app", "api", "web", "new", "edit", "view")}


@workspace_policy.only_shows()
def discover_design_specs(
    workspace: Path,
    *,
    routes_list: Sequence[str] = (),
    ticket_key: str = "",
    query: str = "",
    include_remote: bool = True,
    binary: str | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    configured = policy.route_specs_map()

    specs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    norm_routes = [normalize_route(r) for r in routes_list if r.strip()]
    unresolved_slugs: list[tuple[str, str]] = []
    covered_routes: set[str] = set()

    for r_key, target in configured.items():
        if norm_routes and r_key not in norm_routes:
            continue
        if target.startswith(("http://", "https://")):
            if target not in seen_urls:
                seen_urls.add(target)
                specs.append(
                    {
                        "route": r_key,
                        "slug": "",
                        "url": target,
                        "visibility": "configured",
                        "source": "workspace_config",
                    }
                )
            covered_routes.add(r_key)
        else:
            unresolved_slugs.append((r_key, target))

    needs_remote = bool(
        include_remote
        and (
            unresolved_slugs
            or ticket_key.strip()
            or query.strip()
            or (norm_routes and any(r not in covered_routes for r in norm_routes))
            or (not norm_routes and not specs)
        )
    )

    colophon_sites: list[dict[str, str]] = []
    colophon_available = False
    colophon_error = ""
    if needs_remote:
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
    for r_key, slug in unresolved_slugs:
        matched_site = site_by_slug.get(slug)
        if matched_site:
            url = matched_site["url"]
            if url not in seen_urls:
                seen_urls.add(url)
                specs.append(
                    {
                        "route": r_key,
                        "slug": slug,
                        "url": url,
                        "visibility": matched_site["visibility"],
                        "source": "workspace_config",
                    }
                )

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
                    scored.append((overlap * 10 + vis_bonus + design_bonus, overlap, site))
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


def probe_browser_runtime() -> dict[str, Any]:
    node_bin = shutil.which("node") or ""
    pw_module = ""
    env_pw = os.environ.get("HARNESS_PLAYWRIGHT_MODULE", "").strip()
    home = Path.home()

    trusted_candidates: list[Path] = []
    if env_pw:
        trusted_candidates.append(Path(env_pw))
    trusted_candidates.extend(
        [
            home / ".local/lib/node_modules/agent-browser/node_modules/playwright-core",
            home / ".local/lib/node_modules/playwright-core",
            home / ".local/lib/node_modules/playwright",
            Path("/usr/local/lib/node_modules/playwright-core"),
            Path("/usr/lib/node_modules/playwright-core"),
            Path("/opt/homebrew/lib/node_modules/playwright-core"),
            Path("/opt/homebrew/lib/node_modules/playwright"),
            Path("/opt/homebrew/lib/node_modules/agent-browser/node_modules/playwright-core"),
        ]
    )
    for cand in trusted_candidates:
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
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ):
            found = name if (name.startswith("/") and Path(name).is_file()) else shutil.which(name)
            if found:
                chrome_bin = found
                break
    ready = bool(node_bin and pw_module and chrome_bin)
    return {
        "ready": ready,
        "node": node_bin,
        "playwright_module": pw_module,
        "chrome_executable": chrome_bin,
        "reason": ("" if ready else "Install Node.js, `npm install -g playwright-core` and Chrome or Chromium."),
    }


def _route_to_slug(route: str, index: int = 0) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", route.strip("/")).strip("_") or "root"
    digest = hashlib.sha256(route.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[:32]}_{index:02d}_{digest}"


def _resolve_repo_for_capture(
    workspace: Path,
    repo_filter: str = "",
    files: Sequence[str] = (),
    *,
    among: Collection[str] = (),
) -> tuple[Path, str]:
    ws = workspace.resolve()
    screens = [f for f in files if f.endswith(_UI_EXTENSIONS) or (ws / f).is_dir()]
    if screens and not repo_filter:
        own = receipts.files_by_repository(ws, screens).keys() - {""}
        if len(own) > 1:
            raise HarnessError(
                "ui_files_in_several_repositories",
                detail={
                    "count": len(own),
                    "hint": "one_capture_for_each_with_--repo",
                },
            )
        repo_filter = "".join(own)
    repos = radar.discover_repos(ws)
    if repo_filter:
        for r in repos:
            rel = "" if r == ws else r.relative_to(ws).as_posix()
            canon = receipts.canonical_repo_key(r, ws)
            if repo_filter in (r.name, rel, canon):
                return r, canon
        raise HarnessError("repo_not_found", detail={"repo": repo_filter})
    if among:
        repos = [r for r in repos if receipts.canonical_repo_key(r, ws) in among]
    for r in repos:
        if (r / "package.json").is_file() or (r / "apps" / "web" / "package.json").is_file():
            return r, receipts.canonical_repo_key(r, ws)
    if repos:
        r = repos[0]
        return r, receipts.canonical_repo_key(r, ws)
    return ws, receipts.canonical_repo_key(ws, ws)


NOTHING: Final = "nothing"


def _picture(given: Path) -> tuple[Path, int, int]:
    source = given.expanduser()
    if source.is_file():
        with source.open("rb") as image:
            if size := receipts.png_size(image.read(24)):
                return source, *size
    raise HarnessError("invalid_png_artifact", detail={"path": str(source)})


def attach_visual_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    pictures: Sequence[tuple[str, Path]],
    before: Sequence[Path | None] = (),
    spec_images: Sequence[Path | None] = (),
    compare_images: Sequence[Path | None] = (),
    base_url: str = "",
    spec_url: str = "",
    viewports: Sequence[str] = (),
    repo_filter: str = "",
    raw_paths: Sequence[str] = (),
    author_provider: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    for name, values in (("before", before), ("spec", spec_images), ("compare", compare_images), ("viewport", viewports)):
        if values and len(values) != len(pictures):
            raise HarnessError(f"one_{name}_for_each_picture", detail={"pictures": len(pictures), name: len(values)})
    required_specs = load_ui_policy(ws).route_specs_map() if None in spec_images else {}
    taken: list[tuple[str, str, dict[str, tuple[Path, int, int]]]] = []
    for at, (route, image) in enumerate(pictures):
        if "?" in route:
            raise HarnessError(
                "query_param_not_allowed_on_default_route",
                detail={"route": route},
            )
        route = normalize_route(route)
        images = {"fold": _picture(image)}
        _, width, height = images["fold"]
        size = f"{width}x{height}"
        if viewports and viewports[at] != "auto":
            wanted = parse_viewport(viewports[at])
            size = f"{wanted[0]}x{wanted[1]}"
            if not receipts.fold_dims_match_viewport(width, height, size):
                raise HarnessError(
                    "invalid_png_dimensions",
                    detail={"viewport": size, "actual": f"{width}x{height}"},
                )
        if before and (old := before[at]):
            images["before"] = _picture(old)
        if spec_images and (spec := spec_images[at]):
            images["spec"] = _picture(spec)
            _, width, height = images["spec"]
            if not receipts.fold_dims_match_viewport(width, height, size):
                raise HarnessError("invalid_png_dimensions", detail={"kind": "spec", "viewport": size, "actual": f"{width}x{height}"})
        elif route in required_specs:
            raise HarnessError("design_required", detail={"route": route, "viewport": size})
        if compare_images and (comparison := compare_images[at]):
            images["compare"] = _picture(comparison)
        taken.append((route, size, images))
    routes = list(dict.fromkeys(route for route, _, _ in taken))

    target_repo, repo_key = _resolve_repo_for_capture(ws, repo_filter, raw_paths)
    inputs = ui_config_inputs.inspect(ws)
    fp_targets = list(raw_paths)
    if not fp_targets:
        st = radar.git_repo_status(target_repo, target_repo)
        prefix = "" if target_repo == ws else target_repo.relative_to(ws).as_posix() + "/"
        contributors = inputs.dirty_inputs()
        fp_targets = [f"{prefix}{d.path}" for d in st.dirty if d.path.endswith(_UI_EXTENSIONS) or f"{prefix}{d.path}" in contributors]
    fp = receipts.compute_tree_fingerprint(ws, fp_targets)
    repo_tree = fp.repo_trees.get(repo_key) or receipts.git_tree_sha_for_commit(target_repo, "HEAD")
    if repo_tree:
        fp = receipts.TreeFingerprint(
            repo=repo_key,
            tree_sha=repo_tree,
            targets_hash=fp.targets_hash,
            files_digest=fp.files_digest,
            policy_hash=fp.policy_hash,
            repo_trees=fp.repo_trees,
        )

    binding = inputs.binding(target_repo, routes)
    if binding is None or (binding and not repo_tree):
        problem = inputs.problem(repo_key, routes)
        raise HarnessError(
            "unresolved_visual_config_inputs",
            detail={
                "reason": "missing_unstable_or_unbounded_input",
                "side": "current",
                "operation": problem.operation if problem else "file",
                **({"line": problem.line} if problem and problem.line else {}),
                "next": "harness_ui_routes",
                "fix": "resolve_current_inputs_before_attaching",
            },
        )
    ts = int(time.time()) if now is None else now
    vid_seed = f"vis-attach:{fp.repo}:{fp.tree_sha}:{','.join(routes)}:{ts}:{secrets.token_hex(4)}"
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)

    eff_base = validate_http_url(base_url, field="base_url") if base_url.strip() else ""
    captures: list[dict[str, Any]] = []
    for at, (route, size, images) in enumerate(taken):
        shots: list[dict[str, Any]] = []
        for kind, (source, width, height) in images.items():
            path = out_dir / f"{_route_to_slug(route, at)}_{size}_{kind}.png"
            data = source.read_bytes()
            if receipts.png_size(data) != (width, height):
                raise HarnessError("invalid_png_artifact", detail={"path": str(source)})
            path.write_bytes(data)
            shots.append(
                {
                    "kind": kind,
                    "viewport": size,
                    "path": str(path.resolve()),
                    "width": width,
                    "height": height,
                }
            )
        captures.append(
            {
                "route": route,
                "viewport": size,
                "screenshots": shots,
                **({"config_inputs": binding} if binding else {}),
                **({"before": NOTHING} if before and before[at] is None else {}),
            }
        )
    spec_refs = (
        [
            {
                "route": route,
                "url": validate_http_url(spec_url, field="spec_url"),
                "label": "attached",
            }
            for route in routes
        ]
        if spec_url.strip()
        else []
    )
    receipt = receipts.save_visual_receipt(
        config,
        ws,
        actor,
        fingerprint=fp,
        base_url=eff_base,
        routes=routes,
        captures=captures,
        spec_refs=spec_refs,
        author_provider=author_provider or actor.provider,
        visual_id=visual_id,
        now=ts,
    )
    return {
        "ok": True,
        "visual_id": visual_id,
        "artifact_dir": str(out_dir),
        "receipt": receipt,
    }


UNVERIFIED_INPUTS: Final = "Cannot verify current configuration inputs."


def _unverified(workspace: Path, origin: ui_config_inputs.Origin | None) -> str:
    reason = origin.describe(workspace) if origin else "Restore stable, readable workspace files without links and rerun the route check."
    return f"{UNVERIFIED_INPUTS} {reason}"


def visual_input_problem(
    config: paths.HarnessPaths,
    workspace: Path,
    key: str,
    receipt: Mapping[str, Any] | None,
    *,
    inputs: ui_config_inputs.Inputs | None = None,
    pages: Sequence[Mapping[str, Any]] = (),
    repo: Path | None = None,
    changed: Sequence[str] = (),
) -> str:
    scope = inputs or ui_config_inputs.inspect(workspace)
    if repo and (repo in scope.apps or repo in scope.old):
        targets = [(repo / name).relative_to(workspace).as_posix() for name in changed]
        pages = analyze_ui_impact(workspace, targets, repo_filter=key, config_inputs=scope)["affected_routes"]
    required = {p["route"] for p in pages if p["repo"] == key and not p["dynamic"]}
    dynamic = [p["route"] for p in pages if p["repo"] == key and p["dynamic"]]
    requested = required.union(dynamic)
    binding = scope.binding_for(key, requested, receipt)
    if binding is None:
        return _unverified(scope.workspace, scope.problem(key, requested.union(receipt["routes"] if receipt else ())))
    if not receipt:
        if prior := scope.problem(key, requested, prior=True):
            return prior.describe(scope.workspace, prior=True)
        return ""
    if not scope.matches(receipt, binding):
        return "Configuration inputs changed. Capture this app again."
    if not binding and not any(p["repo"] == key and any(Path(part).name.startswith("next.config.") for part in p["via"]) for p in pages):
        return ""
    policy = load_ui_policy(workspace)
    required.update(receipt["routes"])
    latest, reasons = receipts.lookup_fresh_visual_receipt(
        config,
        workspace,
        repo=receipt["repo"],
        tree_sha=receipt["tree_sha"],
        required_routes=sorted(required),
        required_dynamic_routes=dynamic,
        required_viewports=[f"{w}x{h}" for w, h in policy.viewports] if policy.has_explicit_viewports else [],
        required_spec_routes=sorted(required & policy.route_specs_map().keys()),
    )
    if latest and latest["visual_id"] == receipt["visual_id"]:
        return ""
    return " ".join(reasons) or "A newer set of captures exists. Check the latest receipt."


# harness: commands-about screens
def evaluate_visual_gate(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_key: str,
    tree_sha: str,
    changed_files: Sequence[str],
    require_visual: bool = False,
    now: int | None = None,
    config_inputs: ui_config_inputs.Inputs | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    eff_require_visual = require_visual or policy.require_visual_proof

    inputs = config_inputs or ui_config_inputs.inspect(ws)
    impact = analyze_ui_impact(ws, changed_files, repo_filter=repo_key, tree_sha=tree_sha, config_inputs=inputs)
    default_routes = cast(list[str], impact["default_capture_routes"])
    dynamic_routes = cast(list[str], impact["dynamic_routes"])
    traps = cast(list[dict[str, Any]], impact["default_view_traps"])
    ui_changed = cast(list[str], impact["ui_files_changed"])

    latest_any = receipts.latest_visual_receipt(config, ws, repo=repo_key, tree_sha=tree_sha) if tree_sha else None
    needs_dynamic_proof = bool(eff_require_visual and not default_routes and dynamic_routes)

    if not default_routes and not traps and not needs_dynamic_proof:
        return {
            "ui_touched": bool(ui_changed),
            "required": False,
            "ok": True,
            "affected_routes": impact["affected_routes"],
            "default_capture_routes": [],
            "dynamic_routes": dynamic_routes,
            "default_view_traps": [],
            "visual_receipt": latest_any,
            "reasons": [],
            "warnings": [],
            "visual_issues": [],
        }

    req_viewports = [f"{w}x{h}" for w, h in policy.viewports] if policy.has_explicit_viewports else []
    route_specs_cfg = policy.route_specs_map()
    req_spec_routes = [r for r in default_routes if r in route_specs_cfg]
    pages = cast(list[dict[str, Any]], impact["affected_routes"])
    attach_cmd = attach_command(pages, req_viewports, changed_files, spec_routes=set(req_spec_routes)) if pages else ""
    review_cmd = shlex.join(["harness", "consult", "--visual", "--", *changed_files])

    valid_receipt: dict[str, Any] | None = None
    reasons: list[str] = []
    if tree_sha and default_routes:
        valid_receipt, reasons = receipts.lookup_fresh_visual_receipt(
            config,
            ws,
            repo=repo_key,
            tree_sha=tree_sha,
            required_routes=default_routes,
            required_dynamic_routes=dynamic_routes,
            required_viewports=req_viewports,
            required_spec_routes=req_spec_routes,
            now=now,
        )
    elif default_routes:
        reasons = ["Could not resolve git tree SHA to match a visual proof receipt."]
    elif needs_dynamic_proof:
        if tree_sha:
            valid_receipt, dyn_reasons = receipts.lookup_fresh_visual_receipt(
                config,
                ws,
                repo=repo_key,
                tree_sha=tree_sha,
                required_routes=(),
                required_dynamic_routes=dynamic_routes,
                required_viewports=req_viewports,
                now=now,
            )
            if valid_receipt is None:
                reasons = [
                    f"Dynamic-only UI route(s) affected ({routes_said(dynamic_routes)})"
                    " require explicit concrete visual proof:"
                    f" {dyn_reasons[0].rstrip('.')}. Run this, with a page of each:"
                    f" `{attach_cmd}`."
                ]
        else:
            reasons = [f"Dynamic-only UI route(s) affected ({', '.join(dynamic_routes[:4])}) but git tree SHA could not be resolved."]

    origin = None
    requested = set(default_routes).union(dynamic_routes)
    binding = inputs.binding_for(repo_key, requested, valid_receipt)
    if binding is None:
        origin = inputs.problem(repo_key, requested.union(valid_receipt["routes"] if valid_receipt else ()))
        reasons = [_unverified(ws, origin)]
        valid_receipt = latest_any = None
        attach_cmd = shlex.join(["harness", "ui", "routes", f"--repo={repo_key}", "--", *changed_files])
    elif valid_receipt and not inputs.matches(valid_receipt, binding):
        valid_receipt = latest_any = None
        reasons = ["Configuration inputs changed. Capture this app again."]
    if binding is not None and not valid_receipt and (origin := inputs.problem(repo_key, requested, prior=True)):
        reasons.insert(0, origin.describe(ws, prior=True))

    warnings: list[str] = []
    visual_issues: list[dict[str, Any]] = []

    for trap in traps:
        warnings.append(f"Default-view query-param trap at {trap['path']}:{trap['line']} — verify bare default route without query params.")
        visual_issues.append(
            {
                "rule": trap["rule"],
                "path": trap["path"],
                "line": trap["line"],
                "message": trap["message"],
                "fix": trap["fix"],
                "command": attach_cmd
                or shlex.join(
                    [
                        *("harness", "ui", "routes", f"--repo={repo_key}"),
                        *("--", trap["path"]),
                    ]
                ),
            }
        )

    if (default_routes or binding is None and dynamic_routes) and valid_receipt is None:
        msg = reasons[0] if binding is None else f"UI diff affects bare default route(s) ({routes_said(default_routes)}): " + "; ".join(reasons[:2])
        warnings.append(msg)
        visual_issues.append(
            {
                "rule": "ui.visual_proof_required" if eff_require_visual else "ui.visual_proof_advisory",
                "path": origin.filename(ws) if origin else str(pages[0]["page_file"]) if pages else repo_key,
                "line": origin.line if origin else 1,
                "message": msg,
                "fix": msg if binding is None else f"Run `{attach_cmd}` and visually verify screenshots with `{review_cmd}`.",
                "command": attach_cmd,
            }
        )

    blocking = eff_require_visual and bool(default_routes or dynamic_routes) and valid_receipt is None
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


def format_ui_routes_text(impact: Mapping[str, Any], specs: Sequence[Mapping[str, Any]] = ()) -> str:
    affected = cast(list[dict[str, Any]], impact.get("affected_routes", []))
    traps = cast(list[dict[str, Any]], impact.get("default_view_traps", []))
    lines = [
        f"UI Impact ({Path(str(impact.get('workspace', '.'))).name}): "
        f"{len(cast(list[Any], impact.get('ui_files_changed', [])))} UI file(s) -> "
        f"{len(affected)} affected route(s), {len(traps)} default-view trap(s)",
        *(f"  NOT READ: {name}. What has changed there is missing here." for name in impact.get("unread", ())),
        *(f"  {cause}" for cause in impact.get("config_causes", ())),
        *(f"  {problem}" for problem in impact.get("config_problems", ())),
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
            lines.append(f"  - {label}{route_p} ({s.get('visibility', '')}) -> {s.get('url', '')}")
    return "\n".join(lines)


def _asked_with(**given: str) -> str:
    return "".join(f" --{name}={shlex.quote(value)}" for name, value in given.items() if value)


# harness: commands-about screens
def format_visual_receipt_text(rec: Mapping[str, Any] | None, *, repo: str = "") -> str:
    if rec is None:
        return (
            "Visual proof: none recorded yet. Take a picture of each changed page, then run"
            f" `harness ui attach --route <route> --image <PNG>{_asked_with(repo=repo)}`."
        )
    lines = [
        f"Visual Receipt {rec['visual_id']} ({rec['repo']} @ {rec['tree_sha'][:12]}):",
        f"  routes:  {', '.join(rec['routes']) or '(none)'}",
    ]
    if rec["base_url"]:
        lines.append(f"  base:    {rec['base_url']}")
    for cap in cast(list[dict[str, Any]], rec["captures"]):
        lines.append(f"  - {cap['route']} ({cap['viewport']})")
        for shot in cast(list[dict[str, Any]], cap["screenshots"]):
            lines.append(f"      {shot['kind']}: {shot['path']} ({shot['width']}x{shot['height']})")
        if cap.get("before") == NOTHING:
            lines.append("      before: nothing, this screen is new")
    return "\n".join(lines)
