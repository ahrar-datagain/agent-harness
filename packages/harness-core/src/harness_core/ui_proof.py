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
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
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
    require_walkthrough: bool = False
    require_evaluator: bool = False
    base_url: str = ""
    storage_state: str = ""
    spec_storage_state: str = ""
    viewports: tuple[tuple[int, int], ...] = ((1440, 900),)
    has_explicit_viewports: bool = False
    route_specs: tuple[tuple[str, str], ...] = ()
    ignore_routes: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    version_url: str = ""
    frontend_sha_field: str = "frontend_sha"
    backend_sha_field: str = "backend_sha"
    deployment_id_field: str = "deployment_id"
    assertions: tuple[dict[str, Any], ...] = ()
    wait_ms: int = 800
    max_console_errors: int = 0
    auth_path_patterns: tuple[str, ...] = _DEFAULT_AUTH_PATTERNS
    source: str = "default"
    frontend_repo: str = ""
    backend_repo: str = ""
    version_url_joined: bool = False
    # The table of the settings that the addresses above come from.
    addresses: str = "[ui]"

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
        if key not in UiPolicy.__dataclass_fields__ or key in (
            "source",
            "has_explicit_viewports",
            "version_url_joined",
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

    def limit(key: str, maximum: int) -> int:
        value = ui.get(key, getattr(defaults, key))
        if type(value) is not int or not 0 <= value <= maximum:
            bad(key, "integer_out_of_range")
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
    auth = strings("auth_path_patterns")
    if "viewports" in ui and not viewports:
        bad("viewports", "empty_array")
    if "auth_path_patterns" in ui and (
        not auth or any(not item.startswith("/") for item in auth)
    ):
        bad("auth_path_patterns", "expected_paths")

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

    def storage(key: str) -> str:
        value = text(key)
        if not value or value.startswith("~") or Path(value).is_absolute():
            return value
        owner = path.parent if path.name == ".harness.toml" else path.parent.parent
        return str(owner / value)

    return UiPolicy(
        require_visual_proof=flag("require_visual_proof"),
        require_visual_review=flag("require_visual_review"),
        require_walkthrough=flag("require_walkthrough"),
        require_evaluator=flag("require_evaluator"),
        base_url=base,
        storage_state=storage("storage_state"),
        spec_storage_state=storage("spec_storage_state"),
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
        frontend_sha_field=text("frontend_sha_field"),
        backend_sha_field=text("backend_sha_field"),
        deployment_id_field=text("deployment_id_field"),
        assertions=_policy_assertions(ui.get("assertions", []), path),
        wait_ms=limit("wait_ms", 15000),
        max_console_errors=limit("max_console_errors", 50),
        auth_path_patterns=auth or defaults.auth_path_patterns,
        source=str(path),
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
    made_on: Mapping[str, Collection[str]] | None = None,
) -> DeploymentsAsked:
    """What the settings say about deploying each of these repositories.

    A commit is held to every line that really has it, and so to the first of them that
    has to be deployed: those of `landed_on`, which somebody wrote down, what the root
    follows while the branch it is on has the commit, and the remote lines that have it.
    Where none is known it is the line a landing would use now, which can depend on what
    the root has checked out. Without such settings nothing is looked for.
    `made_on` are the lines that have what a landing made of the commit. They come after
    all of these and take none away, so they can only ask for more.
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
        lines.extend((made_on or {}).get(key, ()))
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


def resolve_environment(
    workspace: Path,
    environment: str = "",
    *,
    purpose: workspace_policy.Purpose = "environment",
) -> tuple[str, UiPolicy]:
    with workspace_policy.reader_scope():
        policy = load_ui_policy(workspace)
        profiles = workspace_policy.landing_profiles(workspace, purpose=purpose)
    if not profiles:
        return environment, policy
    if not environment:
        if len(profiles) != 1:
            _environment_error("land.environments", "environment_required")
        environment = next(iter(profiles))
    if environment not in profiles:
        _environment_error("land.environments." + environment, "unknown_environment")
    addresses = profiles[environment].addresses
    return environment, replace(
        policy,
        base_url=addresses.base_url,
        allowed_origins=addresses.allowed_origins,
        version_url=addresses.version_url,
        version_url_joined=addresses.version_url_joined,
        addresses=f"[land.environments.{environment}]",
    )


def deployments_required(workspace: Path, *, purpose: workspace_policy.Purpose) -> bool:
    """Whether the settings require a deployment for any line of any repository here."""
    profiles = workspace_policy.landing_profiles(workspace, purpose=purpose).values()
    return any(p.required or any(p.repos.values()) for p in profiles)


def policy_at(workspace: Path, environment: str) -> tuple[str, UiPolicy]:
    """The settings a capture in this environment is made and judged by.

    Where the settings have an environment by the name given, its addresses are used.
    Any other name is only a label.
    """
    if environment in workspace_policy.landing_profiles(
        workspace, purpose="environment"
    ):
        return resolve_environment(workspace, environment)
    return environment, load_ui_policy(workspace)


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
            "source": policy.source,
        },
    }


# A program is handed no single word of 128 KiB or more (Linux). So the routes of a capture
# are said in words of this many, and `--routes` takes one word after the other.
_ROUTES_IN_A_WORD: Final = 100


# harness: commands-about screens
def capture_command(
    pages: Sequence[Mapping[str, Any]], base_url: str, files: Sequence[str]
) -> str:
    """The one capture that shows all of these pages, which are of one repository.

    `pages` are `affected_routes` of `analyze_ui_impact`. A gate reads the newest capture
    only, so every page is named, however many there are, and so is the repository: a
    capture of another one is not looked at. Of a route with a part to fill in, such as
    `/orders/[id]`, the person names a page. `files` are the changed files: the capture
    is for the tree they make, as the gate's question is.
    """
    said = [
        f"<a page of {page['route']}>" if page["dynamic"] else str(page["route"])
        for page in pages
    ]
    words = [
        ",".join(said[start : start + _ROUTES_IN_A_WORD])
        for start in range(0, len(said), _ROUTES_IN_A_WORD)
    ]
    return shlex.join(
        [
            *("harness", "ui", "capture", f"--repo={pages[0]['repo']}"),
            *(f"--url={base_url}", *(f"--routes={word}" for word in words)),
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


def probe_browser_runtime(
    workspace: Path | None = None,
    *,
    trusted_only: bool = True,
) -> dict[str, Any]:
    """Detect available Node, trusted Playwright module (system-first, never executing untrusted workspace JS by default), and host Chrome/Chromium."""
    node_bin = shutil.which("node") or ""
    pw_module = ""
    pw_trusted = False
    env_pw = os.environ.get("HARNESS_PLAYWRIGHT_MODULE", "").strip()
    ws_resolved = workspace.resolve() if workspace is not None else None
    home = Path.home()

    def _is_inside_workspace(cand: Path) -> bool:
        if ws_resolved is None:
            return False
        try:
            cand.resolve().relative_to(ws_resolved)
            return True
        except ValueError:
            return False

    trusted_candidates: list[Path] = []
    if env_pw:
        ep = Path(env_pw)
        if not trusted_only or not _is_inside_workspace(ep):
            trusted_candidates.append(ep)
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
            pw_trusted = not _is_inside_workspace(cand)
            break

    if not pw_module and not trusted_only and ws_resolved is not None:
        search_roots = [ws_resolved, *radar.discover_repos(ws_resolved)]
        for root in search_roots:
            for sub in (
                "node_modules/playwright-core",
                "node_modules/playwright",
                "node_modules/.pnpm/node_modules/playwright-core",
                "node_modules/.pnpm/node_modules/playwright",
                "apps/web/node_modules/playwright-core",
                "apps/web/node_modules/playwright",
            ):
                cand = root / sub
                if cand.exists() and (cand / "package.json").is_file():
                    pw_module = str(cand.resolve())
                    pw_trusted = False
                    break
            if pw_module:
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
        "playwright_trusted": pw_trusted,
        "chrome_executable": chrome_bin,
        "reason": (
            ""
            if ready
            else "Missing Node.js, trusted playwright-core, or host Chrome/Chromium."
        ),
    }


def _sha256_file(path: Path) -> tuple[str, int, int, int]:
    data = file_tree.read(path)
    valid, w, h = receipts.is_valid_png_bytes(data)
    if not valid:
        raise HarnessError("invalid_png_artifact", detail={"path": str(path)})
    return (hashlib.sha256(data).hexdigest(), len(data), w, h)


def _proc_starttime(pid: int) -> str:
    stat_p = Path(f"/proc/{pid}/stat")
    if not stat_p.is_file():
        return ""
    try:
        raw_stat = stat_p.read_text(encoding="utf-8", errors="replace")
        rp = raw_stat.rfind(")")
        if rp > 0:
            fields = raw_stat[rp + 2 :].strip().split()
            if len(fields) >= 20:
                return fields[19]
    except OSError:
        return ""
    return ""


def _is_owned_browser_pid(pid: int, expected_start: str = "") -> bool:
    """Verify `pid` is still our exact Chromium/Playwright browser process incarnation before signaling."""
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if proc_cmd.is_file():
        try:
            raw_cmd = proc_cmd.read_bytes().decode("utf-8", errors="replace").lower()
            if not any(
                tok in raw_cmd for tok in ("chrom", "playwright", "headless_shell")
            ):
                return False
        except OSError:
            return False
        if expected_start:
            live_start = _proc_starttime(pid)
            if not live_start or live_start != expected_start:
                return False
    return True


def _reap_pid(raw_pid: str) -> None:
    try:
        pid_s, _, expected_start = raw_pid.partition(":")
        pid = int(pid_s)
    except OSError, ValueError:
        return
    if pid <= 1 or not _is_owned_browser_pid(pid, expected_start):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _is_owned_browser_pid(pid, expected_start):
            break
        try:
            os.killpg(os.getpgid(pid), sig)
        except ProcessLookupError, PermissionError, OSError:
            try:
                os.kill(pid, sig)
            except ProcessLookupError, PermissionError, OSError:
                break
        if sig == signal.SIGTERM:
            time.sleep(0.15)


def _output_image(
    config: paths.HarnessPaths, out_dir: Path, expected: os.stat_result, path: Path
) -> tuple[str, int, int, int]:
    with fs.SafeDir.open(out_dir, root=config.state, expected=expected) as area:
        if path.parent != out_dir or area.info(path.name) is None:
            raise HarnessError("invalid_png_artifact", paths=[path])
        return _sha256_file(area.path / path.name)


def _run_capture(
    config: paths.HarnessPaths,
    node: str,
    script: str,
    runner_cfg: Mapping[str, Any],
    out_dir: Path,
    expected: os.stat_result,
    timeout: int,
) -> tuple[int, str, str]:
    with tempfile.TemporaryDirectory(prefix="harness-ui-") as tmp_dir:
        tmp_path = Path(tmp_dir).resolve(strict=True)
        with fs.SafeDir.open(tmp_path, root=tmp_path) as tmp:
            tmp.write_new("runner.cjs", script.encode())
            tmp.write_new("config.json", json.dumps(runner_cfg).encode())
        with fs.SafeDir.open(out_dir, root=config.state, expected=expected) as area:
            proc = subprocess.Popen(
                [node, str(tmp_path / "runner.cjs"), str(tmp_path / "config.json")],
                cwd=area.path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                return proc.returncode, stdout, stderr
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=3)
                except ProcessLookupError:
                    proc.wait(timeout=3)
                raise
            finally:
                name = ".browser.pid"
                info = area.info(name)
                if info is not None:
                    if proc.returncode != 0:
                        _reap_pid(
                            file_tree.read(area.path / name, info).decode().strip()
                        )
                    area.remove_file(name, info)


_RUNNER_OUTPUT_JS: Final = r"""
// The process holds the verified output directory as its working directory.
// A rename cannot redirect a relative create to a different directory.
let output;
function outputName(file) {
  const identity = fs.statSync('.', {bigint: true});
  const registered = fs.lstatSync(output.out_dir, {bigint: true});
  if (!registered.isDirectory() || String(identity.dev) !== output.dev ||
      String(identity.ino) !== output.ino || identity.dev !== registered.dev ||
      identity.ino !== registered.ino || path.dirname(file) !== output.out_dir) {
    throw new Error('Artifact directory changed');
  }
  return path.basename(file);
}
function writeOutput(file, bytes) {
  fs.writeFileSync(outputName(file), bytes, {mode: 0o600, flag: 'wx'});
}
function readOutput(file) {
  const fd = fs.openSync(outputName(file), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    return fs.readFileSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}
"""


_PLAYWRIGHT_RUNNER_JS: Final = (
    _RUNNER_OUTPUT_JS
    + r"""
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
    const specB64 = readOutput(specPngPath).toString('base64');
    const actualB64 = readOutput(actualPngPath).toString('base64');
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
    writeOutput(outPath, await page.screenshot({ fullPage: true, type: 'png' }));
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
  if (u.username || u.password) return true;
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
  output = cfg;
  outputName(cfg.pid_file);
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
        let startTok = '';
        try {
          const statRaw = fs.readFileSync(`/proc/${bProc.pid}/stat`, 'utf8');
          const rp = statRaw.lastIndexOf(')');
          if (rp > 0) {
            const fields = statRaw.slice(rp + 2).trim().split(/\s+/);
            if (fields.length >= 20) startTok = fields[19];
          }
        } catch (_) {}
        writeOutput(cfg.pid_file, startTok ? `${bProc.pid}:${startTok}` : String(bProc.pid));
      }
      browser = await chromium.connect(browserServer.wsEndpoint());
    } else {
      browser = await chromium.launch(launchOpts);
    }

    for (const vp of cfg.viewports) {
      const vpLabel = `${vp.width}x${vp.height}`;
      const ctxOpts = { viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1, serviceWorkers: 'block' };
      if (cfg.storage_state) {
        ctxOpts.storageState = cfg.storage_state;
      }
      let context;
      try {
        context = await browser.newContext(ctxOpts);
        await installNetworkGuard(context);
        const page = await context.newPage();
        if (typeof page.on === 'function') {
          page.on('popup', (p) => { if (p && typeof p.close === 'function') p.close().catch(() => {}); });
        }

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
            writeOutput(foldPath, await page.screenshot({ fullPage: false, type: 'png' }));
            shots.push({ kind: 'fold', viewport: vpLabel, path: foldPath });
            writeOutput(fullPath, await page.screenshot({ fullPage: true, type: 'png' }));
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
                const sOpts = { viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1, serviceWorkers: 'block' };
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
                  const specBytes = await sPage.screenshot({ fullPage: false, type: 'png' });
                  const sUrlAfterShot = sPage.url();
                  if (typeof sPage.off === 'function') sPage.off('framenavigated', onSpecFrameNav);
                  const lateSpecAuth = checkSpecAuth(sUrlAfterShot);
                  if (lateSpecAuth) {
                    specCache[cacheKey] = { ok: false, status: 'auth_required', code: sCode, path: '' };
                  } else if (specNavigatedDuringCapture || sUrlAfterShot !== sUrlBeforeShot) {
                    specCache[cacheKey] = { ok: false, status: 'navigated_during_capture', code: sCode, path: '' };
                  } else {
                    writeOutput(sPath, specBytes);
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
)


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


def _capture_timing(
    policy: UiPolicy, wait_ms: int | None, timeout_s: int
) -> tuple[int, int]:
    wait = policy.wait_ms if wait_ms is None else max(0, min(15000, int(wait_ms)))
    return wait, max(5000, min(120000, int(timeout_s) * 1000))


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
    fp_targets = list(raw_paths)
    if not fp_targets and impact is not None:
        fp_targets = list(cast(list[str], impact.get("ui_files_changed", [])))
    target_repo, repo_key = _resolve_repo_for_capture(ws, repo_filter, fp_targets)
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

    capture_wait, capture_timeout = _capture_timing(policy, wait_ms, timeout_s)
    runtime = probe_browser_runtime(ws)
    if not runtime["ready"]:
        raise HarnessError("browser_runtime_unavailable", detail=runtime)

    ts = int(time.time()) if now is None else now
    vid_seed = f"vis:{fp.repo}:{fp.tree_sha}:{ts}:{secrets.token_hex(4)}"
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)
    with fs.SafeDir.open(out_dir, root=config.state) as area:
        output_info = os.fstat(area.fd)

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
        "wait_ms": capture_wait,
        "timeout_ms": capture_timeout,
        "max_console_errors": policy.max_console_errors,
        "auth_path_patterns": list(policy.auth_path_patterns),
        "out_dir": str(out_dir),
        "dev": str(output_info.st_dev),
        "ino": str(output_info.st_ino),
        "tree_sha_short": fp.tree_sha[:12],
        "targets": targets_payload,
    }

    t0 = time.monotonic()
    runner_timeout = max(
        30, int(timeout_s) * max(2, len(targets_payload) * len(eff_vps) + 1)
    )
    try:
        proc_rc, proc_stdout, proc_stderr = _run_capture(
            config,
            runtime["node"],
            _PLAYWRIGHT_RUNNER_JS,
            runner_cfg,
            out_dir,
            output_info,
            runner_timeout,
        )
    except subprocess.TimeoutExpired:
        fs.owned_tree(out_dir, root=config.state, expected=output_info)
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

    duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
    if proc_rc != 0:
        fs.owned_tree(out_dir, root=config.state, expected=output_info)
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
        fs.owned_tree(out_dir, root=config.state, expected=output_info)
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
                digest, size_b, w, h = _output_image(config, out_dir, output_info, p)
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
    vid_seed = (
        f"vis-attach:{fp.repo}:{fp.tree_sha}:{norm_r}:{ts}:{secrets.token_hex(4)}"
    )
    visual_id = "vis-" + hashlib.sha256(vid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.visual_proof_dir(config, ws) / visual_id
    files.ensure_private_dir(out_dir, base=config.state)
    with fs.SafeDir.open(out_dir, root=config.state) as area:
        output_info = os.fstat(area.fd)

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
            fs.owned_tree(out_dir, root=config.state, expected=output_info)
            raise HarnessError("invalid_png_artifact", detail={"path": str(src)})
        dest = out_dir / f"{slug}_{vp_label}_{kind}.png"
        with fs.SafeDir.open(out_dir, root=config.state, expected=output_info) as area:
            area.write_new(dest.name, file_tree.read(src))
            digest, size_b, w, h = _sha256_file(area.path / dest.name)
        if kind in ("fold", "spec") and not receipts.fold_dims_match_viewport(
            w, h, vp_label
        ):
            fs.owned_tree(out_dir, root=config.state, expected=output_info)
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


# harness: commands-about screens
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
    work_id: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Evaluate UI route impact & Tree-SHA visual proof compliance for `land` / `land-check`.

    With `work_id` the screenshots are used for that item: a verdict of one of its
    producers, or of their model family, neither counts nor clears a rejection.
    """
    ws = workspace.resolve()
    policy = load_ui_policy(ws)
    eff_require_review = bool(require_review or policy.require_visual_review)
    # Requiring visual review ALWAYS implies requiring visual proof (never fail open!).
    eff_require_visual = bool(
        require_visual or policy.require_visual_proof or eff_require_review
    )

    impact = analyze_ui_impact(ws, changed_files, repo_filter=repo_key, ref=ref)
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
    from harness_core import work

    makers = work.item_producers(config, ws, work_id, capture=latest_any)
    verdicts = receipts.tree_verdicts(
        config,
        ws,
        {repo_key: tree_sha},
        producers=work.item_producers(config, ws, work_id),
    )
    sticky_rej = receipts.standing_rejection(
        config,
        ws,
        kind="visual",
        repo=repo_key,
        tree_sha=tree_sha,
        capture=latest_any,
        holds=receipts.is_authenticated_capture_pass(config, ws, latest_any, makers),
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
    base_hint = policy.base_url or "http://localhost:3000"
    # What is committed at `ref` is the same tree whichever of its files is named. What is
    # not committed yet is part of the tree only where it is named.
    judged = ui_changed[:1] if ref else changed_files
    capture_cmd = capture_command(pages, base_hint, judged) if pages else ""
    review_cmd = shlex.join(
        [
            "harness",
            "consult",
            "--visual",
            "--",
            *(ui_changed if ref else changed_files),
        ]
    )
    # A landing asks about its source, which is not what lies where it is started.
    run_it = "In the source checkout, run" if ref else "Run"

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
            _producers=makers,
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
                _producers=makers,
                _verdicts=verdicts,
            )
            if valid_receipt is None:
                reasons = [
                    f"Dynamic-only UI route(s) affected ({routes_said(dynamic_routes)})"
                    " require explicit concrete visual proof:"
                    f" {dyn_reasons[0].rstrip('.')}. {run_it} this, with a page of each:"
                    f" `{capture_cmd}`."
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
                "command": capture_cmd
                or shlex.join(
                    [
                        *("harness", "ui", "routes", f"--repo={repo_key}"),
                        *([f"--ref={ref}"] if ref else []),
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
                "recommend opposite-provider visual review. A capture takes one verdict,"
                f" so take a new one: {run_it[0].lower()}{run_it[1:]} `{capture_cmd}`, then"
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
                "fix": f"{run_it} `{capture_cmd}` and visually verify screenshots with `{review_cmd}`."
                if default_routes
                else "Address the visual review findings and re-record a passing visual proof receipt.",
                "command": capture_cmd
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
            "Visual proof: none recorded yet. Run `harness ui capture --url <base-url>"
            f" --auto-routes{_asked_with(repo=repo)}`."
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
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Typed Unit-Aware Assertion Engine & Trusted Live QA Walkthrough Producer
# ---------------------------------------------------------------------------

_MAX_WALKTHROUGH_STEPS: Final = 20
_MAX_OBSERVATION_RESPONSE_BYTES: Final = 512 * 1024  # 512 KiB per response
_MAX_OBSERVATION_STRING_LEN: Final = 120
_VALID_WALKTHROUGH_ACTIONS: Final[frozenset[str]] = frozenset(
    {"goto", "click", "fill", "select", "reload", "wait", "dom_check"}
)
# Required and optional keys per assertion. The evaluator uses the same kind set.
_ASSERTION_FIELDS: Final[dict[str, tuple[set[str], set[str]]]] = {
    "equals": ({"field", "expected"}, {"unit", "observation"}),
    "range": ({"field"}, {"unit", "observation", "min", "max"}),
    "sum": (
        {"fields"},
        {
            "unit",
            "observation",
            "op",
            "target_field",
            "expected",
            "require_nonnegative",
        },
    ),
    "partition": (
        {"total", "parts"},
        {"unit", "observation", "allow_untracked", "require_nonnegative"},
    ),
    "dom_present": (set(), {"selector", "text"}),
    "dom_absent": (set(), {"selector", "text"}),
    "persisted_after_reload": (
        set(),
        {"field", "observation", "expected", "text", "selector"},
    ),
    "permission_denied": (set(), {"field", "observation"}),
    "independent_calc": (
        {"field"},
        {"unit", "observation", "expected_value", "expected_digest"},
    ),
}


def _policy_assertions(raw: object, path: Path) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        raise HarnessError(
            "workspace_policy_invalid",
            detail={
                "file": path.name,
                "key": "ui.assertions",
                "reason": "expected_array",
            },
        )
    items: list[dict[str, Any]] = []
    ids: set[str] = set()
    for i, entry in enumerate(cast(list[object], raw)):

        def bad(key: str, reason: str = "invalid_value") -> NoReturn:
            raise HarnessError(
                "workspace_policy_invalid",
                detail={
                    "file": path.name,
                    "key": f"ui.assertions.{i}.{key}",
                    "reason": reason,
                },
            )

        if not isinstance(entry, dict):
            bad("kind", "expected_table")
        spec = dict(cast(dict[str, Any], entry))
        kind = spec.get("kind")
        if not isinstance(kind, str) or kind.strip().lower() not in _ASSERTION_FIELDS:
            bad("kind", "unsupported_kind")
        kind = spec["kind"] = kind.strip().lower()
        required, optional = _ASSERTION_FIELDS[kind]
        for key in sorted(required - spec.keys()):
            bad(key, "missing_field")
        for key, value in spec.items():
            if (
                key not in required
                and key not in optional
                and key not in {"kind", "id", "label", "route"}
            ):
                bad(key, "unknown_key")
            if key in ("parts", "fields"):
                if (
                    not isinstance(value, list)
                    or not value
                    or not all(
                        isinstance(item, str) and item.strip()
                        for item in cast(list[object], value)
                    )
                ):
                    bad(key, "expected_nonempty_list")
            elif key in ("allow_untracked", "require_nonnegative"):
                if type(value) is not bool:
                    bad(key, "expected_bool")
            elif key in ("min", "max", "expected_value") or (
                key == "expected" and kind == "sum"
            ):
                if _to_decimal(value) is None:
                    bad(key, "expected_number")
            elif key == "expected":
                if not isinstance(value, (bool, int, float, str)) or (
                    type(value) is float and _to_decimal(value) is None
                ):
                    bad(key, "expected_scalar")
            elif not isinstance(value, str) or not value.strip():
                bad(key, "expected_nonempty_string")
        identifier = str(spec.get("id", f"AS-{i + 1}")).strip().upper()
        if identifier in ids:
            bad("id", "duplicate_id")
        ids.add(identifier)

        def one_of(*keys: str) -> None:
            if sum(k in spec for k in keys) != 1:
                bad(keys[0], "expected_exactly_one_of_" + "_".join(keys))

        if kind == "range":
            low, high = _to_decimal(spec.get("min")), _to_decimal(spec.get("max"))
            if low is None and high is None:
                bad("min", "expected_min_or_max")
            if low is not None and high is not None and low > high:
                bad("max", "inverted_range")
        elif kind == "sum":
            one_of("expected", "target_field")
            if spec.get("op", "==") not in ("==", "<=", ">=", "<", ">"):
                bad("op")
        elif kind in ("dom_present", "dom_absent"):
            one_of("text", "selector")
        elif kind == "persisted_after_reload":
            one_of("field", "text", "selector")
            if "field" not in spec and ("expected" in spec or "observation" in spec):
                bad("field", "missing_field")
        elif kind == "permission_denied" and "observation" in spec and "field" in spec:
            bad("field", "conflicting_observation")
        elif kind == "independent_calc":
            one_of("expected_value", "expected_digest")
            if "expected_digest" in spec and not re.fullmatch(
                r"[a-fA-F0-9]{64}", spec["expected_digest"]
            ):
                bad("expected_digest", "expected_sha256")
        items.append(spec)
    return tuple(items)


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, Decimal)):
        d = Decimal(val)
    elif isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return None
        d = Decimal(str(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
    else:
        return None
    if not d.is_finite():
        return None
    return d


def _lookup_obs_field(
    obs_by_name: Mapping[str, Mapping[str, Any]],
    ref: str,
    default_obs: str = "",
) -> tuple[bool, Any, Mapping[str, Any] | None]:
    """Resolve `obs_name.field_name` (or `field_name` with `default_obs`) inside declared observations."""
    clean = ref.strip()
    if not clean:
        return (False, None, None)
    if "." in clean:
        obs_name, field_key = clean.split(".", 1)
        obs = obs_by_name.get(obs_name)
        if obs is None:
            return (False, None, None)
        fields = cast(Mapping[str, Any], obs.get("fields") or {})
        if field_key in fields:
            return (True, fields[field_key], obs)
        if field_key == "status" and "status" in obs:
            return (True, obs["status"], obs)
        return (False, None, obs)
    if default_obs and default_obs in obs_by_name:
        obs = obs_by_name[default_obs]
        fields = cast(Mapping[str, Any], obs.get("fields") or {})
        if clean in fields:
            return (True, fields[clean], obs)
    for obs in obs_by_name.values():
        fields = cast(Mapping[str, Any], obs.get("fields") or {})
        if clean in fields:
            return (True, fields[clean], obs)
    return (False, None, None)


def _check_unit_match(
    spec: Mapping[str, Any],
    obs: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    expected_unit = str(spec.get("unit", "")).strip().lower()
    if not expected_unit:
        return (True, "")
    if obs is None:
        return (False, f"expected unit {expected_unit!r} but observation is missing")
    obs_unit = str(obs.get("unit", "")).strip().lower()
    unit_field = str(spec.get("unit_field", "")).strip()
    if unit_field:
        fields = cast(Mapping[str, Any], obs.get("fields") or {})
        raw_uf = fields.get(unit_field)
        obs_unit = str(raw_uf).strip().lower() if raw_uf is not None else ""
    if not obs_unit:
        return (
            False,
            f"unit mismatch: expected {expected_unit!r}, observed unit is unspecified",
        )
    if obs_unit != expected_unit:
        return (
            False,
            f"unit mismatch: expected {expected_unit!r}, observed {obs_unit!r}",
        )
    return (True, "")


def _assertion_input_error(raw: Mapping[str, Any], kind: str, has_reload: bool) -> str:
    """Check assertion definitions independently of the observed page and API values."""

    def present(key: str) -> bool:
        return bool(str(raw.get(key) or "").strip())

    def references(key: str) -> bool:
        values = raw.get(key)
        if not isinstance(values, (list, tuple)):
            return False
        refs = cast(Sequence[object], values)
        return bool(refs) and all(isinstance(ref, str) and ref.strip() for ref in refs)

    if kind not in _ASSERTION_FIELDS:
        return f"Unsupported assertion kind {kind!r}."
    if kind in ("equals", "range", "independent_calc") and not present("field"):
        return f"{kind} requires a field."
    if kind == "equals" and "expected" not in raw:
        return "equals requires an expected value."
    if kind == "partition" and (not present("total") or not references("parts")):
        return "Partition assertion requires `total` and non-empty `parts`."
    if kind == "sum":
        if str(raw.get("op", "==")).strip() not in (
            "==",
            "<=",
            ">=",
            "<",
            ">",
        ) or not references("fields"):
            return "Sum assertion requires `fields` and valid `op` (==, <=, >=, <, >)."
        if not present("target_field") and _to_decimal(raw.get("expected")) is None:
            return "Sum requires a target field or numeric expected value."
    if kind == "range":
        low, high = _to_decimal(raw.get("min")), _to_decimal(raw.get("max"))
        if (
            (low is None and high is None)
            or (raw.get("min") is not None and low is None)
            or (raw.get("max") is not None and high is None)
        ):
            return "Range requires numeric min or max bounds."
        if low is not None and high is not None and low > high:
            return "Range minimum exceeds maximum."
    if kind in ("dom_present", "dom_absent") and not (
        present("text") or present("selector")
    ):
        return "DOM assertions require text or a selector."
    if kind == "persisted_after_reload":
        if not has_reload:
            return "No `reload` step executed to verify persistence after reload."
        if not any(present(key) for key in ("field", "selector", "text")):
            return "persisted_after_reload requires `field`, `selector`, or `text`."
    if kind == "independent_calc":
        digest = str(raw.get("expected_digest") or "").strip()
        if digest and not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            return "Invalid independent calculation digest."
        if not digest and _to_decimal(raw.get("expected_value")) is None:
            return "independent_calc requires `expected_value` or `expected_digest`."
    return ""


def evaluate_typed_assertions(
    assertions: Sequence[Mapping[str, Any]],
    *,
    steps: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    base_url: str = "",
) -> list[dict[str, Any]]:
    """Evaluate typed, unit-aware assertions using exact Decimal arithmetic (zero `eval()`)."""
    # Index latest observation per name (and phase-scoped snapshots for reload persistence).
    obs_by_name: dict[str, dict[str, Any]] = {}
    obs_before_reload: dict[str, dict[str, Any]] = {}
    obs_after_reload: dict[str, dict[str, Any]] = {}
    for obs in observations:
        name = str(obs.get("name", "")).strip()
        if not name:
            continue
        obs_dict = dict(obs)
        obs_by_name[name] = obs_dict
        phase = str(obs.get("phase", "")).strip().lower()
        if phase == "before_reload":
            obs_before_reload[name] = obs_dict
        elif phase == "after_reload":
            obs_after_reload[name] = obs_dict

    has_reload = any(str(st.get("action", "")).lower() == "reload" for st in steps)
    results: list[dict[str, Any]] = []
    for idx, raw in enumerate(assertions, start=1):
        aid = str(raw.get("id") or f"AS-{idx}").strip()
        kind = str(raw.get("kind", "")).strip().lower()
        label = str(raw.get("label") or aid).strip()
        unit = str(raw.get("unit", "")).strip()
        default_obs = str(raw.get("observation", "")).strip()
        raw_route = str(raw.get("route", "")).strip()
        route_filter = normalize_route(raw_route) if raw_route else ""
        bare_route_req = bool(route_filter) and not any(
            ch in raw_route for ch in ("?", "#", ";")
        )

        def _step_matches_route(
            st_obj: Mapping[str, Any],
            _rf: str = route_filter,
            _bare: bool = bare_route_req,
        ) -> bool:
            if not _rf:
                return True
            eff_route = receipts.verified_step_route(
                st_obj, base_url=base_url, require_bare=_bare
            )
            if not eff_route:
                return False
            if "[" in _rf:
                return receipts.dynamic_template_matches(_rf, eff_route)
            return normalize_route(eff_route) == _rf

        if input_error := _assertion_input_error(raw, kind, has_reload):
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": False,
                    "observed": {},
                    "reason": input_error,
                }
            )
            continue

        if route_filter and not any(_step_matches_route(st) for st in steps):
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": False,
                    "observed": {},
                    "reason": f"No valid walkthrough step visited required route {route_filter}.",
                }
            )
            continue

        if kind == "partition":
            total_ref = str(raw.get("total", "")).strip()
            parts_refs = [
                str(p).strip()
                for p in cast(list[Any], raw.get("parts") or [])
                if str(p).strip()
            ]
            allow_untracked = bool(raw.get("allow_untracked", False))
            req_nonneg = bool(raw.get("require_nonnegative", True))
            ok_t, raw_t, obs_t = _lookup_obs_field(obs_by_name, total_ref, default_obs)
            dec_t = _to_decimal(raw_t) if ok_t else None
            if dec_t is None:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {total_ref: raw_t if ok_t else None},
                        "reason": f"Missing or non-numeric partition total `{total_ref}`.",
                    }
                )
                continue
            unit_ok, unit_err = _check_unit_match(raw, obs_t)
            part_vals: dict[str, str] = {}
            dec_parts: list[Decimal] = []
            missing_parts: list[str] = []
            unit_mismatch_reason = unit_err if not unit_ok else ""
            seen_units: set[str] = set()
            if obs_t is not None and str(obs_t.get("unit", "")).strip():
                seen_units.add(str(obs_t.get("unit", "")).strip().lower())
            for pr in parts_refs:
                ok_p, raw_p, obs_p = _lookup_obs_field(obs_by_name, pr, default_obs)
                dp = _to_decimal(raw_p) if ok_p else None
                if dp is None:
                    missing_parts.append(pr)
                else:
                    part_vals[pr] = str(dp)
                    dec_parts.append(dp)
                    if obs_p is not None and str(obs_p.get("unit", "")).strip():
                        seen_units.add(str(obs_p.get("unit", "")).strip().lower())
                    if not unit_mismatch_reason:
                        p_u_ok, p_u_err = _check_unit_match(raw, obs_p)
                        if not p_u_ok:
                            unit_mismatch_reason = p_u_err
            if not unit_mismatch_reason and len(seen_units) > 1:
                unit_mismatch_reason = (
                    f"unit mismatch across partition operands: {sorted(seen_units)}"
                )
            if missing_parts:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {"total": str(dec_t), "parts": part_vals},
                        "reason": f"Missing or non-numeric partition part(s): {', '.join(missing_parts)}.",
                    }
                )
                continue
            if unit_mismatch_reason:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {"total": str(dec_t), "parts": part_vals},
                        "reason": unit_mismatch_reason,
                    }
                )
                continue
            if req_nonneg and (dec_t < 0 or any(p < 0 for p in dec_parts)):
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {"total": str(dec_t), "parts": part_vals},
                        "reason": "Negative value encountered where non-negative counts are required.",
                    }
                )
                continue
            part_sum = sum(dec_parts, Decimal(0))
            passed = (part_sum <= dec_t) if allow_untracked else (part_sum == dec_t)
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": passed,
                    "observed": {
                        "total": str(dec_t),
                        "parts_sum": str(part_sum),
                        "parts": part_vals,
                    },
                    "reason": (
                        ""
                        if passed
                        else f"Partition violation ({unit or 'items'}): sum(parts)={part_sum} "
                        f"{'>' if allow_untracked else '!='} total={dec_t}."
                    ),
                }
            )
            continue

        if kind == "sum":
            fields_refs = [
                str(p).strip()
                for p in cast(list[Any], raw.get("fields") or [])
                if str(p).strip()
            ]
            op = str(raw.get("op", "==")).strip()
            target_ref = str(raw.get("target_field", "")).strip()
            expected_raw = raw.get("expected")
            req_nonneg = bool(raw.get("require_nonnegative", True))
            vals: list[Decimal] = []
            obs_map: dict[str, str] = {}
            operand_obs: list[Mapping[str, Any] | None] = []
            missing: list[str] = []
            for fr in fields_refs:
                ok_f, rv, ob = _lookup_obs_field(obs_by_name, fr, default_obs)
                df = _to_decimal(rv) if ok_f else None
                if df is None:
                    missing.append(fr)
                else:
                    vals.append(df)
                    obs_map[fr] = str(df)
                    operand_obs.append(ob)
            target_obs: Mapping[str, Any] | None = None
            if target_ref:
                ok_tgt, raw_tgt, target_obs = _lookup_obs_field(
                    obs_by_name, target_ref, default_obs
                )
                tgt_dec = _to_decimal(raw_tgt) if ok_tgt else None
            else:
                tgt_dec = _to_decimal(expected_raw)
            if missing or tgt_dec is None:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": obs_map,
                        "reason": "Missing or non-numeric operand(s) in sum assertion.",
                    }
                )
                continue
            sum_unit_err = ""
            sum_seen_units: set[str] = set()
            check_obs_list = list(operand_obs)
            if target_ref:
                check_obs_list.append(target_obs)
            for ob_item in check_obs_list:
                if ob_item is not None and str(ob_item.get("unit", "")).strip():
                    sum_seen_units.add(str(ob_item.get("unit", "")).strip().lower())
                if not sum_unit_err:
                    u_ok, u_err = _check_unit_match(raw, ob_item)
                    if not u_ok:
                        sum_unit_err = u_err
            if not sum_unit_err and len(sum_seen_units) > 1:
                sum_unit_err = (
                    f"unit mismatch across sum operands: {sorted(sum_seen_units)}"
                )
            if sum_unit_err:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": obs_map,
                        "reason": sum_unit_err,
                    }
                )
                continue
            if req_nonneg and any(v < 0 for v in vals):
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": obs_map,
                        "reason": "Negative operand in non-negative sum assertion.",
                    }
                )
                continue
            total = sum(vals, Decimal(0))
            cmp_map = {
                "==": total == tgt_dec,
                "<=": total <= tgt_dec,
                ">=": total >= tgt_dec,
                "<": total < tgt_dec,
                ">": total > tgt_dec,
            }
            passed = cmp_map[op]
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": passed,
                    "observed": {"sum": str(total), "target": str(tgt_dec), **obs_map},
                    "reason": ""
                    if passed
                    else f"Sum check failed: {total} {op} {tgt_dec} is False.",
                }
            )
            continue

        if kind == "equals":
            field_ref = str(raw.get("field", "")).strip()
            expected_val = raw.get("expected")
            ok_f, actual_val, ob = _lookup_obs_field(
                obs_by_name, field_ref, default_obs
            )
            if not ok_f:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {},
                        "reason": f"Missing observation field `{field_ref}`.",
                    }
                )
                continue
            u_ok, u_err = _check_unit_match(raw, ob)
            if not u_ok:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {field_ref: actual_val},
                        "reason": u_err,
                    }
                )
                continue
            dec_a = _to_decimal(actual_val)
            dec_e = _to_decimal(expected_val)
            if dec_a is not None and dec_e is not None:
                passed = dec_a == dec_e
            else:
                passed = actual_val == expected_val
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": passed,
                    "observed": {field_ref: actual_val, "expected": expected_val},
                    "reason": ""
                    if passed
                    else f"Expected {field_ref} == {expected_val!r}, observed {actual_val!r}.",
                }
            )
            continue

        if kind == "range":
            field_ref = str(raw.get("field", "")).strip()
            min_v = _to_decimal(raw.get("min")) if raw.get("min") is not None else None
            max_v = _to_decimal(raw.get("max")) if raw.get("max") is not None else None
            ok_f, actual_val, ob = _lookup_obs_field(
                obs_by_name, field_ref, default_obs
            )
            dec_a = _to_decimal(actual_val) if ok_f else None
            if dec_a is None or (min_v is None and max_v is None):
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {field_ref: actual_val if ok_f else None},
                        "reason": f"Missing numeric field `{field_ref}` or min/max bounds.",
                    }
                )
                continue
            u_ok, u_err = _check_unit_match(raw, ob)
            if not u_ok:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {field_ref: str(dec_a)},
                        "reason": u_err,
                    }
                )
                continue
            passed = (min_v is None or dec_a >= min_v) and (
                max_v is None or dec_a <= max_v
            )
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": passed,
                    "observed": {field_ref: str(dec_a)},
                    "reason": ""
                    if passed
                    else f"Value {dec_a} outside allowed range [{min_v}, {max_v}].",
                }
            )
            continue

        if kind in ("dom_present", "dom_absent"):
            needle_text = str(raw.get("text", "")).strip()
            needle_sel = str(raw.get("selector", "")).strip()
            matching_steps = [st for st in steps if _step_matches_route(st)]
            if not matching_steps:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {},
                        "reason": f"No walkthrough step visited route {route_filter or '(any)'}.",
                    }
                )
                continue
            found_count = 0
            measured_steps = 0
            unmeasured_steps = 0
            selector_error = False
            for st in matching_steps:
                dom = cast(Mapping[str, Any], st.get("dom") or {})
                step_measured = False
                if needle_sel:
                    sel_counts = cast(
                        Mapping[str, Any], st.get("selector_counts") or {}
                    )
                    if needle_sel in sel_counts:
                        raw_val = sel_counts[needle_sel]
                        if isinstance(raw_val, bool) or not isinstance(raw_val, int):
                            selector_error = True
                        elif raw_val < 0:
                            selector_error = True
                        else:
                            step_measured = True
                            found_count = max(found_count, raw_val)
                elif needle_text:
                    text_matches = cast(Mapping[str, Any], st.get("text_matches") or {})
                    if needle_text in text_matches:
                        step_measured = True
                        if bool(text_matches[needle_text]):
                            found_count += 1
                    else:
                        body = str(dom.get("body_text_sample", ""))
                        # Never treat an empty DOM sample (e.g. when extractDomSummary threw) as
                        # measured absence for `dom_absent`!
                        if (
                            "body_text_sample" in dom
                            and (kind == "dom_present" or bool(body.strip()))
                            and not bool(dom.get("body_text_truncated", False))
                            and len(body) < 3990
                        ):
                            step_measured = True
                            if needle_text.lower() in body.lower():
                                found_count += 1
                if step_measured:
                    measured_steps += 1
                else:
                    unmeasured_steps += 1
            # For `dom_absent`, EVERY matching step must be cleanly measured (an unmeasured or
            # errored step could hide the forbidden element). For `dom_present`, any selector error
            # or zero measured steps fails closed.
            absent_incomplete = kind == "dom_absent" and unmeasured_steps > 0
            if selector_error or measured_steps == 0 or absent_incomplete:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {
                            "measured_steps": measured_steps,
                            "unmeasured_steps": unmeasured_steps,
                            "selector_error": selector_error,
                        },
                        "reason": (
                            f"DOM selector {needle_sel!r} failed to evaluate cleanly in browser (failing closed)."
                            if selector_error
                            else f"DOM check for {needle_sel or needle_text!r} was not measured on all matching steps "
                            f"({measured_steps} measured, {unmeasured_steps} unmeasured; failing closed)."
                        ),
                    }
                )
                continue
            passed = found_count > 0 if kind == "dom_present" else found_count == 0
            target_desc = (
                f"selector `{needle_sel}`" if needle_sel else f"text {needle_text!r}"
            )
            results.append(
                {
                    "id": aid,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "ok": passed,
                    "observed": {"matches": found_count},
                    "reason": (
                        ""
                        if passed
                        else (
                            f"Required {target_desc} was NOT found on rendered route."
                            if kind == "dom_present"
                            else f"Forbidden {target_desc} IS STILL PRESENT on rendered route (matches={found_count})."
                        )
                    ),
                }
            )
            continue

        if kind == "persisted_after_reload":
            reload_steps = [
                st
                for st in steps
                if str(st.get("action", "")).lower() == "reload"
                and _step_matches_route(st)
            ]
            if not reload_steps:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {},
                        "reason": "No `reload` step executed to verify persistence after reload.",
                    }
                )
                continue
            field_ref = str(raw.get("field", "")).strip()
            needle_text = str(raw.get("text", "")).strip()
            needle_sel = str(raw.get("selector", "")).strip()
            expected_val = raw.get("expected")
            if field_ref:
                ok_b, val_b, _ = _lookup_obs_field(
                    obs_before_reload, field_ref, default_obs
                )
                ok_a, val_a, _ = _lookup_obs_field(
                    obs_after_reload, field_ref, default_obs
                )
                if not ok_b or not ok_a:
                    results.append(
                        {
                            "id": aid,
                            "kind": kind,
                            "label": label,
                            "unit": unit,
                            "ok": False,
                            "observed": {
                                "before": val_b if ok_b else None,
                                "after": val_a if ok_a else None,
                            },
                            "reason": f"Persistence check missing before/after reload observation for `{field_ref}`.",
                        }
                    )
                    continue
                passed = val_b == val_a and (
                    expected_val is None or val_a == expected_val
                )
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {"before": val_b, "after": val_a},
                        "reason": ""
                        if passed
                        else f"State failed to persist across reload: before={val_b!r}, after={val_a!r}, expected={expected_val!r}.",
                    }
                )
            else:
                last_reload = reload_steps[-1]
                dom_after = cast(Mapping[str, Any], last_reload.get("dom") or {})
                if needle_sel:
                    sc = cast(
                        Mapping[str, Any], last_reload.get("selector_counts") or {}
                    )
                    cnt = int(sc.get(needle_sel, 0) or 0)
                    passed = cnt > 0
                else:
                    passed = (
                        needle_text.lower()
                        in str(dom_after.get("body_text_sample", "")).lower()
                    )
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {"persisted": passed},
                        "reason": ""
                        if passed
                        else f"Expected UI state ({needle_sel or needle_text}) did not persist after reload.",
                    }
                )
            continue

        if kind == "permission_denied":
            target_obs_name = default_obs or str(raw.get("field", "")).strip()
            obs = obs_by_name.get(target_obs_name) if target_obs_name else None
            if obs is not None:
                code = int(obs.get("status", 0) or 0)
                passed = code in (401, 403)
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {"status": code},
                        "reason": ""
                        if passed
                        else f"Permission denial expected HTTP 401/403 on `{target_obs_name}`, observed HTTP {code}.",
                    }
                )
            else:
                matching = [st for st in steps if _step_matches_route(st)]
                codes = [int(st.get("status_code", 0) or 0) for st in matching]
                passed = any(c in (401, 403) for c in codes)
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {"status_codes": codes},
                        "reason": ""
                        if passed
                        else f"Expected HTTP 401/403 denial on {route_filter or 'step'}, observed {codes}.",
                    }
                )
            continue

        if kind == "independent_calc":
            field_ref = str(raw.get("field", "")).strip()
            exp_val_raw = raw.get("expected_value")
            exp_digest = str(raw.get("expected_digest", "")).strip().lower()
            ok_f, actual_val, ob = _lookup_obs_field(
                obs_by_name, field_ref, default_obs
            )
            dec_a = _to_decimal(actual_val) if ok_f else None
            if dec_a is None:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {field_ref: actual_val if ok_f else None},
                        "reason": f"Missing numeric observation `{field_ref}` for independent calculation.",
                    }
                )
                continue
            u_ok, u_err = _check_unit_match(raw, ob)
            if not u_ok:
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": False,
                        "observed": {field_ref: str(dec_a)},
                        "reason": u_err,
                    }
                )
                continue
            if exp_digest:
                token = f"{unit.lower()}:{dec_a.normalize()}"
                actual_dig = hashlib.sha256(token.encode("utf-8")).hexdigest()
                passed = actual_dig == exp_digest
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {field_ref: str(dec_a), "digest": actual_dig[:16]},
                        "reason": ""
                        if passed
                        else "Observed value does not match independent calculation digest.",
                    }
                )
            else:
                dec_e = _to_decimal(exp_val_raw)
                # Definition checked by _assertion_input_error.
                assert dec_e is not None
                passed = dec_a == dec_e
                results.append(
                    {
                        "id": aid,
                        "kind": kind,
                        "label": label,
                        "unit": unit,
                        "ok": passed,
                        "observed": {field_ref: str(dec_a), "expected": str(dec_e)},
                        "reason": ""
                        if passed
                        else f"Independent calculation mismatch ({unit or 'value'}): observed={dec_a}, expected={dec_e}.",
                    }
                )
    inv_digests = {
        str(r.get("id", "")).strip().upper(): str(r["contract_invariant_digest"])
        for r in assertions
        if str(r.get("id", "")).strip() and r.get("contract_invariant_digest")
    }
    if inv_digests:
        for res_item in results:
            dig = inv_digests.get(str(res_item.get("id", "")).strip().upper())
            if dig:
                res_item["contract_invariant_digest"] = dig
    return results


_WALKTHROUGH_RUNNER_JS: Final = (
    _RUNNER_OUTPUT_JS
    + r"""
const fs = require('fs');
const path = require('path');

function loadPlaywright(modPath) {
  return require(modPath);
}

function isRestrictedIpv4Octets(a, b, c, d) {
  if ([a, b, c, d].some((v) => !Number.isInteger(v) || v < 0 || v > 255)) return true;
  if (a === 169 && b === 254) return true;
  if (a === 0) return true;
  if (a >= 224) return true;
  return false;
}

function parseIpv6ToHextets(addr) {
  let s = addr.toLowerCase();
  const zoneIdx = s.indexOf('%');
  if (zoneIdx !== -1) s = s.slice(0, zoneIdx);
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

function isBlockedRequestUrl(rawUrl, isNavigation, allowedOrigins) {
  let u;
  try { u = new URL(rawUrl); } catch (_) { return true; }
  if (u.username || u.password) return true;
  if (u.protocol === 'data:' || u.protocol === 'blob:') {
    return Boolean(isNavigation);
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return true;
  if (!allowedOrigins.has(u.origin)) {
    return true;
  }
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
    if (h.every((v) => v === 0)) return true;
    if ((h[0] & 0xff00) === 0xff00 || (h[0] & 0xffc0) === 0xfe80) return true;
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

function extractDotted(obj, dotted) {
  if (!obj || typeof obj !== 'object') return undefined;
  let cur = obj;
  for (const part of String(dotted).split('.')) {
    if (cur === null || cur === undefined || typeof cur !== 'object') return undefined;
    if (Array.isArray(cur)) {
      const idx = Number(part);
      if (!Number.isInteger(idx) || idx < 0 || idx >= cur.length) return undefined;
      cur = cur[idx];
    } else if (Object.prototype.hasOwnProperty.call(cur, part)) {
      cur = cur[part];
    } else {
      return undefined;
    }
  }
  if (cur === null || typeof cur === 'number' || typeof cur === 'boolean') return cur;
  if (typeof cur === 'string') return cur.slice(0, 120);
  return undefined;
}

async function extractDomSummary(page, selectors, textChecks) {
  const base = await page.evaluate(({ texts }) => {
    const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
    const fullBody = clean(document.body ? document.body.innerText : '');
    const fullBodyLower = fullBody.toLowerCase();
    const bodyText = fullBody.slice(0, 4000);
    const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
      .map((el) => clean(el.textContent))
      .filter(Boolean)
      .slice(0, 12);
    const overflowPx = Math.max(0, Math.round((document.documentElement.scrollWidth || 0) - window.innerWidth));
    const textMatches = {};
    for (const needle of (texts || [])) {
      textMatches[needle] = fullBodyLower.includes(String(needle).toLowerCase());
    }
    return {
      title: clean(document.title || ''),
      headings,
      horizontal_overflow: overflowPx > 2,
      overflow_px: overflowPx,
      body_text_sample: bodyText,
      body_text_truncated: fullBody.length > 4000,
      text_matches: textMatches,
    };
  }, { texts: textChecks });
  const selectorCounts = {};
  for (const sel of (selectors || [])) {
    try {
      selectorCounts[sel] = await page.locator(sel).count();
    } catch (_) {
      selectorCounts[sel] = -1;
    }
  }
  base.selector_counts = selectorCounts;
  return base;
}

(async () => {
  const cfgPath = process.argv[2];
  const cfg = JSON.parse(fs.readFileSync(cfgPath, 'utf8'));
  output = cfg;
  outputName(cfg.pid_file);
  const { chromium } = loadPlaywright(cfg.playwright_module);
  const launchArgs = ['--disable-dev-shm-usage'];
  if (cfg.no_sandbox) launchArgs.push('--no-sandbox');
  const launchOpts = {
    headless: !cfg.headed,
    chromiumSandbox: !cfg.no_sandbox,
    args: launchArgs,
  };
  if (cfg.chrome_executable) launchOpts.executablePath = cfg.chrome_executable;

  let browserServer = null;
  let browser = null;
  const shutdown = async () => {
    if (browser) await browser.close().catch(() => {});
    if (browserServer) await browserServer.close().catch(() => {});
  };
  process.on('SIGTERM', () => { shutdown().finally(() => process.exit(143)); });

  const stepResults = [];
  const observations = [];
  const deploymentMeta = {
    deployed_frontend_sha: '',
    deployed_backend_sha: '',
    deployment_id: '',
  };

  try {
    if (typeof chromium.launchServer === 'function' && typeof chromium.connect === 'function') {
      browserServer = await chromium.launchServer(launchOpts);
      const bProc = typeof browserServer.process === 'function' ? browserServer.process() : null;
      if (bProc && bProc.pid && cfg.pid_file) {
        let startTok = '';
        try {
          const statRaw = fs.readFileSync(`/proc/${bProc.pid}/stat`, 'utf8');
          const rp = statRaw.lastIndexOf(')');
          if (rp > 0) {
            const fields = statRaw.slice(rp + 2).trim().split(/\s+/);
            if (fields.length >= 20) startTok = fields[19];
          }
        } catch (_) {}
        writeOutput(cfg.pid_file, startTok ? `${bProc.pid}:${startTok}` : String(bProc.pid));
      }
      browser = await chromium.connect(browserServer.wsEndpoint());
    } else {
      browser = await chromium.launch(launchOpts);
    }

    const vp = cfg.viewport;
    const vpLabel = `${vp.width}x${vp.height}`;
    const ctxOpts = { viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1, serviceWorkers: 'block' };
    if (cfg.storage_state) ctxOpts.storageState = cfg.storage_state;

    const context = await browser.newContext(ctxOpts);
    // A probe is subject to the same origin policy as responses from the page.
    const baseOrigin = new URL(cfg.base_url).origin;
    const allowedOrigins = new Set([baseOrigin, ...(cfg.allowed_origins || [])]);
    await context.route('**/*', (route) => {
      const req = route.request();
      const isNav = typeof req.isNavigationRequest === 'function' ? req.isNavigationRequest() : false;
      if (isBlockedRequestUrl(req.url(), isNav, allowedOrigins)) {
        return route.abort('blockedbyclient');
      }
      return route.continue();
    });

    const page = await context.newPage();
    if (typeof page.on === 'function') {
      page.on('popup', (p) => { if (p && typeof p.close === 'function') p.close().catch(() => {}); });
    }

    // Where the settings name an address for the revision, that one alone says it. What a
    // page says beside it fills in nothing and lengthens nothing. It can only disagree.
    function observeDeployment(field, raw, onPage = false) {
      const only = onPage && Boolean(cfg.version_url);
      if (raw === undefined || raw === null) return;
      if (typeof raw !== 'string' || !raw.trim()) {
        deploymentMeta.probe_error = 'invalid_field';
        return;
      }
      const value = raw.trim();
      const prior = deploymentMeta[field];
      if (field !== 'deployment_id') {
        if (!/^[a-f0-9]{7,64}$/i.test(value)) {
          deploymentMeta.probe_error = 'invalid_revision';
          return;
        }
        if (prior && (prior.toLowerCase().startsWith(value.toLowerCase()) ||
                      value.toLowerCase().startsWith(prior.toLowerCase()))) {
          if (value.length > prior.length && !only) deploymentMeta[field] = value;
          return;
        }
      }
      if (prior && prior !== value) {
        deploymentMeta.probe_error = 'conflicting_observations';
        return;
      }
      if (!prior && only) return;
      deploymentMeta[field] = value;
    }
    if (cfg.version_url) {
      if (isBlockedRequestUrl(cfg.version_url, true, allowedOrigins)) {
        deploymentMeta.probe_error = 'blocked';
      } else {
        try {
          const response = await context.request.get(cfg.version_url, { timeout: Math.min(8000, cfg.timeout_ms), maxRedirects: 0 });
          if (!response.ok()) {
            deploymentMeta.probe_error = 'http_status';
          } else {
            const txt = await response.text();
            if (txt.length > 65536) {
              deploymentMeta.probe_error = 'oversized';
            } else {
              const j = JSON.parse(txt);
              observeDeployment('deployed_frontend_sha', extractDotted(j, cfg.frontend_sha_field));
              observeDeployment('deployed_backend_sha', extractDotted(j, cfg.backend_sha_field));
              observeDeployment('deployment_id', extractDotted(j, cfg.deployment_id_field));
              if (!deploymentMeta.deployed_frontend_sha && !deploymentMeta.deployed_backend_sha) {
                deploymentMeta.probe_error = 'revision_missing';
              }
            }
          }
        } catch (error) {
          deploymentMeta.probe_error = error instanceof SyntaxError ? 'invalid_json' : 'request_failed';
        }
      }
    }

    let currentPhase = 'before_reload';
    let currentStepIdx = 0;
    let stepSawDenied = false;
    const pendingObsPromises = [];

    page.on('response', (resp) => {
      const rUrl = resp.url();
      let u;
      try { u = new URL(rUrl); } catch (_) { return; }
      if (!allowedOrigins.has(u.origin)) return;
      const rStatus = resp.status();
      if (rStatus === 401 || rStatus === 403) stepSawDenied = true;

      try {
        const headers = resp.headers();
        observeDeployment('deployed_frontend_sha', headers['x-frontend-revision'], true);
        observeDeployment('deployed_frontend_sha', headers['x-app-revision'], true);
        observeDeployment('deployed_backend_sha', headers['x-backend-revision'], true);
        observeDeployment('deployment_id', headers['x-deployment-id'], true);
      } catch (_) {
        deploymentMeta.probe_error = 'header_read_failed';
      }

      const matches = (cfg.observation_specs || []).filter((spec) => {
        const needle = spec.api_match || spec.url_contains || '';
        if (!needle) return false;
        return u.pathname.includes(needle);
      });
      if (matches.length === 0) return;

      const phaseSnap = currentPhase;
      const stepSnap = currentStepIdx;
      const status = resp.status();
      const hdrs = resp.headers ? resp.headers() : {};
      const clen = Number(hdrs['content-length'] || 0);
      if (clen > cfg.max_response_bytes) return;

      const p = (async () => {
        try {
          const buf = await resp.body();
          if (!buf || buf.length > cfg.max_response_bytes) return;
          let parsed = null;
          try { parsed = JSON.parse(buf.toString('utf8')); } catch (_) { parsed = null; }
          for (const spec of matches) {
            const fieldsOut = {};
            if (parsed && typeof parsed === 'object' && spec.fields) {
              for (const [alias, dotted] of Object.entries(spec.fields)) {
                const v = extractDotted(parsed, dotted);
                if (v !== undefined) fieldsOut[alias] = v;
              }
            }
            let obsUnit = String(spec.unit || '');
            if (!obsUnit && spec.unit_field && parsed && typeof parsed === 'object') {
              const uv = extractDotted(parsed, spec.unit_field);
              if (typeof uv === 'string') obsUnit = uv;
            }
            observations.push({
              name: String(spec.name),
              step_index: stepSnap,
              phase: phaseSnap,
              path: u.pathname,
              status,
              unit: obsUnit,
              fields: fieldsOut,
            });
          }
        } catch (_) {}
      })();
      pendingObsPromises.push(p);
    });

    let pageQueryBypass = false;
    for (let i = 0; i < cfg.steps.length; i++) {
      const st = cfg.steps[i];
      currentStepIdx = i + 1;
      stepSawDenied = false;
      const consoleErrors = [];
      const pageErrors = [];
      const stepNavUrls = [];
      let captureStarted = false;
      let navigatedDuringCapture = false;
      const onConsole = (msg) => {
        if (msg.type() === 'error') {
          const loc = (msg.location && msg.location()) ? String(msg.location().url || '') : '';
          const txt = msg.text() || '';
          if (/\/favicon\.ico(?:$|\?)/i.test(loc) && /404/.test(txt)) return;
          if (st.expect_denied && /status of (401|403)\b/i.test(txt)) return;
          consoleErrors.push(txt.slice(0, 200));
        }
      };
      const onPageError = (err) => {
        pageErrors.push(String(err && err.message ? err.message : err).slice(0, 200));
      };
      const onFrameNav = (frame) => {
        if (!page.mainFrame || frame === page.mainFrame()) {
          try {
            const fUrl = frame.url();
            if (fUrl) stepNavUrls.push(String(fUrl));
          } catch (_) {}
          if (captureStarted) {
            navigatedDuringCapture = true;
          }
        }
      };
      const onStepRequest = (req) => {
        try {
          const isNav = typeof req.isNavigationRequest === 'function' ? req.isNavigationRequest() : false;
          const isMain = !page.mainFrame || (typeof req.frame === 'function' && req.frame() === page.mainFrame());
          if (isNav && isMain) {
            const rUrl = req.url();
            if (rUrl) stepNavUrls.push(String(rUrl));
          }
        } catch (_) {}
      };
      page.on('console', onConsole);
      page.on('pageerror', onPageError);
      if (typeof page.on === 'function') {
        page.on('framenavigated', onFrameNav);
        page.on('request', onStepRequest);
      }

      let statusCode = 0;
      let stepError = '';
      let requestedUrl = st.url || page.url();
      try {
        if (st.action === 'goto') {
          const resp = await page.goto(st.url, { waitUntil: 'domcontentloaded', timeout: cfg.timeout_ms });
          if (resp) statusCode = resp.status();
          await page.waitForLoadState('networkidle', { timeout: Math.min(5000, cfg.timeout_ms) }).catch(() => {});
        } else if (st.action === 'reload') {
          currentPhase = 'after_reload';
          const resp = await page.reload({ waitUntil: 'domcontentloaded', timeout: cfg.timeout_ms });
          if (resp) statusCode = resp.status();
          await page.waitForLoadState('networkidle', { timeout: Math.min(5000, cfg.timeout_ms) }).catch(() => {});
        } else if (st.action === 'click') {
          await page.locator(st.selector).first().click({ timeout: Math.min(10000, cfg.timeout_ms) });
          await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => {});
          statusCode = 200;
        } else if (st.action === 'fill') {
          await page.locator(st.selector).first().fill(String(st.value || ''), { timeout: Math.min(10000, cfg.timeout_ms) });
          statusCode = 200;
        } else if (st.action === 'select') {
          await page.locator(st.selector).first().selectOption(String(st.value || ''), { timeout: Math.min(10000, cfg.timeout_ms) });
          await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => {});
          statusCode = 200;
        } else if (st.action === 'wait') {
          if (st.selector) {
            await page.waitForSelector(st.selector, { timeout: Math.min(10000, cfg.timeout_ms) });
          }
          statusCode = 200;
        } else if (st.action === 'dom_check') {
          statusCode = 200;
        }
        if (cfg.wait_ms > 0) await page.waitForTimeout(cfg.wait_ms);
      } catch (err) {
        stepError = String(err && err.message ? err.message : err).slice(0, 240);
      }

      await Promise.allSettled(pendingObsPromises.splice(0, pendingObsPromises.length));
      const urlBeforeShot = page.url();
      captureStarted = true;
      let domSummary = { title: '', headings: [], horizontal_overflow: false, overflow_px: 0, body_text_sample: '', body_text_truncated: false, selector_counts: {}, text_matches: {} };
      try { domSummary = await extractDomSummary(page, cfg.dom_selectors || [], cfg.dom_text_checks || []); } catch (_) {}

      const foldPath = path.join(cfg.out_dir, `step_${String(i + 1).padStart(2, '0')}_${vpLabel}_fold.png`);
      const shots = [];
      if (!stepError) {
        writeOutput(foldPath, await page.screenshot({ fullPage: false, type: 'png' }));
        shots.push({ kind: 'fold', viewport: vpLabel, path: foldPath });
      }
      const finalUrl = page.url();
      if (finalUrl !== urlBeforeShot) navigatedDuringCapture = true;

      page.off('console', onConsole);
      page.off('pageerror', onPageError);
      if (typeof page.off === 'function') {
        page.off('framenavigated', onFrameNav);
        page.off('request', onStepRequest);
      }

      let authRedirected = false;
      let unexpectedRedirect = false;
      const urlHasQueryOrFrag = (rawU) => {
        const s = String(rawU || '');
        if (!s) return false;
        if (s.includes('?') || s.includes('#') || s.includes(';')) return true;
        try {
          const parsedU = new URL(s);
          return Boolean((parsedU.search && parsedU.search !== '') || (parsedU.hash && parsedU.hash !== ''));
        } catch (_) {
          return false;
        }
      };
      const stepUrlHasBypass = Boolean(st.allow_query)
        || urlHasQueryOrFrag(finalUrl)
        || (st.action === 'goto' && urlHasQueryOrFrag(requestedUrl))
        || stepNavUrls.some(urlHasQueryOrFrag);
      if (st.action === 'goto' || st.action === 'reload') {
        pageQueryBypass = stepUrlHasBypass;
      } else if (stepUrlHasBypass) {
        pageQueryBypass = true;
      }
      const queryBypass = pageQueryBypass;

      let curRoute = '';
      let validBaseOrigin = false;
      try {
        const finParsed = new URL(finalUrl);
        if (
          (finParsed.protocol === 'http:' || finParsed.protocol === 'https:') &&
          finParsed.origin === baseOrigin
        ) {
          validBaseOrigin = true;
          curRoute = finParsed.pathname.replace(/\/+$/, '') || '/';
        }
      } catch (_) {}
      if (!validBaseOrigin) {
        unexpectedRedirect = true;
      }

      if (st.action === 'goto') {
        try {
          const reqU = new URL(st.url);
          const finU = new URL(finalUrl);
          const reqP = reqU.pathname.replace(/\/+$/, '') || '/';
          const finP = finU.pathname.replace(/\/+$/, '') || '/';
          const reqIsAuth = cfg.auth_path_patterns.some((p) => reqP.toLowerCase().startsWith(p.toLowerCase()));
          const finIsAuth = cfg.auth_path_patterns.some((p) => finP.toLowerCase().startsWith(p.toLowerCase()));
          if (!reqIsAuth && finIsAuth) authRedirected = true;
          if (!st.allow_query && queryBypass) {
            unexpectedRedirect = true;
          }
          if (reqU.origin !== finU.origin || reqP !== finP) {
            if (!authRedirected) unexpectedRedirect = true;
          }
        } catch (_) {
          unexpectedRedirect = true;
        }
      } else if (validBaseOrigin && st.route && String(st.route).trim()) {
        const declRoute = String(st.route).trim().split('?')[0].split('#')[0].replace(/\/+$/, '') || '/';
        if (declRoute !== curRoute) {
          unexpectedRedirect = true;
        }
      }

      const allowDenied = Boolean(st.expect_denied);
      const httpOk = allowDenied
        ? (statusCode === 401 || statusCode === 403 || (st.action !== 'goto' && stepSawDenied))
        : (statusCode >= 200 && statusCode < 400);
      const stepOk = !stepError && httpOk && !authRedirected && !unexpectedRedirect && !navigatedDuringCapture && pageErrors.length === 0 && consoleErrors.length <= cfg.max_console_errors;

      stepResults.push({
        index: i + 1,
        action: st.action,
        route: curRoute,
        viewport: vpLabel,
        requested_url: requestedUrl,
        final_url: finalUrl,
        status_code: statusCode,
        auth_redirected: authRedirected,
        unexpected_redirect: unexpectedRedirect,
        navigated_during_capture: navigatedDuringCapture,
        query_bypass: queryBypass,
        step_error: stepError,
        console_errors: consoleErrors,
        page_errors: pageErrors,
        dom: {
          title: domSummary.title,
          headings: domSummary.headings,
          horizontal_overflow: domSummary.horizontal_overflow,
          overflow_px: domSummary.overflow_px,
          body_text_sample: domSummary.body_text_sample,
          body_text_truncated: Boolean(domSummary.body_text_truncated),
        },
        selector_counts: domSummary.selector_counts,
        text_matches: domSummary.text_matches || {},
        screenshots: shots,
        ok: stepOk,
      });
    }

    await context.close().catch(() => {});
  } finally {
    await shutdown();
  }

  process.stdout.write(JSON.stringify({
    steps: stepResults,
    observations,
    deployment: deploymentMeta,
  }));
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + '\n');
  process.exit(1);
});
"""
)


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


# harness: commands-about record
def capture_walkthrough_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    base_url: str = "",
    steps_spec: Sequence[Mapping[str, Any]] = (),
    routes_list: Sequence[str] = (),
    observations_spec: Sequence[Mapping[str, Any]] = (),
    assertions_spec: Sequence[Mapping[str, Any]] = (),
    work_id: str = "",
    contract_gen: int = 0,
    environment: str = "local",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    effective_role: str = "",
    version_url: str = "",
    viewport: str = "1440x900",
    storage_state: str = "",
    raw_paths: Sequence[str] = (),
    repo_filter: str = "",
    wait_ms: int | None = None,
    headed: bool = False,
    timeout_s: int = 30,
    author_provider: str = "",
    trusted_playwright: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Run a trusted isolated host Chrome live walkthrough with deployment binding and typed assertions.

    The addresses are those of the environment by the name given (`policy_at`).
    """
    ws = workspace.resolve()
    environment, policy = policy_at(ws, environment)
    eff_base_url = validate_http_url(
        base_url.strip() or policy.base_url, field="base_url"
    ).rstrip("/")
    eff_version_url = (
        validate_http_url(
            version_url.strip() or policy.version_url, field="version_url"
        )
        if (version_url.strip() or policy.version_url)
        else ""
    )
    allowed_origins = [
        _origin_of(validate_http_url(origin, field="allowed_origin"))
        for origin in policy.allowed_origins
    ]

    if eff_version_url and _origin_of(eff_version_url) not in {
        _origin_of(eff_base_url),
        *allowed_origins,
    }:
        raise HarnessError(
            "deployment_probe_failed",
            detail={"reason": "blocked", "setting": "ui.allowed_origins"},
        )
    for field, revision in (
        ("frontend", expected_frontend_sha),
        ("backend", expected_backend_sha),
    ):
        if revision and not receipts.valid_revision(revision):
            raise HarnessError("invalid_deployment_revision", detail={"field": field})
    author_provider = receipts.walkthrough_author(actor, author_provider)

    vp_w, vp_h = parse_viewport(viewport or "1440x900")
    eff_storage = storage_state.strip() or policy.storage_state
    if eff_storage:
        sp = Path(eff_storage).expanduser()
        if not sp.is_absolute():
            sp = ws / sp
        if sp.is_symlink() or not sp.is_file():
            raise HarnessError("storage_state_not_found", detail={"path": str(sp)})
        eff_storage = str(sp.resolve())

    # Build bounded validated steps.
    prepared_steps: list[dict[str, Any]] = []
    if steps_spec:
        for raw_st in steps_spec:
            action = str(raw_st.get("action", "goto")).strip().lower()
            if action not in _VALID_WALKTHROUGH_ACTIONS:
                raise HarnessError(
                    "invalid_walkthrough_step", detail={"action": action}
                )
            st_out: dict[str, Any] = {"action": action}
            if action == "goto":
                raw_r = str(raw_st.get("route", "")).strip()
                allow_q = bool(raw_st.get("allow_query", False))
                if not allow_q and any(ch in raw_r for ch in ("?", "#", ";")):
                    raise HarnessError(
                        "query_param_not_allowed_on_default_route",
                        detail={"route": raw_r},
                    )
                norm_r = normalize_route(raw_r)
                req_path = raw_r if allow_q else norm_r
                if not req_path.startswith("/"):
                    req_path = "/" + req_path
                st_out["route"] = norm_r
                st_out["url"] = f"{eff_base_url}{req_path}"
                st_out["allow_query"] = allow_q
            else:
                if raw_st.get("route"):
                    st_out["route"] = normalize_route(str(raw_st["route"]))
                if raw_st.get("selector"):
                    st_out["selector"] = str(raw_st["selector"]).strip()
                if action in ("fill", "select") and raw_st.get("value") is not None:
                    st_out["value"] = str(raw_st["value"])
            if action in ("click", "fill", "select") and not st_out.get("selector"):
                raise HarnessError(
                    "invalid_walkthrough_step",
                    detail={"action": action, "field": "selector"},
                )
            if raw_st.get("expect_denied"):
                st_out["expect_denied"] = True
            prepared_steps.append(st_out)
    else:
        for raw_r in routes_list:
            if any(ch in raw_r for ch in ("?", "#", ";")):
                raise HarnessError(
                    "query_param_not_allowed_on_default_route",
                    detail={"route": raw_r},
                )
            norm_r = normalize_route(raw_r)
            prepared_steps.append(
                {
                    "action": "goto",
                    "route": norm_r,
                    "url": f"{eff_base_url}{norm_r}",
                    "allow_query": False,
                }
            )
    if not prepared_steps:
        raise HarnessError(
            "no_walkthrough_steps",
            detail={
                "hint": "Provide --routes or --flow with at least 1 walkthrough step."
            },
        )
    if len(prepared_steps) > _MAX_WALKTHROUGH_STEPS:
        raise HarnessError(
            "walkthrough_step_limit_exceeded",
            detail={"count": len(prepared_steps), "max": _MAX_WALKTHROUGH_STEPS},
        )

    # Canonicalize work_id (resolving Colophon keys like `DEMO-77` -> canonical `work_items.id`),
    # bind active contract generation, and merge required contract invariants into walkthrough assertions!
    eff_work_id = work_id.strip()
    eff_contract_gen = int(contract_gen)
    contract_spec_for_wt: dict[str, Any] | None = None
    if eff_work_id:
        from harness_core import work as work_mod

        contract_spec_for_wt = work_mod.get_contract_spec(
            config, ws, actor, work_id=eff_work_id
        )
        eff_work_id = str(contract_spec_for_wt["item"]["id"])
        active_gen = int(contract_spec_for_wt["generation"])
        if eff_contract_gen and eff_contract_gen != active_gen:
            raise HarnessError(
                "work_contract_changed", detail={"generation": active_gen}
            )
        eff_contract_gen = active_gen
    elif eff_contract_gen:
        raise HarnessError("work_item_not_found")

    # Always evaluate contract invariants FIRST from the immutable contract (bound by canonical
    # `contract_invariant_digest`). Flow or policy assertions that reuse a contract invariant's ID
    # are REJECTED loudly so an author can never shadow a contract invariant with a trivial check!
    eff_assertions: list[dict[str, Any]] = []
    contract_inv_ids: set[str] = set()
    if contract_spec_for_wt is not None:
        for inv in cast(
            list[dict[str, Any]], contract_spec_for_wt.get("invariants", [])
        ):
            inv_id = str(inv.get("id", "")).strip().upper()
            inv_spec = dict(cast(Mapping[str, Any], inv.get("spec") or {}))
            inv_kind = str(inv.get("kind", "")).strip().lower()
            inv_unit = str(inv.get("unit", "")).strip()
            inv_route = str(inv.get("route", "")).strip()
            inv_obs = str(inv.get("observation_key", "")).strip()
            inv_dig = receipts.invariant_spec_digest(
                kind=inv_kind,
                unit=inv_unit,
                route=inv_route,
                observation_key=inv_obs,
                spec=inv_spec,
            )
            merged_inv: dict[str, Any] = dict(inv_spec)
            merged_inv["id"] = inv_id or str(inv.get("id", ""))
            merged_inv["kind"] = inv_kind
            merged_inv["label"] = str(inv.get("label") or merged_inv["id"])
            merged_inv["contract_invariant_digest"] = inv_dig
            if inv_unit:
                merged_inv["unit"] = inv_unit
            if inv_route:
                merged_inv["route"] = inv_route
            if inv_obs and not merged_inv.get("observation"):
                merged_inv["observation"] = inv_obs
            if inv_id:
                contract_inv_ids.add(inv_id)
            eff_assertions.append(merged_inv)

    for source_label, extra_list in (
        ("policy", [dict(a) for a in policy.assertions]),
        ("flow", [dict(a) for a in assertions_spec]),
    ):
        for a_dict in extra_list:
            aid = str(a_dict.get("id", "")).strip().upper()
            if aid and aid in contract_inv_ids:
                raise HarnessError(
                    "contract_invariant_id_collision",
                    detail={
                        "id": aid,
                        "source": source_label,
                        "hint": "Flow/policy assertions cannot reuse a contract invariant ID; contract invariants are evaluated automatically from the contract.",
                    },
                )
            # Strip any caller-forged digest on non-contract assertions.
            a_dict.pop("contract_invariant_digest", None)
            eff_assertions.append(a_dict)

    has_reload = any(step["action"] == "reload" for step in prepared_steps)
    for index, assertion in enumerate(eff_assertions, start=1):
        kind = str(assertion.get("kind", "")).strip().lower()
        if _assertion_input_error(assertion, kind, has_reload):
            raise HarnessError(
                "invalid_walkthrough_assertion", detail={"index": index, "kind": kind}
            )
    for index, observation in enumerate(observations_spec, start=1):
        if (
            not str(observation.get("name") or "").strip()
            or not str(
                observation.get("api_match") or observation.get("url_contains") or ""
            ).strip()
            or not isinstance(observation.get("fields", {}), Mapping)
        ):
            raise HarnessError(
                "invalid_walkthrough_observation", detail={"index": index}
            )

    dom_selectors = sorted(
        {
            str(a["selector"]).strip()
            for a in eff_assertions
            if a.get("selector") and str(a["selector"]).strip()
        }
    )
    dom_text_checks = sorted(
        {
            str(a["text"]).strip()
            for a in eff_assertions
            if a.get("text") and str(a["text"]).strip()
        }
    )

    # The close of an item looks only at walkthroughs of the repositories it touches.
    about = list(raw_paths)
    if contract_spec_for_wt and not about:
        about = cast(list[str], contract_spec_for_wt["item"]["files"])
    target_repo, repo_key = _resolve_repo_for_capture(
        ws, repo_filter, among=receipts.files_by_repository(ws, about).keys() - {""}
    )
    fp_targets = list(raw_paths)
    if not fp_targets:
        _, _, live_trees = receipts.workspace_live_repo_trees(target_repo)
        live_sha = live_trees.get(receipts.canonical_repo_key(target_repo, target_repo))
        if not live_sha and (target_repo / ".git").exists():
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": repo_key, "reason": "live_tree_unavailable"},
            )
        fp = receipts.compute_tree_fingerprint(ws, [])
        if live_sha:
            fp = receipts.TreeFingerprint(
                repo=repo_key,
                tree_sha=live_sha,
                targets_hash=fp.targets_hash,
                files_digest=fp.files_digest,
                policy_hash=fp.policy_hash,
                repo_trees={repo_key: live_sha},
            )
    else:
        fp = receipts.compute_tree_fingerprint(ws, fp_targets)
        repo_tree = fp.repo_trees.get(repo_key)
        if not repo_tree and (target_repo / ".git").exists():
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": repo_key, "reason": "live_tree_unavailable"},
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

    capture_wait, capture_timeout = _capture_timing(policy, wait_ms, timeout_s)
    runtime = probe_browser_runtime(ws, trusted_only=trusted_playwright)
    if not runtime["ready"]:
        raise HarnessError(
            "browser_runtime_unavailable",
            detail={"reason": runtime["reason"]},
        )

    no_sandbox = os.environ.get("HARNESS_CHROME_NO_SANDBOX", "").strip() == "1"
    certified_eligible = (not no_sandbox) and bool(runtime.get("playwright_trusted"))

    ts = int(time.time()) if now is None else now
    wid_seed = f"wt:{fp.repo}:{fp.tree_sha}:{eff_work_id}:{eff_contract_gen}:{ts}:{secrets.token_hex(4)}"
    walkthrough_id = "wt-" + hashlib.sha256(wid_seed.encode("utf-8")).hexdigest()[:16]
    out_dir = receipts.walkthrough_proof_dir(config, ws) / walkthrough_id
    files.ensure_private_dir(out_dir, base=config.state)
    with fs.SafeDir.open(out_dir, root=config.state) as area:
        output_info = os.fstat(area.fd)

    unique_routes = sorted({str(s["route"]) for s in prepared_steps if s.get("route")})

    # Pre-persist `started` receipt BEFORE launching Chrome!
    receipts.save_walkthrough_receipt(
        config,
        ws,
        actor,
        fingerprint=fp,
        base_url=eff_base_url,
        routes=unique_routes,
        work_id=eff_work_id,
        contract_gen=eff_contract_gen,
        environment=environment,
        version_url=eff_version_url,
        effective_role=effective_role,
        certified_eligible=certified_eligible,
        author_provider=author_provider or actor.provider,
        walkthrough_id=walkthrough_id,
        now=ts,
    )

    pid_file = str(out_dir / ".browser.pid")
    runner_cfg = {
        "playwright_module": runtime["playwright_module"],
        "chrome_executable": runtime["chrome_executable"],
        "headed": bool(headed),
        "no_sandbox": no_sandbox,
        "pid_file": pid_file,
        "viewport": {"width": vp_w, "height": vp_h},
        "storage_state": eff_storage,
        "base_url": eff_base_url,
        "allowed_origins": allowed_origins,
        "version_url": eff_version_url,
        "frontend_sha_field": policy.frontend_sha_field,
        "backend_sha_field": policy.backend_sha_field,
        "deployment_id_field": policy.deployment_id_field,
        "max_response_bytes": _MAX_OBSERVATION_RESPONSE_BYTES,
        "observation_specs": [dict(o) for o in observations_spec],
        "dom_selectors": dom_selectors,
        "dom_text_checks": dom_text_checks,
        "wait_ms": capture_wait,
        "timeout_ms": capture_timeout,
        "max_console_errors": policy.max_console_errors,
        "auth_path_patterns": list(policy.auth_path_patterns),
        "out_dir": str(out_dir),
        "dev": str(output_info.st_dev),
        "ino": str(output_info.st_ino),
        "steps": prepared_steps,
    }

    def _fail_and_cleanup(code: str, detail: dict[str, Any]) -> NoReturn:
        try:
            receipts.finalize_walkthrough_receipt(
                config,
                ws,
                walkthrough_id=walkthrough_id,
                steps=[],
                observations=[],
                assertions=[],
                ok=False,
                now=ts,
            )
        except HarnessError:
            pass
        fs.owned_tree(out_dir, root=config.state, expected=output_info)
        raise HarnessError(code, detail=detail)

    total_timeout = max(25, len(prepared_steps) * int(timeout_s) + 20)
    try:
        returncode, stdout, stderr = _run_capture(
            config,
            runtime["node"],
            _WALKTHROUGH_RUNNER_JS,
            runner_cfg,
            out_dir,
            output_info,
            total_timeout,
        )
    except subprocess.TimeoutExpired:
        _fail_and_cleanup("walkthrough_timeout", {"timeout_s": total_timeout})

    if returncode != 0:
        _fail_and_cleanup(
            "walkthrough_runner_failed",
            {"returncode": returncode, "stderr": (stderr or "").strip()[:400]},
        )

    try:
        parsed = cast(dict[str, Any], json.loads(stdout))
    except ValueError:
        _fail_and_cleanup(
            "walkthrough_runner_bad_output", {"stdout": (stdout or "")[:300]}
        )

    raw_steps = cast(list[dict[str, Any]], parsed.get("steps", []))
    raw_obs = cast(list[dict[str, Any]], parsed.get("observations", []))
    dep_meta = cast(dict[str, Any], parsed.get("deployment") or {})
    obs_fe_sha = str(dep_meta.get("deployed_frontend_sha") or "").strip()
    obs_be_sha = str(dep_meta.get("deployed_backend_sha") or "").strip()
    obs_dep_id = str(dep_meta.get("deployment_id") or "").strip()

    # Hash and validate every saved step screenshot via RFC-2083 PNG checks.
    verified_steps: list[dict[str, Any]] = []
    for st_res in raw_steps:
        verified_shots: list[dict[str, Any]] = []
        shot_bad = False
        for shot in cast(list[dict[str, Any]], st_res.get("screenshots", [])):
            sp = Path(str(shot.get("path", "")))
            if not sp.is_file() or sp.is_symlink():
                shot_bad = True
                continue
            try:
                digest, size_b, w, h = _output_image(config, out_dir, output_info, sp)
            except HarnessError:
                shot_bad = True
                continue
            verified_shots.append(
                {
                    "kind": str(shot.get("kind", "fold")),
                    "viewport": str(shot.get("viewport", "")),
                    "path": str(sp.resolve()),
                    "sha256": digest,
                    "bytes": size_b,
                    "width": w,
                    "height": h,
                }
            )
        st_copy = dict(st_res)
        st_copy["screenshots"] = verified_shots
        if shot_bad or not verified_shots:
            st_copy["ok"] = False
        verified_steps.append(st_copy)

    assertion_results = evaluate_typed_assertions(
        eff_assertions,
        steps=verified_steps,
        observations=raw_obs,
        base_url=eff_base_url,
    )

    # Deployment identity verification: mismatched or unbound revision on non-local target FAILS loudly!
    deployment_errors: list[str] = []
    if dep_meta.get("probe_error") == "blocked":
        deployment_errors.append(
            "deployment_probe_failed: blocked. Use the app origin for the version URL "
            f"or list the trusted API origin in {policy.addresses}.allowed_origins."
        )
    elif dep_meta.get("probe_error"):
        deployment_errors.append(f"deployment_probe_failed: {dep_meta['probe_error']}")
    if expected_frontend_sha:
        if not receipts.sha_matches(obs_fe_sha, expected_frontend_sha.strip()):
            deployment_errors.append(
                f"Deployed frontend revision mismatch: expected {expected_frontend_sha.strip()}, observed {obs_fe_sha or '(unbound)'}."
            )
    if expected_backend_sha:
        if not receipts.sha_matches(obs_be_sha, expected_backend_sha.strip()):
            deployment_errors.append(
                f"Deployed backend revision mismatch: expected {expected_backend_sha.strip()}, observed {obs_be_sha or '(unbound)'}."
            )
    if expected_deployment_id.strip():
        if not obs_dep_id or obs_dep_id != expected_deployment_id.strip():
            deployment_errors.append(
                f"Deployment ID mismatch: expected {expected_deployment_id.strip()}, observed {obs_dep_id or '(unbound)'}."
            )
    if deployment_errors:
        assertion_results.append(
            {
                "id": "DEPLOY-BINDING",
                "kind": "deployment_binding",
                "label": "Live deployment revision binding",
                "unit": "sha",
                "ok": False,
                "observed": {
                    "deployed_frontend_sha": obs_fe_sha,
                    "deployed_backend_sha": obs_be_sha,
                    "deployment_id": obs_dep_id,
                },
                "reason": "; ".join(deployment_errors),
            }
        )

    all_steps_ok = bool(verified_steps) and all(bool(s["ok"]) for s in verified_steps)
    all_assertions_ok = all(bool(a["ok"]) for a in assertion_results)
    overall_ok = all_steps_ok and all_assertions_ok and not deployment_errors

    final_rec = receipts.finalize_walkthrough_receipt(
        config,
        ws,
        walkthrough_id=walkthrough_id,
        steps=verified_steps,
        observations=raw_obs,
        assertions=assertion_results,
        ok=overall_ok,
        deployed_frontend_sha=obs_fe_sha,
        deployed_backend_sha=obs_be_sha,
        deployment_id=obs_dep_id,
        certified_eligible=certified_eligible,
        now=ts,
    )
    # Phase 4.3: Automatically record walkthrough proof attempts (both pass AND fail!) for matching
    # `walkthrough` / `api_calc` criteria on the bound active contract so a newer failed walkthrough
    # immediately invalidates earlier passes, while passing runs only prove criteria whose declared
    # `invariant_id` / `route` requirements actually passed.
    auto_proof_attempts: list[dict[str, Any]] = []
    auto_proof_warnings: list[str] = []
    if eff_work_id and eff_contract_gen > 0:
        from harness_core import work as work_mod

        try:
            spec = work_mod.get_contract_spec(config, ws, actor, work_id=eff_work_id)
            if int(spec.get("generation", 0) or 0) == eff_contract_gen:
                contract_invs_by_id = {
                    str(i.get("id", "")).strip().upper(): i
                    for i in cast(list[dict[str, Any]], spec.get("invariants", []))
                    if str(i.get("id", "")).strip()
                }
                wt_codes: list[str] = []
                for c in cast(list[dict[str, Any]], spec.get("criteria", [])):
                    pclass = str(c.get("proof_class", ""))
                    if pclass not in ("walkthrough", "api_calc"):
                        continue
                    if not overall_ok:
                        wt_codes.append(str(c["code"]))
                        continue
                    sat_ok, _ = work_mod.walkthrough_satisfies_criterion(
                        final_rec, c, contract_invs_by_id
                    )
                    if sat_ok:
                        wt_codes.append(str(c["code"]))
                if wt_codes and ((not overall_ok) or certified_eligible):
                    att = work_mod.record_proof_attempt(
                        config,
                        ws,
                        actor,
                        work_id=eff_work_id,
                        criterion_codes=wt_codes,
                        evidence_kind="walkthrough",
                        evidence_ref=walkthrough_id,
                        ok=overall_ok,
                        note="auto-attached by harness ui walkthrough",
                        allow_cross_thread=True,
                        now=ts,
                    )
                    auto_proof_attempts.append(att)
        except HarnessError as exc:
            auto_proof_warnings.append(f"auto_proof_attempt skipped: {exc.code}")

    telemetry.record(
        config,
        ws,
        actor,
        "ui_walkthrough_capture",
        ok=overall_ok,
        count=len(verified_steps),
        meta={
            "walkthrough_id": walkthrough_id,
            "environment": environment,
            "assertions": len(assertion_results),
            "failed_assertions": sum(1 for a in assertion_results if not a["ok"]),
            "certified_eligible": certified_eligible,
        },
        now=ts,
    )
    return {
        "ok": overall_ok,
        "walkthrough_id": walkthrough_id,
        "artifact_dir": str(out_dir),
        "deployment_errors": deployment_errors,
        "receipt": final_rec,
        "auto_proof_attempts": auto_proof_attempts,
        "auto_proof_warnings": auto_proof_warnings,
    }


def evaluate_walkthrough_gate(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_key: str,
    tree_sha: str,
    work_id: str = "",
    contract_gen: int | None = None,
    require_walkthrough: bool = False,
    require_evaluator: bool = False,
    require_deployed: Collection[str] = (),
    deployed_with_another: Collection[str] = (),
    tree_commits: Mapping[str, str] | None = None,
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    now: int | None = None,
    _policy: UiPolicy | None = None,
    _verdicts: Mapping[tuple[str, str], receipts.TreeVerdict] | None = None,
) -> dict[str, Any]:
    """Evaluate deployment-bound walkthrough proof compliance for `land` and `work`.

    A required walkthrough and a required deployment are two requirements.
    `tree_commits` is the commit that names the tree, by repository. A walkthrough is
    refused for not showing one of them running only for the repositories in
    `require_deployed`. Where the gate accepts one, `deployment` in the answer says as a
    fact whether it shows them all (`receipts.deployment_shown`), beside those that are
    `deployed_with_another`: a submodule runs with the commit that names its own.

    `_verdicts` is the `tree_verdicts` answer of a caller that already read this tree, and
    `_policy` the settings it judges by, with the addresses of the environment asked for.
    """
    ws = workspace.resolve()
    policy = _policy or policy_at(ws, expected_environment.strip())[1]
    eff_eval = bool(require_evaluator or policy.require_evaluator)
    eff_req = bool(require_walkthrough or policy.require_walkthrough or eff_eval)
    if eff_req and not tree_sha.strip():
        return {
            "required": True,
            "ok": False,
            "walkthrough_receipt": None,
            "deployment": {},
            "reasons": [
                f"Could not resolve candidate git tree SHA for {repo_key or ws.name} to validate walkthrough proof."
            ],
            "warnings": [],
        }
    latest_any = (
        receipts.latest_walkthrough_receipt(
            config,
            ws,
            repo=repo_key,
            tree_sha=tree_sha,
            work_id=work_id,
            contract_gen=contract_gen,
        )
        if tree_sha.strip()
        else None
    )
    latest_has_auth_pass = receipts.is_authenticated_capture_pass(
        config, ws, latest_any
    )
    sticky_rej = (
        receipts.standing_rejection(
            config,
            ws,
            kind="evaluate",
            repo=repo_key,
            tree_sha=tree_sha,
            capture=latest_any,
            holds=latest_has_auth_pass,
            work_id=work_id,
            _verdicts=_verdicts,
        )
        if repo_key and tree_sha
        else None
    )
    explicitly_rejected = bool(
        (latest_any is not None and latest_any.get("review_verdict") == "fail")
        or sticky_rej is not None
    )
    if not eff_req and not explicitly_rejected:
        return {
            "required": False,
            "ok": True,
            "walkthrough_receipt": latest_any,
            "deployment": {},
            "reasons": [],
            "warnings": [],
        }
    valid, reasons = receipts.lookup_fresh_walkthrough_receipt(
        config,
        ws,
        repo=repo_key,
        tree_sha=tree_sha,
        work_id=work_id,
        contract_gen=contract_gen,
        tree_commits=tree_commits,
        require_deployed=require_deployed,
        policy_base_url=policy.base_url,
        policy_version_url=policy.version_url,
        frontend_repo=policy.frontend_repo,
        backend_repo=policy.backend_repo,
        addresses=policy.addresses,
        expected_environment=expected_environment,
        expected_frontend_sha=expected_frontend_sha,
        expected_backend_sha=expected_backend_sha,
        expected_deployment_id=expected_deployment_id,
        require_assertions=True,
        require_certified_sandbox=True,
        require_evaluator=eff_eval,
        now=now,
        _verdicts=_verdicts,
    )
    # An item with no walkthrough of its own is still told which rejection blocks it.
    if sticky_rej is not None and not any(sticky_rej.rejected_id in r for r in reasons):
        reasons = [f"Earlier {sticky_rej.reason()}", *reasons]
    blocking = (eff_req and valid is None) or explicitly_rejected
    deployment: dict[str, Any] = {}
    if valid is not None and tree_commits is not None:
        shown, lacking = receipts.deployment_shown(
            valid,
            tree_commits,
            policy_base_url=policy.base_url,
            policy_version_url=policy.version_url,
            frontend_repo=policy.frontend_repo,
            backend_repo=policy.backend_repo,
            addresses=policy.addresses,
            only=tree_commits.keys() - set(deployed_with_another),
        )
        deployment = {"matches": shown, "not_shown": lacking}
    return {
        "required": eff_req,
        "ok": not blocking,
        "walkthrough_receipt": valid or latest_any,
        "deployment": deployment,
        "reasons": reasons if blocking else [],
        "warnings": reasons if not blocking else [],
    }


# harness: commands-about screens
def format_walkthrough_receipt_text(
    rec: Mapping[str, Any] | None, *, repo: str = "", work_id: str = ""
) -> str:
    if rec is None:
        return (
            "Walkthrough proof: none recorded yet. Run `harness ui walkthrough --url"
            f" <url> --flow <flow.json>{_asked_with(repo=repo, work=work_id)}`."
        )
    status = "OK" if rec.get("ok") else "FAILED"
    review = str(rec.get("review_verdict", "pending"))
    if rec.get("reviewer_provider"):
        xp = "cross-provider" if rec.get("cross_provider") else "same-provider"
        review = f"{review} ({rec['reviewer_provider']}, {xp})"
    lines = [
        f"Walkthrough Receipt {rec['walkthrough_id']} [{status}] ({rec['repo']} @ {str(rec['tree_sha'])[:12]}, env={rec.get('environment', 'local')}):",
        f"  base:       {rec.get('base_url', '')}",
        f"  deployment: fe={rec.get('deployed_frontend_sha') or '(none)'} be={rec.get('deployed_backend_sha') or '(none)'} id={rec.get('deployment_id') or '(none)'}",
        f"  evaluator:  {review} | evaluator_identity_source={rec['evaluator_identity_source']} | sandbox_eligible={'yes' if rec.get('certified_eligible') else 'no'}",
        f"  manifest:   {str(rec.get('manifest_sha', ''))[:16]}",
        *_host_showed_text(rec),
    ]
    for st in cast(list[dict[str, Any]], rec.get("steps", [])):
        tag = "OK" if st.get("ok") else "FAIL"
        err = f" err={st['step_error']}" if st.get("step_error") else ""
        lines.append(
            f"  [step {st.get('index')}] {tag} {st.get('action')} {st.get('route')} (HTTP {st.get('status_code', 0)}){err}"
        )
    assertions = cast(list[dict[str, Any]], rec.get("assertions", []))
    if assertions:
        passed_n = sum(1 for a in assertions if a.get("ok"))
        lines.append(f"  Assertions ({passed_n}/{len(assertions)} passed):")
        for a in assertions:
            tag = "PASS" if a.get("ok") else "FAIL"
            reason = f" — {a['reason']}" if a.get("reason") else ""
            lines.append(
                f"    [{tag}] {a.get('id')} ({a.get('kind')}): {a.get('label')}{reason}"
            )
    return "\n".join(lines)
