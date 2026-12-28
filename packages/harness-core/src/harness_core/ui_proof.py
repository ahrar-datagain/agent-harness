"""Default-Route UI Visual Proof, Colophon Design-Spec Comparison & Multimodal Review Gate.

Prevents UI changes from passing code/unit checks while shipping a legacy default view,
bolted-on top bar, or broken layout:
- Zero-boot AST/reverse-import frontend route impact analyzer (working tree & `--ref`).
- Default-view query-param trap detector (e.g. `searchParams.get("view") === ...` hiding
  new UI behind a query string while bare `/route` still renders the old view).
- Colophon design-spec discovery (`colophon list`, `colophon search`, `colophon context view`,
  plus `.harness.toml` `[ui].route_specs`).
- Deterministic Tree-SHA Visual Proof Receipts stored in SQLite (`receipts.py`) for
  `harness consult --visual`, `harness land-check --require-visual`, and `harness work submit`.
"""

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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, NamedTuple, NoReturn, cast
from urllib.parse import urljoin, urlparse

from harness_core import (
    colophon_tickets,
    damaged_names,
    files,
    fs,
    parity,
    paths,
    radar,
    receipts,
    routes,
    telemetry,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline
from harness_core.skills import tree as file_tree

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
# Settings of the browser captures and walks that this program made until version 10. A project
# may still have them: they are accepted as they are, nothing reads them, and `harness doctor`
# says so (`UiPolicy.unread`).
_UNREAD: Final = (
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
)


@dataclass(frozen=True)
class UiPolicy:
    require_visual_proof: bool = False
    require_visual_review: bool = False
    require_evaluator: bool = False
    base_url: str = ""
    viewports: tuple[tuple[int, int], ...] = ((1440, 900),)
    has_explicit_viewports: bool = False
    route_specs: tuple[tuple[str, str], ...] = ()
    ignore_routes: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    version_url: str = ""
    source: str = "default"
    frontend_repo: str = ""
    backend_repo: str = ""
    version_url_joined: bool = False
    # The table of the settings that the addresses above come from.
    addresses: str = "[ui]"
    # What the project has set and nothing reads any more.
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
        raise HarnessError(
            "invalid_http_url", detail={"field": field, "url": cleaned[:160]}
        ) from None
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
    ui, path = workspace_policy.section_with_source(workspace, "ui")
    if path is None:
        return UiPolicy()
    return _parse_ui_policy(ui, path)


def _parse_ui_policy(ui: dict[str, Any], path: Path, *, prefix: str = "ui") -> UiPolicy:
    defaults = UiPolicy()

    def bad(key: str, reason: str = "invalid_value") -> NoReturn:
        raise HarnessError(
            "workspace_policy_invalid",
            detail={"file": path.name, "key": f"{prefix}.{key}", "reason": reason},
        )

    for key in ui:
        if key not in (*UiPolicy.__dataclass_fields__, *_UNREAD) or key in (
            "source",
            "has_explicit_viewports",
            "version_url_joined",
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
    version = text("version_url")
    joined = False
    if version:
        if (
            version.startswith("//")
            or "\\" in version
            or any(ch.isspace() for ch in version)
        ):
            bad("version_url", "invalid_http_url")
        if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", version):
            if not base:
                bad("version_url", "relative_url_requires_base_url")
            version = urljoin(base.rstrip("/") + "/", version)
            joined = True
            if _origin_of(version) != _origin_of(base):
                bad("version_url", "origin_changed")
        version = http(version, "version_url")

    origins = strings("allowed_origins")
    for idx, origin in enumerate(origins):
        key = f"allowed_origins.{idx}"
        parsed = urlparse(http(origin, key))
        if (
            parsed.path not in ("", "/")
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            bad(key, "expected_origin")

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
        require_visual_review=flag("require_visual_review"),
        require_evaluator=flag("require_evaluator"),
        base_url=base,
        viewports=tuple(viewports) or defaults.viewports,
        has_explicit_viewports=bool(viewports),
        route_specs=tuple(routes.items()),
        ignore_routes=tuple(
            route(r, "ignore_routes") for r in strings("ignore_routes")
        ),
        allowed_origins=origins,
        version_url=version,
        version_url_joined=joined,
        frontend_repo=text("frontend_repo"),
        backend_repo=text("backend_repo"),
        source=str(path),
        unread=tuple(key for key in _UNREAD if key in ui),
    )


@dataclass(frozen=True)
class LandingEnvironment:
    addresses: UiPolicy
    required: tuple[str, ...]
    repos: dict[str, tuple[str, ...]]
    members: frozenset[str] = frozenset()

    def lines(self, repo: str) -> tuple[str, ...]:
        return self.repos.get(repo, self.required) if repo in self.members else ()


def _environment_error(key: str, reason: str) -> NoReturn:
    raise workspace_policy.invalid(".harness.toml", key, reason)


def _deployment_lines(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        _environment_error(key, "expected_array")
    lines: dict[str, None] = {}
    for i, raw in enumerate(cast(list[object], value)):
        field = f"{key}.{i}"
        if not isinstance(raw, str) or (
            raw.startswith("refs/") and not raw.startswith(parity.REMOTE)
        ):
            _environment_error(field, "expected_remote_line")
        line = raw.removeprefix(parity.REMOTE)
        if (
            "/" not in line
            or line.endswith(("/HEAD", "."))
            or ".." in line
            or "@{" in line
            or any(c in " ~^:?*[\\" or not c.isprintable() for c in line)
            or any(
                not part or part.startswith(".") or part.endswith(".lock")
                for part in line.split("/")
            )
        ):
            _environment_error(field, "expected_remote_line")
        if line in lines:
            _environment_error(field, "duplicate_line")
        lines[line] = None
    return tuple(lines)


def validate_landing(section: Mapping[str, Any]) -> dict[str, LandingEnvironment]:
    """Pure shape check. Addresses follow exactly the same rules as flat UI policy."""
    for key in section:
        if key != "environments":
            _environment_error("land." + key, "unknown_key")
    values = section.get("environments")
    if not isinstance(values, dict) or not values:
        _environment_error("land.environments", "expected_nonempty_table")
    profiles: dict[str, LandingEnvironment] = {}
    for name, value in cast(dict[str, object], values).items():
        prefix = "land.environments." + name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            _environment_error("land.environments", "invalid_environment")
        if not isinstance(value, dict):
            _environment_error(prefix, "expected_table")
        raw = dict(cast(dict[str, object], value))
        requirements = _deployment_lines(
            raw.pop("require_deployed_on", []), prefix + ".require_deployed_on"
        )
        overrides = raw.pop("repos", {})
        if not isinstance(overrides, dict):
            _environment_error(prefix + ".repos", "expected_table")
        repos = {
            repo: _deployment_lines(lines, prefix + ".repos." + repo)
            for repo, lines in cast(dict[str, object], overrides).items()
        }
        for option in raw:
            if option not in {"base_url", "version_url", "allowed_origins"}:
                _environment_error(prefix + "." + option, "unknown_key")
        if "base_url" not in raw:
            _environment_error(prefix + ".base_url", "missing_base_url")
        addresses = _parse_ui_policy(raw, Path(".harness.toml"), prefix=prefix)
        origins = {_origin_of(origin) for origin in addresses.allowed_origins}
        if len(origins) != len(addresses.allowed_origins):
            _environment_error(prefix + ".allowed_origins", "duplicate_origin")
        origins.add(_origin_of(addresses.base_url))
        if addresses.version_url and _origin_of(addresses.version_url) not in origins:
            _environment_error(prefix + ".version_url", "origin_not_allowed")
        profiles[name] = LandingEnvironment(addresses, requirements, repos)
    return profiles


def validate_deployment_lines(
    root: Path,
    profiles: dict[str, LandingEnvironment],
    ui: UiPolicy,
    *,
    check_refs: bool,
) -> None:
    """Bind explicit members or UI roles. Inspect each participating Git store at most once."""
    if not any(profile.required or profile.repos for profile in profiles.values()):
        return
    members = {repo.name: repo for repo in radar.discover_repos(root)}
    roles = {value for value in (ui.frontend_repo, ui.backend_repo) if value}
    by_repo: dict[str, dict[str, str]] = {}
    missing_scope = ""
    for name, profile in profiles.items():
        key = f"land.environments.{name}"
        selected = set(profile.repos) or roles
        if not selected and profile.required:
            if len(members) != 1:
                missing_scope = missing_scope or key + ".require_deployed_on"
                continue
            selected = set(members)
        profiles[name] = profile = replace(profile, members=frozenset(selected))
        for repo in sorted(selected):
            field = "repos." + repo if repo in profile.repos else "require_deployed_on"
            if repo not in members:
                if repo in profile.repos:
                    _environment_error(f"{key}.{field}", "unknown_repository")
                if profile.required:
                    _environment_error(
                        "ui.frontend_repo"
                        if repo == ui.frontend_repo
                        else "ui.backend_repo",
                        "unknown_repository",
                    )
            for index, line in enumerate(profile.lines(repo)):
                option = f"{key}.{field}.{index}"
                requested = by_repo.setdefault(repo, {})
                if line in requested:
                    _environment_error(option, "ambiguous_environment")
                requested[line] = option
    if missing_scope:
        _environment_error(missing_scope, "missing_repository_scope")
    if not check_refs:
        return
    for repo, requested in by_repo.items():
        try:
            broken: dict[str, parity.Way] = {}
            refs, _ = parity.ref_inventory(members[repo], broken=broken)
        except HarnessError, OSError:
            _environment_error(
                next(iter(requested.values())), "ref_inventory_unavailable"
            )
        for line, option in requested.items():
            hidden = damaged_names.REST in broken and parity.REMOTE + line not in refs
            if parity.REMOTE + line in broken or hidden:
                _environment_error(option, "unreadable_remote_line")
            if parity.REMOTE + line not in refs:
                _environment_error(option, "unresolved_remote_line")


def deployment_environment(
    workspace: Path,
    repo: str,
    line: str,
    *,
    purpose: workspace_policy.Purpose = "land",
) -> str:
    """Select by destination ref name, never by its current commit."""
    profiles = workspace_policy.landing_profiles(workspace, purpose=purpose)
    for name, profile in profiles.items():
        if line.removeprefix(parity.REMOTE) in profile.lines(repo):
            return name
    return ""


class DeploymentsAsked(NamedTuple):
    """What the settings say about deploying some repositories, each by its key.

    `environments` has the environment that the line a repository lands on has to be
    deployed in, or "" where they say it is never deployed (`repos.<name> = []`). One
    they say nothing about is not there. `lines` has the line of each repository that
    has to be deployed. `unplaced` has, for one whose line cannot be told, the lines
    the settings name for it: nothing says that it lands on none of them. Beside them it
    says how a branch comes back that Git cannot read, where that is the reason.
    """

    environments: dict[str, str]
    lines: dict[str, str]
    unplaced: dict[str, tuple[list[str], str]]


def deployments_asked(
    workspace: Path,
    members: Collection[str],
    *,
    purpose: workspace_policy.Purpose,
    landed_on: Mapping[str, Sequence[str]] | None = None,
    commits: Mapping[str, str] | None = None,
) -> DeploymentsAsked:
    """What the settings say about deploying each of these repositories.

    A commit is held to every line that really has it, and so to the first of them that
    has to be deployed: those of `landed_on`, which somebody wrote down, what the root
    follows while the branch it is on has the commit, and the remote lines that have it.
    Where none is known it is the line a landing would use now, which can depend on what
    the root has checked out. Without such settings nothing is looked for.
    """
    ws = workspace.resolve()
    profiles = workspace_policy.landing_profiles(ws, purpose=purpose).values()
    asked = DeploymentsAsked({}, {}, {})
    if not any(profile.required or profile.repos for profile in profiles):
        return asked
    for repo in radar.discover_repos(ws):
        key = receipts.canonical_repo_key(repo, ws)
        if key not in members:
            continue
        # The settings name a repository by the folder of its root checkout.
        root = radar.canonical_workspace(repo)
        named = sorted({line for p in profiles for line in p.lines(root.name)})
        if not named:
            if any(p.repos.get(root.name) == () for p in profiles):
                asked.environments[key] = ""
            continue
        lines = list((landed_on or {}).get(key, ()))
        broken: dict[str, parity.Way] = {}
        refs, upstreams = parity.ref_inventory(root, broken=broken)
        checked_out = parity.worktrees(root)[0].get("branch", "")
        commit = (commits or {}).get(key, "")
        could = [checked_out, *(parity.REMOTE + line for line in named)]
        having = parity.refs_with(root, commit, could) if commit else []
        if not lines or checked_out in having:
            override = parity.line_override(parity.policy(ws), root.name)
            now, _ = parity.resolve_line(refs, upstreams, checked_out, override, broken)
            lines.append(now or "")
        lines.extend(ref for ref in having if ref != checked_out)
        for line in filter(None, lines):
            found = deployment_environment(ws, root.name, line, purpose=purpose)
            if found:
                asked.environments[key], asked.lines[key] = found, line
                break
        # One that nobody can read could have the commit all the same.
        could.append(damaged_names.REST)
        hidden = [str(way) for ref, way in broken.items() if ref in could]
        if key not in asked.environments and (hidden or not all(lines)):
            asked.unplaced[key] = named, ". ".join(hidden)
    return asked


def deployments_required(workspace: Path, *, purpose: workspace_policy.Purpose) -> bool:
    """Whether the settings require a deployment for any line of any repository here."""
    profiles = workspace_policy.landing_profiles(workspace, purpose=purpose).values()
    return any(p.required or any(p.repos.values()) for p in profiles)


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
                                "Capture the bare default route, without `?view=...` query params, "
                                "and inspect it visually."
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
            "viewports": [f"{w}x{h}" for w, h in policy.viewports]
            if policy.has_explicit_viewports
            else [],
            "source": policy.source,
        },
    }


# harness: commands-about screens
def attach_command(
    pages: Sequence[Mapping[str, Any]], sizes: Sequence[str], files: Sequence[str]
) -> str:
    """The one command that hands in a picture of each of these pages, which are of one repository.

    `pages` are `affected_routes` of `analyze_ui_impact`. A gate reads the newest receipt
    only, so every page is named, however many there are, and so is the repository: a
    receipt of another one is not looked at. Of a route with a part to fill in, such as
    `/orders/[id]`, the person names a page. `sizes` are the screens the project asks a
    picture of. `files` are the changed files: the receipt is for the tree they make, as
    the gate's question is.
    """
    pictures: list[str] = []
    for page in pages:
        said = f"<a page of {page['route']}>" if page["dynamic"] else str(page["route"])
        for size in sizes or [""]:
            at = f" at {size}" if size else ""
            pictures += [f"--route={said}", f"--image=<PNG of {page['route']}{at}>"]
    return shlex.join(
        [
            *("harness", "ui", "attach", f"--repo={pages[0]['repo']}", *pictures),
            *("--", *files),
        ]
    )


def routes_said(routes: Sequence[str]) -> str:
    """The first of these routes for a sentence, and how many more there are."""
    more = len(routes) - 6
    return ", ".join(routes[:6]) + (f" and {more} more" if more > 0 else "")


def _route_tokens(route: str) -> set[str]:
    norm = normalize_route(route).strip("/")
    if not norm:
        return set()
    return {
        tok
        for tok in _TOKEN_SPLIT_RE.split(norm.lower())
        if len(tok) >= 3 and tok not in ("app", "api", "web", "new", "edit", "view")
    }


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
    """Discover Colophon design prototypes/specs — resolving statically configured specs FIRST before remote CLI calls."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    configured = policy.route_specs_map()

    specs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    norm_routes = [normalize_route(r) for r in routes_list if r.strip()]
    unresolved_slugs: list[tuple[str, str]] = []
    covered_routes: set[str] = set()

    # 1. Resolve statically configured HTTP(S) `.harness.toml` `[ui].route_specs` FIRST (zero external CLI calls!).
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


def probe_browser_runtime() -> dict[str, Any]:
    """The Node, Playwright and Chrome or Chromium of this machine. Never a module out of a project."""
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
            # Where Homebrew puts what `npm install -g` installs.
            Path("/opt/homebrew/lib/node_modules/playwright-core"),
            Path("/opt/homebrew/lib/node_modules/playwright"),
            Path(
                "/opt/homebrew/lib/node_modules/agent-browser/node_modules/playwright-core"
            ),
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
            found = (
                name
                if (name.startswith("/") and Path(name).is_file())
                else shutil.which(name)
            )
            if found:
                chrome_bin = found
                break
    ready = bool(node_bin and pw_module and chrome_bin)
    return {
        "ready": ready,
        "node": node_bin,
        "playwright_module": pw_module,
        "chrome_executable": chrome_bin,
        "reason": (
            ""
            if ready
            else "Install Node.js, `npm install -g playwright-core` and Chrome or Chromium."
        ),
    }


def _sha256_file(path: Path) -> tuple[str, int, int, int]:
    data = file_tree.read(path)
    valid, w, h = receipts.is_valid_png_bytes(data)
    if not valid:
        raise HarnessError("invalid_png_artifact", detail={"path": str(path)})
    return (hashlib.sha256(data).hexdigest(), len(data), w, h)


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
    """The repository a capture is recorded for, and its key.

    It is the one that is named, or else the one the screens among `files` lie in: a
    gate looks only at captures of the repository it judges. Screens in several are
    refused, since a capture is recorded for one. Where no file says it, it is the first
    repository with a frontend, of those in `among` where any are given.
    """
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


NOTHING: Final = "nothing"
"""What stands for the old picture of a screen that didn't exist."""


def _picture(given: Path) -> tuple[Path, int, int]:
    """A PNG that is there and can be read whole, with its width and height."""
    source = given.expanduser()
    if source.is_symlink() or not source.is_file():
        raise HarnessError("invalid_png_artifact", detail={"path": str(source)})
    _, _, width, height = _sha256_file(source)
    return source, width, height


def attach_visual_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    pictures: Sequence[tuple[str, Path]],
    before: Sequence[Path | None] = (),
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
    """Keep PNG screenshots of default routes, `(route, image)` each, as one receipt for this tree.

    One receipt holds them all: a gate reads the newest one only. `before` has the old picture of
    each, in the same order, and None for a screen that didn't exist. No gate asks for those.
    """
    ws = workspace.resolve()
    if len(pictures) != 1 and (spec_image_path or compare_image_path or viewport):
        raise HarnessError("one_picture_only", detail={"pictures": len(pictures)})
    if before and len(before) != len(pictures):
        raise HarnessError(
            "one_before_for_each_picture",
            detail={"pictures": len(pictures), "before": len(before)},
        )
    olds = [_picture(old)[0] if old else None for old in before]
    taken: list[tuple[str, Path, str]] = []
    for route, image in pictures:
        if "?" in route:
            raise HarnessError(
                "query_param_not_allowed_on_default_route",
                detail={"route": route},
            )
        source, width, height = _picture(image)
        size = f"{width}x{height}"
        if viewport.strip():
            wanted = parse_viewport(viewport)
            size = f"{wanted[0]}x{wanted[1]}"
            if not receipts.fold_dims_match_viewport(width, height, size):
                raise HarnessError(
                    "invalid_png_dimensions",
                    detail={"viewport": size, "actual": f"{width}x{height}"},
                )
        taken.append((normalize_route(route), source, size))
    routes = list(dict.fromkeys(route for route, _, _ in taken))

    target_repo, repo_key = _resolve_repo_for_capture(ws, repo_filter, raw_paths)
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
    vid_seed = f"vis-attach:{fp.repo}:{fp.tree_sha}:{','.join(routes)}:{ts}:{secrets.token_hex(4)}"
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)
    with fs.SafeDir.open(out_dir, root=config.state) as area:
        output_info = os.fstat(area.fd)

    eff_base = validate_http_url(base_url, field="base_url") if base_url.strip() else ""
    captures: list[dict[str, Any]] = []
    for at, (route, source, size) in enumerate(taken):
        shots: list[dict[str, Any]] = []
        for kind, given in (
            ("fold", source),
            ("before", olds[at] if olds else None),
            ("spec", spec_image_path.expanduser() if spec_image_path else None),
            (
                "compare",
                compare_image_path.expanduser() if compare_image_path else None,
            ),
        ):
            if given is None:
                continue
            if given.is_symlink() or not given.is_file():
                fs.owned_tree(out_dir, root=config.state, expected=output_info)
                raise HarnessError("invalid_png_artifact", detail={"path": str(given)})
            name = f"{_route_to_slug(route, at)}_{size}_{kind}.png"
            with fs.SafeDir.open(
                out_dir, root=config.state, expected=output_info
            ) as area:
                area.write_new(name, file_tree.read(given))
                digest, size_b, w, h = _sha256_file(area.path / name)
            if kind in ("fold", "spec") and not receipts.fold_dims_match_viewport(
                w, h, size
            ):
                fs.owned_tree(out_dir, root=config.state, expected=output_info)
                raise HarnessError(
                    "invalid_png_dimensions",
                    detail={"kind": kind, "viewport": size, "actual": f"{w}x{h}"},
                )
            shots.append(
                {
                    "kind": kind,
                    "viewport": size,
                    "path": str((out_dir / name).resolve()),
                    "sha256": digest,
                    "bytes": size_b,
                    "width": w,
                    "height": h,
                }
            )
        url = f"{eff_base.rstrip('/')}{route}" if eff_base else route
        is_new = olds and olds[at] is None
        captures.append(
            {
                "source": "attached",
                "route": route,
                "viewport": size,
                "requested_url": url,
                "final_url": url,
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
                **({"before": NOTHING} if is_new else {}),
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
        count=len(captures),
        meta={"visual_id": visual_id, "routes": routes, "attached": True},
        now=ts,
    )
    return {
        "ok": True,
        "visual_id": visual_id,
        "artifact_dir": str(out_dir),
        "receipt": receipt,
    }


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
) -> dict[str, Any]:
    """Evaluate UI route impact & Tree-SHA visual proof compliance for `land-check`."""
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    eff_require_review = policy.require_visual_review
    # Requiring visual review ALWAYS implies requiring visual proof (never fail open!).
    eff_require_visual = bool(
        require_visual or policy.require_visual_proof or eff_require_review
    )

    impact = analyze_ui_impact(ws, changed_files, repo_filter=repo_key)
    default_routes = cast(list[str], impact["default_capture_routes"])
    dynamic_routes = cast(list[str], impact["dynamic_routes"])
    traps = cast(list[dict[str, Any]], impact["default_view_traps"])
    ui_changed = cast(list[str], impact["ui_files_changed"])

    latest_any = (
        receipts.latest_visual_receipt(config, ws, repo=repo_key, tree_sha=tree_sha)
        if tree_sha
        else None
    )
    # A recorded `fail` visual review verdict ALWAYS blocks (and stands across re-captures on
    # the exact same `(repo, tree_sha)` until a newer independent pass clears it)!
    verdicts = receipts.tree_verdicts(config, ws, {repo_key: tree_sha})
    sticky_rej = receipts.standing_rejection(
        config,
        ws,
        kind="visual",
        repo=repo_key,
        tree_sha=tree_sha,
        capture=latest_any,
        holds=receipts.is_authenticated_capture_pass(config, ws, latest_any),
        _verdicts=verdicts,
    )
    rejected: tuple[str, str, str] | None = None
    if latest_any is not None and latest_any.get("review_verdict") == "fail":
        rejected = (
            str(latest_any["visual_id"]),
            str(latest_any.get("reviewer_provider") or ""),
            str(latest_any.get("review_summary") or ""),
        )
    elif sticky_rej is not None:
        rejected = (
            sticky_rej.rejected_id,
            sticky_rej.rejected_by,
            sticky_rej.rejected_summary,
        )
    explicitly_rejected = rejected is not None
    needs_dynamic_proof = bool(
        eff_require_visual and not default_routes and dynamic_routes
    )

    if (
        not default_routes
        and not traps
        and not explicitly_rejected
        and not needs_dynamic_proof
    ):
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

    req_viewports = (
        [f"{w}x{h}" for w, h in policy.viewports]
        if policy.has_explicit_viewports
        else []
    )
    route_specs_cfg = policy.route_specs_map()
    req_spec_routes = [r for r in default_routes if r in route_specs_cfg]
    pages = cast(list[dict[str, Any]], impact["affected_routes"])
    # What is not committed yet is part of the tree only where it is named.
    attach_cmd = attach_command(pages, req_viewports, changed_files) if pages else ""
    review_cmd = shlex.join(
        [
            "harness",
            "consult",
            "--visual",
            "--",
            *changed_files,
        ]
    )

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
            require_review=eff_require_review,
            require_cross_provider=eff_require_review,
            now=now,
            _verdicts=verdicts,
        )
    elif default_routes:
        reasons = ["Could not resolve git tree SHA to match a visual proof receipt."]
    elif needs_dynamic_proof:
        # Dynamic-only UI changes MUST NOT fail open when visual proof is required:
        # require fresh, valid concrete-route capture(s) matching the changed dynamic template(s)!
        if tree_sha:
            valid_receipt, dyn_reasons = receipts.lookup_fresh_visual_receipt(
                config,
                ws,
                repo=repo_key,
                tree_sha=tree_sha,
                required_routes=(),
                required_dynamic_routes=dynamic_routes,
                required_viewports=req_viewports,
                require_review=eff_require_review,
                require_cross_provider=eff_require_review,
                now=now,
                _verdicts=verdicts,
            )
            if valid_receipt is None:
                reasons = [
                    f"Dynamic-only UI route(s) affected ({routes_said(dynamic_routes)})"
                    " require explicit concrete visual proof:"
                    f" {dyn_reasons[0].rstrip('.')}. Run this, with a page of each:"
                    f" `{attach_cmd}`."
                ]
        else:
            reasons = [
                f"Dynamic-only UI route(s) affected ({', '.join(dynamic_routes[:4])}) but git tree SHA could not be resolved."
            ]
    elif rejected is not None:
        reasons = [
            f"Visual receipt {rejected[0]} was rejected by reviewer "
            f"({rejected[1] or 'unknown'}): "
            f"{rejected[2] or 'VISUAL_CHANGES_REQUESTED'}."
        ]

    warnings: list[str] = []
    visual_issues: list[dict[str, Any]] = []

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
                "command": attach_cmd
                or shlex.join(
                    [
                        *("harness", "ui", "routes", f"--repo={repo_key}"),
                        *("--", trap["path"]),
                    ]
                ),
            }
        )

    if valid_receipt is not None and valid_receipt.get("review_verdict") == "pass":
        if not valid_receipt.get("cross_provider", True):
            warnings.append(
                f"Visual review on {valid_receipt['visual_id']} came from same provider "
                f"({valid_receipt['reviewer_provider']}) as author ({valid_receipt['author_provider']}); "
                "recommend opposite-provider visual review. A receipt takes one verdict,"
                f" so hand the pictures in again: run `{attach_cmd}`, then"
                f" `{review_cmd}`."
            )

    if (default_routes and valid_receipt is None) or explicitly_rejected:
        msg = (
            f"UI diff affects bare default route(s) ({routes_said(default_routes)}): "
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
                "fix": f"Run `{attach_cmd}` and visually verify screenshots with `{review_cmd}`."
                if default_routes
                else "Address the visual review findings and re-record a passing visual proof receipt.",
                "command": attach_cmd
                if default_routes or rejected is None
                else shlex.join(
                    ["harness", "ui", "status", f"--receipt={rejected[0]}"]
                ),
            }
        )

    blocking = (
        eff_require_visual
        and (bool(default_routes) or bool(dynamic_routes))
        and valid_receipt is None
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


def _host_showed_text(rec: Mapping[str, Any]) -> list[str]:
    """What the host showed of a capture's model when its verdict was given, if it was asked."""
    if rec.get("host_model") is None:
        return []
    said = rec["host_model"] or "none, the host could not show one"
    return [f"  author's model when the verdict was given: {said}"]


def _asked_with(**given: str) -> str:
    """The options a question was asked with, for the command that answers it."""
    return "".join(
        f" --{name}={shlex.quote(value)}" for name, value in given.items() if value
    )


# harness: commands-about screens
def format_visual_receipt_text(rec: Mapping[str, Any] | None, *, repo: str = "") -> str:
    if rec is None:
        return (
            "Visual proof: none recorded yet. Take a picture of each changed page, then run"
            f" `harness ui attach --route <route> --image <PNG>{_asked_with(repo=repo)}`."
        )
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
        *_host_showed_text(rec),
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
        if cap.get("before") == NOTHING:
            lines.append("      before: nothing, this screen is new")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Typed Unit-Aware Assertion Engine & Trusted Live QA Walkthrough Producer
# ---------------------------------------------------------------------------


def _origin_of(url: str) -> str:
    p = urlparse(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = p.port
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"
