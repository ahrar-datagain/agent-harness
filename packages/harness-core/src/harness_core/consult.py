"""Cross-provider architecture-grounded review & second-opinion routing (`harness consult`).

Routes code reviews, stuck-loop escalations, and high-risk diff checks to a
DIFFERENT AI provider than the author (`antigravity`, `codex`, `claudeAgent`)
while giving the reviewer full read-only codebase & architecture context:
- Zero private customer/project identifiers in harness source.
- Enforces workspace `allowed_models` and emits ready-to-invoke `delegate_task`
  target JSON (`providerInstanceId`, `model`, `options`).
- Automatically gathers workspace root path, architecture maps (`AGENTS.md`,
  `ARCHITECTURE.md`, `CLAUDE.md`, `docs/*.md`), active work-item/ticket intent,
  recent commits, downstream callers, and mapped test files (leak-screened).
- Tracks `reviewer_provider` vs `author_provider` in verification/review receipts
  and telemetry so `harness land` and `harness stats` surface cross-provider coverage.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Final, cast

from harness_core import (
    catalog,
    change_shown,
    leak,
    paths,
    processes,
    radar,
    readings,
    receipts,
    t3_runs,
    telemetry,
    ui_proof,
    verify,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline

AUTHOR_LOOKUP_SECONDS: Final = 15

DEFAULT_HIGH_RISK_PATHS: Final[tuple[str, ...]] = (
    "alembic/",
    "migrations/",
    "auth",
    "rls",
    "security",
    "payments",
    "billing",
    "permissions",
    "rbac",
    "crypto",
    "secrets",
)

_PROVIDER_ALIASES: Final[dict[str, str]] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini": "antigravity",
    "codex": "codex",
    "openai": "codex",
    "claude": "claudeAgent",
    "claudeagent": "claudeAgent",
    "claude-agent": "claudeAgent",
    "claude_agent": "claudeAgent",
    "claude-code": "claudeAgent",
    "anthropic": "claudeAgent",
}

# Preferred opposite-provider order per author provider when no explicit preference is given.
_OPPOSITE_PREFERENCE: Final[dict[str, tuple[str, ...]]] = {
    "antigravity": ("codex", "claudeAgent"),
    "codex": ("claudeAgent", "antigravity"),
    "claudeAgent": ("codex", "antigravity"),
}


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    providerInstanceId: str
    model: str = ""
    options: dict[str, Any] = field(default_factory=dict[str, Any])
    driverKind: str = ""
    exclude_paths: tuple[str, ...] = ()
    line: str = ""
    effort: str | None = None

    def delegate_target(self) -> dict[str, Any]:
        if not self.model:
            raise HarnessError("consult_target_unresolved")
        out: dict[str, Any] = {
            "providerInstanceId": self.providerInstanceId,
            "model": self.model,
        }
        if self.driverKind:
            out["driverKind"] = self.driverKind
        if self.options:
            out["options"] = dict(self.options)
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_ALLOWED_MODELS: Final[tuple[ModelSpec, ...]] = tuple(
    ModelSpec(provider, provider, line="default", effort="high")
    for provider in ("codex", "claudeAgent", "antigravity")
)


@dataclass(frozen=True)
class ReviewPolicy:
    cross_provider_review: bool
    allowed_models: tuple[ModelSpec, ...]
    high_risk_paths: tuple[str, ...]
    source: str
    root: Path | None = None


def normalize_provider(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return "unknown"
    return _PROVIDER_ALIASES.get(cleaned.lower(), cleaned)


def detect_author_provider(
    env: Mapping[str, str] | None = None,
    *,
    explicit: str = "",
) -> str:
    """Detect the current author's canonical provider (`antigravity`, `codex`, `claudeAgent`)."""
    if explicit.strip():
        return normalize_provider(explicit)
    e = os.environ if env is None else env
    if e.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
        return "antigravity"
    if e.get("CODEX_THREAD_ID", "").strip() or e.get("CODEX_SESSION_ID", "").strip():
        return "codex"
    if e.get("CLAUDE_CODE_SESSION_ID", "").strip() or e.get("CLAUDECODE", "").strip():
        return "claudeAgent"
    actor = radar.current_actor(e)
    if actor.provider in ("antigravity", "codex", "claude"):
        return normalize_provider(actor.provider)
    return "unknown"


def detect_author_model(
    env: Mapping[str, str] | None = None,
    *,
    explicit: str = "",
) -> str:
    """Detect the author's active model ID from explicit flag or runtime env vars."""
    if explicit.strip():
        return explicit.strip()
    e = os.environ if env is None else env
    for key in (
        "HARNESS_AUTHOR_MODEL",
        "T3CODE_MODEL",
        "ANTIGRAVITY_MODEL",
        "CODEX_MODEL",
        "CLAUDE_MODEL",
        "ANTHROPIC_MODEL",
        "OPENAI_MODEL",
        "GEMINI_MODEL",
    ):
        val = e.get(key, "").strip()
        if val:
            return val
    return ""


def _host_author_model(thread: str) -> t3_runs.ModelAt | None:
    observation = t3_runs.model_at(thread, time.time())
    if observation is not None:
        return observation
    try:
        with subprocess.Popen(
            ["t3", "thread", "configure", thread, "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                body, _ = process.communicate(timeout=AUTHOR_LOOKUP_SECONDS)
                if process.returncode:
                    return None
            finally:
                processes.finish_group(process)
        raw: object = json.loads(body)
    except OSError, subprocess.SubprocessError, ValueError, RecursionError:
        return None
    if not isinstance(raw, dict):
        return None
    config = cast(dict[str, object], raw)
    instance, model = config.get("instanceId"), config.get("model")
    if (
        not isinstance(instance, str)
        or not isinstance(model, str)
        or not catalog.valid_selector(instance, model)
    ):
        return None
    return t3_runs.ModelAt(instance, model, "declared")


def decision_author_model(
    provider: str,
    env: Mapping[str, str] | None = None,
    *,
    explicit: str = "",
    lookup: bool = True,
) -> tuple[str, str]:
    """Resolve the current author's model and provenance only for a review decision."""
    hint = detect_author_model(env, explicit=explicit)
    unknown = ("unknown", "unknown")
    if hint:
        return unknown if hint.lower() == "unknown" else (hint, "declared")
    current = os.environ if env is None else env
    thread = current.get("T3CODE_THREAD_ID", "").strip()
    if not lookup or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_:.%\-]*", thread):
        return unknown
    if thread != os.environ.get("T3CODE_THREAD_ID", "").strip():
        return unknown
    key = (
        os.environ.get("T3CODE_HOME") or str(Path.home() / ".t3"),
        os.environ.get("T3CODE_ENVIRONMENT_ID", ""),
        thread,
    )
    reads = workspace_policy.model_reads()
    if key not in reads:
        reads[key] = _host_author_model(thread)
    observed = reads[key]
    if observed is None or normalize_provider(observed.instance) != normalize_provider(
        provider
    ):
        return unknown
    if observed.model.lower() in {"unknown", "default", "auto"}:
        return unknown
    return observed.model, observed.source


def _excluded_paths(raw: object, source: str) -> tuple[str, ...]:
    error = HarnessError(
        "workspace_policy_invalid",
        detail={
            "file": source,
            "key": "review.allowed_models.exclude_paths",
            "reason": "expected_relative_paths",
        },
    )
    if not isinstance(raw, list):
        raise error
    result: list[str] = []
    for path in cast(list[object], raw):
        if not isinstance(path, str) or not path.strip() or path != path.strip():
            raise error
        prefix = path.removesuffix("/")
        if (
            any(part in ("", ".", "..") for part in prefix.split("/"))
            or any(c in path for c in "\\:*?[]")
            or not path.isprintable()
        ):
            raise error
        result.append(prefix.casefold())
    return tuple(result)


def _parse_model_spec(raw: object, source: str, key: str) -> ModelSpec:
    if not isinstance(raw, dict):
        raise workspace_policy.invalid(source, key, "expected_table")
    entry = cast(dict[str, Any], raw)
    for name, value in entry.items():
        if name in {
            "provider",
            "providerInstanceId",
            "model",
            "driverKind",
            "line",
            "effort",
        }:
            if (
                not isinstance(value, str)
                or not value.strip()
                or not value.isprintable()
            ):
                raise workspace_policy.invalid(
                    source, f"{key}.{name}", "expected_nonempty_string"
                )
        elif name not in {"options", "exclude_paths"}:
            raise workspace_policy.invalid(source, f"{key}.{name}", "unknown_key")
    provider = (
        entry.get("provider")
        or entry.get("providerInstanceId")
        or entry.get("driverKind")
    )
    if not provider or not ("model" in entry or "line" in entry):
        raise workspace_policy.invalid(
            source, f"{key}.{'provider' if not provider else 'model'}", "missing_field"
        )
    prov = normalize_provider(provider)
    instance = entry.get("providerInstanceId", prov).strip()
    line = entry.get("line", "").strip()
    effort = entry.get("effort")
    if line:
        if "model" in entry or "options" in entry:
            raise workspace_policy.invalid(
                source, key, "line_conflicts_with_model_or_options"
            )
        if not catalog.valid_selector(instance, line, effort):
            raise workspace_policy.invalid(source, key, "invalid_selector")
    elif effort is not None:
        raise workspace_policy.invalid(source, f"{key}.effort", "requires_line")
    options = entry.get("options", {})
    if not isinstance(options, dict) or not all(
        k.strip()
        and k.isprintable()
        and (isinstance(v, bool) or (isinstance(v, str) and v.strip()))
        for k, v in cast(dict[str, object], options).items()
    ):
        raise workspace_policy.invalid(
            source, f"{key}.options", "expected_string_or_bool_map"
        )
    return ModelSpec(
        provider=prov,
        providerInstanceId=instance,
        model=entry.get("model", "").strip(),
        line=line,
        effort=effort,
        options=dict(cast(dict[str, Any], options)),
        driverKind=entry.get("driverKind", "").strip(),
        exclude_paths=_excluded_paths(entry.get("exclude_paths", []), source),
    )


def load_policy(workspace: Path) -> ReviewPolicy:
    """Resolve and validate the roster, including legacy review policy files."""
    merged, path = workspace_policy.section_with_source(workspace, "review")
    source = path.name if path else "default"

    def option(name: str) -> str:
        return workspace_policy.section_key(workspace, "review", name)

    for key in merged:
        if key not in {"cross_provider_review", "allowed_models", "high_risk_paths"}:
            raise workspace_policy.invalid(source, option(key), "unknown_key")
    cross = merged.get("cross_provider_review", True)
    if type(cross) is not bool:
        raise workspace_policy.invalid(
            source, option("cross_provider_review"), "expected_bool"
        )
    allowed = DEFAULT_ALLOWED_MODELS
    if "allowed_models" in merged:
        models_key = option("allowed_models")
        raw = merged["allowed_models"]
        if not isinstance(raw, list) or not raw:
            raise workspace_policy.invalid(source, models_key, "expected_nonempty_list")
        allowed = tuple(
            _parse_model_spec(value, source, f"{models_key}.{i}")
            for i, value in enumerate(cast(list[object], raw))
        )
        identities = {(m.providerInstanceId, m.model, m.line.lower()) for m in allowed}
        if len(identities) != len(allowed):
            raise workspace_policy.invalid(source, models_key, "duplicate_target")
    hr = DEFAULT_HIGH_RISK_PATHS
    if "high_risk_paths" in merged:
        paths_list = merged["high_risk_paths"]
        if (
            not isinstance(paths_list, list)
            or not paths_list
            or not all(
                isinstance(item, str) and item.strip()
                for item in cast(list[object], paths_list)
            )
        ):
            raise workspace_policy.invalid(
                source, option("high_risk_paths"), "expected_nonempty_paths"
            )
        hr = tuple(item.strip() for item in cast(list[str], paths_list))
    return ReviewPolicy(cross, allowed, hr, source, path.parent if path else None)


def match_high_risk_paths(
    paths_list: Sequence[str],
    policy: ReviewPolicy | None = None,
) -> list[str]:
    """Return paths matching any configured high-risk segment or substring."""
    patterns = policy.high_risk_paths if policy is not None else DEFAULT_HIGH_RISK_PATHS
    matched: list[str] = []
    for rel in sorted(set(paths_list)):
        low = rel.lower().replace("\\", "/")
        segments = [seg for seg in low.split("/") if seg]
        for pat in patterns:
            p = pat.lower().strip()
            if not p:
                continue
            if "/" in p:
                if p in low:
                    matched.append(rel)
                    break
            elif any(p in seg for seg in segments):
                matched.append(rel)
                break
    return matched


class ReviewerUnavailable(HarnessError):
    """Keep projected catalog guidance separate from the value-free error."""

    def __init__(
        self, code: str, hint: str, *, exclusions: Mapping[str, str] | None = None
    ):
        super().__init__(code, detail=exclusions)
        self.hint = hint


def _resolve_line(
    spec: ModelSpec, snapshot: catalog.Catalog
) -> tuple[ModelSpec | None, catalog.Report]:
    result = snapshot.resolve(spec.providerInstanceId, spec.line, spec.effort)
    if not result["ok"]:
        return None, result
    driver = snapshot.instances[spec.providerInstanceId]
    assert driver is not None
    host = normalize_provider(driver)
    if (spec.driverKind and spec.driverKind != driver) or (
        spec.provider != host and spec.provider != spec.providerInstanceId
    ):
        return None, {
            "code": "provider_mismatch",
            "hint": "Check the configured instance and driver.",
        }
    target = result.pop("target")
    return replace(
        spec, provider=host, model=target["model"], options=target.get("options", {})
    ), result


def paths_allowed(
    workspace: Path, policy: ReviewPolicy, target_paths: Sequence[str]
) -> Callable[[ModelSpec], bool]:
    """Whether the policy lets a model read these paths."""
    # Match both the caller's coordinate system and the owning container's.
    # A directory target also covers files explicitly excluded below it.
    covered: set[str] = set()
    selected: set[str] = set()
    if any(m.exclude_paths for m in policy.allowed_models):
        canonical = radar.canonical_workspace(workspace)
        prefix = PurePosixPath()
        if policy.root is not None and canonical.is_relative_to(policy.root):
            prefix = PurePosixPath(
                canonical.relative_to(policy.root).as_posix().casefold()
            )
        for raw in target_paths:
            path = PurePosixPath(raw.replace("\\", "/").casefold())
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise HarnessError("consult_invalid_target_path")
            for candidate in {path, prefix / path}:
                selected.add(str(candidate))
                covered.update(str(parent) for parent in candidate.parents)

    def path_allowed(model: ModelSpec) -> bool:
        for excluded in model.exclude_paths:
            if (
                excluded in selected
                or excluded in covered
                or any(
                    str(parent) in selected
                    for parent in PurePosixPath(excluded).parents
                )
            ):
                return False
        return True

    return path_allowed


def pick_reviewer_target(
    workspace: Path,
    *,
    author_provider: str = "",
    author_model: str = "",
    prefer_provider: str = "",
    env: Mapping[str, str] | None = None,
    excluded_families: frozenset[str] = frozenset(),
    target_paths: Sequence[str] = (),
    lookup_author: bool = True,
    exclusions_suffice: bool = False,
    author_families: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Pick a concrete opposite-provider `delegate_task` target honoring the workspace allowlist.

    `exclusions_suffice` says that the excluded families are the whole requirement of
    independence, as they are for an item's producers: a reviewer outside them is
    eligible whatever the caller's own family is, known or not. One of another family
    than the caller's is still preferred. Without it, a caller whose family cannot be
    shown to differ from every candidate's gets no target.

    `author_families` are the families the author can be of, where the caller knows them
    better than the author's host and model say.
    """
    policy = load_policy(workspace)
    author = detect_author_provider(env, explicit=author_provider)
    if not receipts.is_known_provider(author):
        raise HarnessError(
            "consult_unknown_author", detail={"hint": "set_author_provider"}
        )
    eff_author_model, model_source = decision_author_model(
        author, env, explicit=author_model, lookup=lookup_author
    )
    prefer = normalize_provider(prefer_provider) if prefer_provider.strip() else ""

    path_allowed = paths_allowed(workspace, policy, target_paths)

    # One snapshot per decision. Exact pins do not depend on a T3 installation.
    snapshot = None
    candidates: list[ModelSpec] = []
    seen: set[tuple[str, str]] = set()
    traces: dict[tuple[str, str], catalog.Report] = {}
    issues: list[str] = []
    requested = prefer_provider.strip()
    preferred_failed = False
    for spec in policy.allowed_models:
        allowed = path_allowed(spec)
        model = spec
        if spec.line:
            if snapshot is None:
                snapshot = catalog.Catalog()
            resolved, trace = _resolve_line(spec, snapshot)
            if resolved is None:
                if allowed:
                    issues.append(
                        f"{spec.providerInstanceId}/{spec.line} ({trace['code']}). {trace['hint']}"
                    )
                    if requested == spec.providerInstanceId:
                        preferred_failed = True
                continue
            model = resolved
            traces[model.providerInstanceId, model.model] = trace
        # A pin and a floating line can converge after an upgrade. Never let
        # a second entry bypass the first one's path or option restrictions.
        identity = (model.providerInstanceId, model.model)
        if identity in seen:
            raise ReviewerUnavailable(
                "consult_duplicate_target",
                "Two review entries resolved to the same target. Check review.allowed_models.",
            )
        seen.add(identity)
        if not allowed:
            continue
        if excluded_families:
            families = receipts.resolve_model_families(
                model.provider, model=model.model
            )
            if not families or not families.isdisjoint(excluded_families):
                continue
        candidates.append(model)
    verified_opposite = [
        m
        for m in candidates
        if receipts.is_cross_provider_pair(
            author,
            m.provider,
            author_model=eff_author_model,
            reviewer_model=m.model,
            author_families=tuple(author_families),
        )
    ]
    pool = verified_opposite if policy.cross_provider_review else candidates
    if preferred_failed and not any(m.providerInstanceId == requested for m in pool):
        raise ReviewerUnavailable("consult_target_unresolved", " ".join(issues))
    # Preserve the advisory-only result for a known host with ambiguous model
    # provenance, but never substitute an excluded or same-family reviewer.
    if not candidates or (
        policy.cross_provider_review
        and not verified_opposite
        and not exclusions_suffice
        and (
            excluded_families
            or receipts.resolve_model_families(author, model=eff_author_model)
        )
    ):
        if issues:
            raise ReviewerUnavailable("consult_no_eligible_target", " ".join(issues))
        raise HarnessError("consult_no_eligible_target")
    opposite = verified_opposite or [m for m in candidates if m.provider != author]
    chosen: ModelSpec | None = None
    same_provider_fallback = False

    if prefer and prefer != "unknown":
        # Honor explicit preference only if it is allowed and (when cross_provider_review is on) differs from author.
        pool = opposite if (policy.cross_provider_review and opposite) else candidates
        chosen = next((m for m in pool if m.providerInstanceId == requested), None)
        if chosen is None:
            chosen = next((m for m in pool if m.provider == prefer), None)

    if chosen is None and opposite:
        pref_order = _OPPOSITE_PREFERENCE.get(author, ())
        for want_prov in pref_order:
            for m in opposite:
                if m.provider == want_prov:
                    chosen = m
                    break
            if chosen is not None:
                break
        if chosen is None:
            chosen = opposite[0]

    if chosen is None:
        chosen = candidates[0]
        same_provider_fallback = chosen.provider == author

    cross_ok = receipts.is_cross_provider_pair(
        author,
        chosen.provider,
        author_model=eff_author_model,
        reviewer_model=chosen.model,
        author_families=tuple(author_families),
    )
    warning = ""
    if same_provider_fallback:
        warning = (
            f"Workspace allowlist only contains author's provider ({author}); "
            "add another provider in `.harness.toml` [[review.allowed_models]] for true cross-provider review."
        )
    elif not cross_ok:
        warning = (
            f"Selected pair ({author}/{eff_author_model or 'default'} -> {chosen.provider}/{chosen.model}) "
            "lacks verified disjoint model-family provenance (e.g., multi-model router such as Copilot "
            "default/Fusion, cross-family hosted model, or unlisted provider); treat review as advisory "
            "until verified disjoint provenance is established."
        )

    resolution = traces.get((chosen.providerInstanceId, chosen.model))
    if resolution:
        issues.extend(resolution["warnings"])
    return {
        "author_provider": author,
        "author_model": eff_author_model,
        "author_model_source": model_source,
        "reviewer_provider": chosen.provider,
        "reviewer_model": chosen.model,
        "cross_provider": cross_ok,
        "same_provider_fallback": same_provider_fallback,
        "policy_source": policy.source,
        "resolution": resolution,
        "target": chosen.delegate_target(),
        "alternates": [m.delegate_target() for m in opposite if m != chosen],
        "warning": " ".join(filter(None, [warning, *issues])),
    }


# harness: commands-about reviewer
def reviewer_suggestion(
    workspace: Path, actor: radar.Actor, targets: Sequence[str]
) -> tuple[dict[str, Any] | None, str]:
    """A missing suggestion must not block a landing. Policy errors still do."""
    try:
        pick = pick_reviewer_target(
            workspace,
            author_provider=actor.provider,
            target_paths=targets,
            lookup_author=False,
        )
        return pick, pick["warning"]
    except ReviewerUnavailable as exc:
        return None, f"No reviewer suggested. {exc.hint}"
    except HarnessError as exc:
        if exc.code == "consult_unknown_author":
            return (
                None,
                "No reviewer suggested. Run harness consult with --author-provider.",
            )
        if exc.code == "consult_no_eligible_target":
            return (
                None,
                "No eligible reviewer. Check review.allowed_models and exclude_paths.",
            )
        raise


_ARCH_MAP_NAMES: Final[tuple[str, ...]] = (
    "AGENTS.md",
    "ARCHITECTURE.md",
    "DESIGN.md",
    "CLAUDE.md",
    "README.md",
    ".harness.toml",
)

_GENERIC_STEMS: Final[frozenset[str]] = frozenset(
    {
        "__init__",
        "__main__",
        "main",
        "index",
        "app",
        "init",
        "utils",
        "util",
        "helpers",
        "helper",
        "common",
        "types",
        "models",
        "config",
        "settings",
        "base",
        "core",
        "test",
        "tests",
        "conftest",
    }
)


def _discover_architecture_docs(workspace: Path) -> tuple[list[str], str, Path | None]:
    """Return (relative doc paths, primary map relpath, primary map full Path)."""
    ws = workspace.resolve()
    roots: list[Path] = [ws]
    for repo in radar.discover_repos(ws)[:4]:
        if repo not in roots:
            roots.append(repo)

    found: list[str] = []
    seen: set[str] = set()
    primary_rel = ""
    primary_path: Path | None = None
    primary_rank = 999
    rank_map = {
        "AGENTS.md": 0,
        "ARCHITECTURE.md": 1,
        "DESIGN.md": 2,
        "CLAUDE.md": 3,
        "README.md": 4,
    }

    for root in roots:
        for fname in _ARCH_MAP_NAMES:
            cand = root / fname
            if cand.is_file():
                rel = cand.relative_to(ws).as_posix()
                if rel not in seen:
                    seen.add(rel)
                    found.append(rel)
                rk = rank_map.get(fname, 999)
                # Prefer workspace-root primary map, then touched repo primary map.
                bias = 0 if root == ws else 10
                if rk + bias < primary_rank:
                    primary_rank = rk + bias
                    primary_rel = rel
                    primary_path = cand
        docs_dir = root / "docs"
        if docs_dir.is_dir():
            doc_files = sorted(p for p in docs_dir.rglob("*.md") if p.is_file())[:15]
            for df in doc_files:
                rel = df.relative_to(ws).as_posix()
                if rel not in seen:
                    seen.add(rel)
                    found.append(rel)

    return found[:25], primary_rel, primary_path


def _recent_repo_info(workspace: Path, targets: Sequence[str]) -> list[dict[str, Any]]:
    """Collect lightweight git branch/HEAD + last 5 commits for touched/discovered repos."""
    ws = workspace.resolve()
    repos = radar.discover_repos(ws)
    if targets:
        grouped = verify.group_by_repo(ws, targets)
        ordered = list(grouped.keys()) + [r for r in repos if r not in grouped]
    else:
        ordered = repos

    infos: list[dict[str, Any]] = []
    for repo in ordered[:4]:
        rel = "." if repo == ws else repo.relative_to(ws).as_posix()
        branch = ""
        head = ""
        commits: list[str] = []
        try:
            br = subprocess.run(
                ["git", "-C", str(repo), "branch", "--show-current"],
                capture_output=True,
                text=True,
                timeout=2,
                env=offline(),
                check=False,
            )
            if br.returncode == 0:
                branch = br.stdout.strip()
            lg = subprocess.run(
                ["git", "-C", str(repo), "log", "-n", "5", "--oneline"],
                capture_output=True,
                text=True,
                timeout=2,
                env=offline(),
                check=False,
            )
            if lg.returncode == 0:
                commits = [ln.strip() for ln in lg.stdout.splitlines() if ln.strip()][
                    :5
                ]
                if commits:
                    head = commits[0].split(" ", 1)[0]
        except OSError, subprocess.SubprocessError:
            pass
        infos.append(
            {
                "name": repo.name,
                "rel": rel,
                "path": str(repo),
                "branch": branch or "detached",
                "head": head,
                "recent_commits": commits,
            }
        )
    return infos


def _discover_callers_and_tests(
    workspace: Path, targets: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Find downstream caller files (via batched git grep) and mapped unit tests for touched targets."""
    if not targets:
        return [], []
    ws = workspace.resolve()
    target_set = set(targets)
    grouped = verify.group_by_repo(ws, targets)
    callers: list[str] = []
    seen_callers: set[str] = set()
    mapped_tests: list[str] = []
    from harness_core import verify_policy

    policy = verify_policy.load(ws)
    for repo, repo_paths in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
        selected = verify.select_tests(ws, repo, repo_paths, policy)
        mapped_tests.extend(prefix + t for t in (*selected.python, *selected.node))

        # Batched O(1) `git grep -l -F` for changed module stems to expose downstream callers.
        stems = sorted(
            {
                Path(rp).stem
                for rp in repo_paths
                if len(Path(rp).stem) >= 4
                and Path(rp).stem.lower() not in _GENERIC_STEMS
                and not Path(rp).name.startswith("test_")
                and not Path(rp).name.endswith("_test.py")
            }
        )[:12]
        if stems and (repo / ".git").exists():
            cmd = ["git", "-C", str(repo), "grep", "-l", "-F"]
            for stem in stems:
                cmd.extend(["-e", stem])
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=3,
                    env=offline(),
                    check=False,
                )
                if proc.returncode == 0:
                    for rel_hit in proc.stdout.splitlines():
                        clean = rel_hit.strip()
                        if not clean:
                            continue
                        full_rel = prefix + clean
                        if full_rel in target_set or full_rel in seen_callers:
                            continue
                        seen_callers.add(full_rel)
                        callers.append(full_rel)
            except OSError, subprocess.SubprocessError:
                pass

    return callers[:15], mapped_tests[:15]


def _work_in_hand(
    item: Mapping[str, Any], ruleset: leak.Ruleset | None
) -> dict[str, Any]:
    """What a brief says of the work item it is about, its title screened."""
    title = str(item.get("title") or "")
    if ruleset is not None and title:
        if leak.scan_text(ruleset, title, path="work-item").hits:
            title = "(redacted: matched leak rule)"
    return {
        "id": str(item.get("colophon_key") or item.get("id") or ""),
        "title": title,
        "status": str(item.get("status") or ""),
        "branch": str(item.get("branch") or ""),
    }


def gather_review_context(
    workspace: Path,
    targets: Sequence[str] = (),
    *,
    ruleset: leak.Ruleset | None = None,
    max_doc_chars: int = 3_500,
) -> dict[str, Any]:
    """Gather codebase, architecture docs, callers, and tests for grounded reviews."""
    ws = workspace.resolve()
    docs_index, primary_rel, primary_path = _discover_architecture_docs(ws)
    arch_excerpt = ""
    arch_redacted = False
    if primary_path is not None:
        try:
            raw = primary_path.read_text(encoding="utf-8", errors="replace").strip()
            snippet = raw[:max_doc_chars]
            if len(raw) > max_doc_chars:
                snippet += "\n... (read full file in workspace for complete details)"
            if ruleset is not None and snippet:
                if leak.scan_text(ruleset, snippet, path=primary_rel).hits:
                    arch_redacted = True
                    snippet = ""
            arch_excerpt = snippet
        except OSError:
            pass

    repos_info = _recent_repo_info(ws, targets)
    callers, mapped_tests = _discover_callers_and_tests(ws, targets)
    return {
        "workspace_root": str(ws),
        "workspace_name": ws.name,
        "repos": repos_info,
        "architecture_docs": docs_index,
        "primary_architecture_doc": primary_rel,
        "architecture_excerpt": arch_excerpt,
        "architecture_excerpt_redacted": arch_redacted,
        "callers": callers,
        "mapped_tests": mapped_tests,
    }


def _route_for_item(
    route: Callable[..., dict[str, Any]],
    producers: receipts.EvaluationProducers,
    work_id: str,
    prefer_provider: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pick the reviewer of a code review for an item, and say whether its pass can count for the item.

    A pass counts as the item's evaluation only from a model family outside every
    family that produced the item (`receipts.EvaluationProducers`). Such a reviewer is
    picked wherever the workspace allows one: the producers' families are the whole
    requirement of independence. Where the only one is of the caller's own family no
    assignment binds its verdict, so it would count for nothing. Then, and where the
    workspace allows none, the review is sent to the reviewer it would have gone to
    anyway, and the answer says so: naming an item never costs a review its
    assignment, and no producer's family gets one without that word. What is said here
    is about the reviewer. `_counts_at_the_close` adds what else the close asks.
    """
    excluded = frozenset[str]() if producers.unknown else producers.families
    code = "producer_family_unknown" if producers.unknown else ""
    pick: dict[str, Any] | None = None
    if not code:
        try:
            pick = route(excluded, exclusions_suffice=True)
        except HarnessError as exc:
            if exc.code != "consult_no_eligible_target":
                raise
            code = "no_reviewer_outside_producer_families"
    if (
        pick is not None
        and not pick["cross_provider"]
        and receipts.resolve_model_families(
            pick["author_provider"], model=str(pick["author_model"])
        )
    ):
        try:
            elsewhere = route(frozenset())
        except HarnessError as exc:
            if exc.code != "consult_no_eligible_target":
                raise
        else:
            if elsewhere["cross_provider"]:
                pick, code = elsewhere, "only_the_callers_family_is_left"
    asked = prefer_provider.strip()

    def is_the_one_asked_for(picked: Mapping[str, Any]) -> bool:
        return asked in (
            picked["target"].get("providerInstanceId"),
            picked["reviewer_provider"],
        ) or picked["reviewer_provider"] == normalize_provider(asked)

    if pick is None:
        pick = route(frozenset())
    elif asked and not is_the_one_asked_for(pick):
        # A reviewer asked for by name is not swapped for another without a word.
        named = route(frozenset())
        if is_the_one_asked_for(named):
            pick, code = named, "preferred_reviewer_in_producer_family"
    families = sorted(excluded)
    said = " and ".join(families) if len(families) < 3 else ", ".join(families)
    why = {
        "": "",
        "producer_family_unknown": f"{receipts.unknown_producer(producers.unknown)}, so"
        " no review can be shown to be independent of that item. It is still a review"
        " of the code.",
        "no_reviewer_outside_producer_families": f"the item was produced by the {said}"
        f" model famil{'y' if len(families) == 1 else 'ies'}, and the workspace allows"
        f" no reviewer outside {'it' if len(families) == 1 else 'them'} for these"
        " paths. It is still a review of the code. To get one that counts, allow a"
        " reviewer of another family in `[[review.allowed_models]]`.",
        "only_the_callers_family_is_left": f"the item was produced by the {said} model"
        f" famil{'y' if len(families) == 1 else 'ies'}, and the only reviewer outside"
        f" {'it' if len(families) == 1 else 'them'} is of the family of whoever asks,"
        " so no assignment could bind its verdict. It is still a review of the code. A"
        " thread of another family can ask for one that counts.",
        "preferred_reviewer_in_producer_family": "the reviewer asked for with"
        " --prefer-provider is of a model family that produced the item"
        f" ({', '.join(families)}). It is still a review of the code. Without"
        " --prefer-provider the router picks a reviewer whose pass can count.",
    }[code]
    return pick, {
        "work_id": work_id,
        "can_count": not code,
        "code": code,
        "excluded_families": families,
        "family_unknown": producers.unknown,
        "note": f"{_NOT_AN_EVALUATION.format(item=work_id)}{why}" if code else "",
    }


def _said_of_a_pass(work_id: str) -> dict[str, Any]:
    """What `item_evaluation` holds before anything speaks against a pass."""
    return {
        "work_id": work_id,
        "can_count": True,
        "code": "",
        "excluded_families": [],
        "family_unknown": "",
        "note": "",
    }


# harness: commands-about item
def _judged_apart(
    config: paths.HarnessPaths,
    workspace: Path,
    item: Mapping[str, Any],
    given: Mapping[str, str],
    ask: str,
) -> tuple[str, str]:
    """Why a close that names no commit will not look for this review although it covers the item. Empty where it will.

    A verdict is about each repository the paths given lie in, at the tree `given` has
    for it. The close looks for one about every repository of its own subject
    (`work.close_subject`): those the item's files lie in, as it was handed in or landed
    there, or else with everything uncommitted. A command is named only where it leads
    to a pass that counts.
    """
    work_id, files = str(item["id"]), cast(list[str], item["files"])
    asked = work.close_subject(config, workspace, item)
    if asked.unread:
        code = (
            "repository_not_here"
            if asked.absent
            else "repository_gone"
            if asked.gone
            else "tree_unread"
        )
        return code, asked.unread
    if not asked.trees or "" in receipts.files_by_repository(workspace, files):
        return "item_file_in_no_repository", work.FILE_IN_NO_REPOSITORY
    apart = sorted(r for r, tree in asked.trees.items() if given.get(r) != tree)
    if not apart:
        return "", ""
    # What a review of the item's own files would be about.
    own = receipts.compute_tree_fingerprint(workspace, files).repo_trees
    if any(given.get(r) != own.get(r) for r in apart):
        return (
            "paths_reach_beyond_item",
            "the paths given take in files beside the item's own that the close does not"
            " judge with it: files Git ignores, or a part of what is uncommitted there."
            f" Ask for a review of the item's files alone: {ask}.",
        )
    if handed := [r for r in apart if r in asked.chosen]:
        at = " and ".join(f"{r} at commit {asked.commits[r][:12]}" for r in handed)
        if len(apart) > 1:
            return (
                "handed_in_in_several_repositories",
                f"a close judges {at}, which the item was handed in or landed with, and"
                " something else lies in this checkout. A close by commit names the"
                f" commit of one repository only. Check {'that' if len(handed) == 1 else 'those'}"
                f" out, then ask again: {ask}.",
            )
        return (
            "judged_as_handed_in",
            f"A pass counts as the evaluation of work item {work_id} at a close by the"
            " commit it is about, and not at a close that names none: that one judges"
            f" {at}, which the item was handed in or landed with. Have the item's files"
            f" committed in {handed[0]}, then close by that commit: `harness work land"
            f" {work_id} --sha <commit>`.",
        )
    if len(apart) > 1:
        # A landing names the commit of one repository. The others are judged as they lie.
        return (
            "other_files_in_several_repositories",
            f"{' and '.join(apart)} each hold other uncommitted files, and a close"
            " judges the item with them. A close by commit leaves them out of one"
            " repository only. A pass of this review counts once they are gone from all"
            " of these but one. Or make each repository's part an item of its own.",
        )
    return (
        "other_files_uncommitted",
        f"A pass counts as the evaluation of work item {work_id} at a close by a commit"
        f" of {apart[0]}, and not at a close of the checkout while {apart[0]} holds other"
        " uncommitted files: that one judges the item with them. Commit the item's"
        f" files in {apart[0]} and not those, then close by that commit: `harness work"
        f" land {work_id} --sha <commit>`.",
    )


_NOT_AN_EVALUATION: Final = (
    "This review will not count as the evaluation of work item {item}: "
)


# harness: commands-about item
def _counts_at_the_close(
    config: paths.HarnessPaths,
    workspace: Path,
    said: dict[str, Any],
    item: Mapping[str, Any],
    paths_given: Sequence[str],
    *,
    screenshots: bool,
    given: Mapping[str, str] | None,
    unbound: str,
    walkthrough_required: bool,
) -> dict[str, Any]:
    """What a close will make of a pass from this review, beyond who the reviewer is.

    A reviewer outside the producers' families is necessary and not enough. The close
    counts a code review of every file of the item, recorded under an assignment about
    the tree it judges, in a workspace that asks for no walkthrough. Anything else is
    said, with its reason and a command for this item: `can_count` is true only for a
    pass a close can count as the item is now. Three of those take a certain close, which
    `code` and `note` name: a closed item is closed again, and an item with other
    uncommitted files beside its own, or that was changed since it was handed in, is
    closed by commit. `given` has the tree of each
    repository the review was given, where an assignment binds a verdict to it. Where
    none does it is None, and `unbound` says why.
    """
    if not said["can_count"]:
        return said
    work_id, closed = str(item["id"]), work.is_closed(item)
    files = cast(list[str], item.get("files") or [])
    ask = f"`harness consult --work-id {work_id}{'' if files else ' -- <its files>'}`"
    code, why = "", ""
    if walkthrough_required:
        code, why = (
            "walkthrough_required",
            "this workspace requires a walkthrough, so an item's evaluation is the"
            " evaluator's pass of its walkthrough and never a code review. Walk it"
            f" (`harness ui walkthrough --work {work_id} --url <url> --flow"
            " <flow.json>`), then ask for that: `harness consult --mode evaluate"
            f" --work-id {work_id} --walkthrough-receipt <its id>`.",
        )
    elif screenshots:
        code, why = (
            "screenshot_review",
            "a review of screenshots judges the screenshots. The close counts a code"
            f" review of the item's files: {ask}.",
        )
    elif not files:
        code, why = (
            "item_names_no_files",
            "the item names no files, so no review can be shown to cover it."
            + (
                " It is closed, and files are recorded on an open item."
                if closed
                else f" Record them first: `harness work verify {work_id} --files"
                " <paths>`."
            ),
        )
    elif not receipts.covers_files(files)(paths_given):
        code, why = (
            "paths_do_not_cover_item",
            "the paths given do not include every file of the item. Ask for a review"
            f" of its files: {ask}.",
        )
    elif given is None:
        code, why = (
            "no_assignment",
            f"no assignment binds a verdict to it, so its verdict is advice only. {unbound}",
        )
    else:
        code, why = _judged_apart(config, workspace, item, given, ask)
        if code in ("other_files_uncommitted", "judged_as_handed_in"):
            return {**said, "code": code, "note": why}
    if not code and closed:
        return {
            **said,
            "code": "item_closed",
            "note": f"Work item {work_id} is closed. A pass counts as its evaluation"
            f" once it is closed again: `harness work done {work_id}`.",
        }
    if not code:
        return said
    return {
        **said,
        "can_count": False,
        "code": code,
        "note": f"{_NOT_AN_EVALUATION.format(item=work_id)}{why}",
    }


def _item_in_play(
    mine: Sequence[Mapping[str, Any]], paths_given: Sequence[str]
) -> tuple[str, str]:
    """The item a code review is for where the caller names none, and a sentence where none can be told.

    It is the caller's open item. A caller with several means the one whose files the
    paths cover, or else the one they have a part of. Where that is none of them or more
    than one, or the caller has more open items than can be told apart, the review is
    for no item and says so, instead of being about the wrong one. `mine` is the
    caller's open items, newest first (`work.open_items_for_thread`).
    """
    if len(mine) < 2:
        return "".join(str(item["id"]) for item in mine), ""
    too_many = len(mine) > work.OPEN_ITEMS_READ
    within = receipts.covers_files(paths_given, every=False)

    def whole(files: list[str]) -> bool:
        return receipts.covers_files(files)(paths_given)

    def part(files: list[str]) -> bool:
        return receipts.covers_files(files, every=False)(paths_given) or within(files)

    found: list[str] = []
    for belong in (whole, part):
        found = [str(item["id"]) for item in mine if belong(item["files"])]
        if found:
            break
    if len(found) == 1 and not too_many:
        return found[0], ""
    which = (
        "has more open items than can be told apart here"
        if too_many
        else f"has {len(mine)} open items, and the paths given belong to"
        f" {'more than one' if found else 'none'} of them"
    )
    return "", (
        f"This review is routed for no work item: the caller {which}. So the brief"
        " carries no item's contract, and nothing is said about whether a pass can count"
        " as an item's evaluation. Name the item: `--work-id <ID>`."
    )


# harness: commands-about reviewer
def build_consult_packet(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    topic: str = "",
    context: str = "",
    raw_paths: Sequence[str] = (),
    mode: str = "review",
    author_provider: str = "",
    author_model: str = "",
    prefer_provider: str = "",
    visual_receipt_id: str = "",
    walkthrough_receipt_id: str = "",
    work_id: str = "",
    include_visual: bool = True,
    force_visual: bool = False,
    screenshot_paths: Sequence[str] = (),
    ruleset: leak.Ruleset | None = None,
    env: Mapping[str, str] | None = None,
    since: str = "",
) -> dict[str, Any]:
    """Select opposite-provider reviewer target + build a context-rich, architecture-grounded brief & `delegate_task` payload.

    The change it shows begins after the commit `since`, or else where the branch began."""
    ws = workspace.resolve()
    policy = load_policy(ws)
    is_evaluate = mode == "evaluate"

    wt_rec: dict[str, Any] | None = None
    if walkthrough_receipt_id.strip():
        wt_rec = receipts.latest_walkthrough_receipt(
            config, ws, walkthrough_id=walkthrough_receipt_id.strip()
        )
        if wt_rec is None:
            raise HarnessError("walkthrough_receipt_not_found")

    # The one item this is about, chosen before anything is read of it: its files, its
    # contract in the brief, its producers and what is said of a pass are all of that item.
    # It is the one the caller names, by its ID or by a walkthrough of it. Else it is the
    # newest of the caller's open items, and for a code review the one its paths belong to.
    def contract_of(wid: str) -> dict[str, Any] | None:
        return work.get_contract_spec(config, ws, actor, work_id=wid) if wid else None

    # Read once: an item closed between two reads would be the newest in one of them and
    # missing in the other.
    mine = work.open_items_for_thread(config, ws, actor.thread_id)
    named = bool(work_id.strip()) or wt_rec is not None
    by_paths = mode == "review" and not named
    no_item = ""
    contract_spec_ctx: dict[str, Any] | None = None
    if named:
        contract_spec_ctx = contract_of(
            work_id.strip() or (str(wt_rec["work_id"]) if wt_rec else "")
        )
    elif mine and not by_paths:
        contract_spec_ctx = contract_of(str(mine[0]["id"]))
    own_files: list[str] = []
    if contract_spec_ctx and (named or is_evaluate):
        own_files = contract_spec_ctx["item"]["files"]

    if raw_paths:
        scope: set[str] = set()
        for raw in raw_paths:
            given = receipts.paths_given(ws, raw)
            if not given:
                raise HarnessError("consult_invalid_target_path")
            scope |= given
        targets = sorted(scope)
    elif own_files:
        # What the caller holds or changed can be another item's, or a part of this one's.
        targets = sorted(own_files)
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = radar.owned_paths(claims, radar.actor_ids(actor))
    if by_paths:
        chosen, no_item = _item_in_play(mine, targets)
        contract_spec_ctx = contract_of(chosen)
    eff_work_id = str(contract_spec_ctx["item"]["id"]) if contract_spec_ctx else ""
    generation = int(contract_spec_ctx["generation"]) if contract_spec_ctx else 0

    high_risk = match_high_risk_paths(targets, policy)
    active_work = (
        _work_in_hand(contract_spec_ctx["item"], ruleset) if contract_spec_ctx else None
    )
    review_ctx = gather_review_context(ws, targets, ruleset=ruleset)
    review_ctx["active_work"] = active_work
    expected_repo_trees: set[tuple[str, str]] = set()
    fp_now: receipts.TreeFingerprint | None = None
    # Share one snapshot across code, visual and walkthrough dispatches, including
    # evaluation with visual attachments disabled.
    fp_targets_vis = list(targets)
    if include_visual or targets or is_evaluate or walkthrough_receipt_id.strip():
        if not fp_targets_vis and (
            force_visual
            or visual_receipt_id.strip()
            or is_evaluate
            or walkthrough_receipt_id.strip()
        ):
            for r in radar.discover_repos(ws):
                st_r = radar.git_repo_status(r, r)
                prefix = "" if r == ws else r.relative_to(ws).as_posix() + "/"
                for d in st_r.dirty:
                    if d.path.endswith(
                        (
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
                    ):
                        fp_targets_vis.append(f"{prefix}{d.path}")
        if fp_targets_vis:
            fp_now = receipts.compute_tree_fingerprint(ws, fp_targets_vis)
            expected_repo_trees.add((fp_now.repo, fp_now.tree_sha))
            for r_k, r_t in fp_now.repo_trees.items():
                expected_repo_trees.add((r_k, r_t))
        else:
            fp_now = None
            for r in radar.discover_repos(ws):
                h_tree = receipts.git_tree_sha_for_commit(r, "HEAD")
                if h_tree:
                    expected_repo_trees.add(
                        (receipts.canonical_repo_key(r, ws), h_tree)
                    )

    if (
        own_files
        and (is_evaluate or wt_rec is not None)
        and receipts.covers_files(targets)(own_files)
    ):
        # A capture is of everything that lies in a repository, and not of the item's
        # files alone. The close asks for one of the trees it judges. Paths that are
        # typed and are none of the item's ask for something else.
        subject = work.close_subject(
            config, ws, cast(dict[str, Any], contract_spec_ctx)["item"]
        )
        if subject.unread:
            raise work.LocalRefusal("evaluation_not_asked", subject.unread)
        judged = set(subject.judged.items())
        # Without a repository the close has no tree of the files, and says only that.
        # What lies there is named by the paths, the item's own or those that were typed.
        expected_repo_trees = judged if subject.trees else judged | expected_repo_trees
    if is_evaluate and wt_rec is None:
        # A walkthrough is of one repository. The files can be in several.
        wt_rec = receipts.latest_walkthrough_receipt(
            config,
            ws,
            trees=expected_repo_trees,
            work_id=eff_work_id,
            contract_gen=generation,
        )
        if wt_rec is None:
            raise HarnessError("walkthrough_receipt_not_found")
    if wt_rec is not None and (
        (wt_rec["repo"], wt_rec["tree_sha"]) not in expected_repo_trees
        or wt_rec["work_id"] != eff_work_id
        or wt_rec["contract_gen"] != generation
    ):
        raise HarnessError("walkthrough_scope_mismatch")

    producers = (
        receipts.evaluation_producers(config, ws, wt_rec)
        if is_evaluate and wt_rec
        else None
    )
    # The routing scope can be broader than the exact fingerprint a receipt
    # certifies. Never narrow away auto-discovered visual paths or work files.
    routing_paths = set(fp_targets_vis)
    if contract_spec_ctx:
        routing_paths.update(contract_spec_ctx["item"].get("files", ()))
    if review_ctx.get("architecture_excerpt"):
        routing_paths.add(review_ctx["primary_architecture_doc"])
    # Whoever asks for an evaluation is excluded by its IDs when the verdict is
    # recorded. The family that must differ is the producers', so the capture's
    # recorded author stands in for the caller here, never the caller's own model.
    pick_author, pick_model = author_provider, author_model
    if producers is not None and wt_rec is not None:
        pick_author = str(wt_rec["author_provider"])
        pick_model = producers.capture_model or "unknown"

    def route(
        excluded: frozenset[str], *, exclusions_suffice: bool = False
    ) -> dict[str, Any]:
        return pick_reviewer_target(
            ws,
            author_provider=pick_author,
            author_model=pick_model,
            prefer_provider=prefer_provider,
            env=env,
            target_paths=sorted(routing_paths),
            excluded_families=excluded,
            exclusions_suffice=exclusions_suffice,
            author_families=producers.families if producers else frozenset(),
        )

    # A code review counts as an item's evaluation only when its reviewer is an
    # independent judge of that item. The close asks the item's producers; so does
    # the router, so that a review is not sent to a reviewer whose pass cannot count.
    # A review of screenshots evaluates no item, whoever gives it: the item's producers
    # have no say in who looks at them.
    pictures = bool(force_visual or visual_receipt_id.strip())
    judged = (
        cast(dict[str, Any], contract_spec_ctx["item"])
        if mode == "review" and contract_spec_ctx
        else None
    )
    item_judges = (
        work.item_producers(config, ws, eff_work_id)
        if judged and not pictures
        else None
    )
    item_evaluation: dict[str, Any] | None = None
    if judged and pictures:
        item_evaluation = _said_of_a_pass(eff_work_id)
    if no_item:
        item_evaluation = {
            **_said_of_a_pass(""),
            "can_count": False,
            "code": "item_unclear",
            "note": no_item,
        }
    if item_judges is not None:
        pick, item_evaluation = _route_for_item(
            route, item_judges, eff_work_id, prefer_provider
        )
    else:
        try:
            pick = route(producers.families if producers else frozenset())
        except HarnessError as exc:
            if producers and exc.code == "consult_no_eligible_target":
                if isinstance(exc, ReviewerUnavailable):
                    raise ReviewerUnavailable(
                        exc.code, exc.hint, exclusions=producers.exclusions
                    ) from exc
                raise HarnessError(exc.code, detail=producers.exclusions) from exc
            raise

    clean_context = context.strip()
    leak_hits: list[dict[str, Any]] = []
    if clean_context and ruleset is not None:
        ctx_scan = leak.scan_text(ruleset, clean_context, path="consult-context")
        if ctx_scan.hits:
            leak_hits.extend(
                {
                    "path": h.path,
                    "line": h.line,
                    "col": h.col,
                    "pattern": h.pattern_id,
                }
                for h in ctx_scan.hits
            )
            clean_context = ""

    review_packet_text = ""
    if since and not targets:
        raise work.LocalRefusal("consult_from_without_files", "`--from` says from which commit on the files are compared, so name them.")  # fmt: skip
    if targets:
        lc = radar.land_check(
            config,
            ws,
            actor,
            targets,
            ruleset=ruleset,
            include_sensors=True,
            review_packet=True,
            include_reviewer_suggestion=False,
        )
        try:
            review_packet_text = radar.build_review_packet(
                ws,
                {**lc, "consult_target": pick},
                context=review_ctx,
                since=since,
                rules=ruleset if ruleset is not None else leak.Ruleset.local(),
            )
        except change_shown.Held as exc:
            leak_hits.extend(exc.hits)

    is_second_opinion = mode == "second-opinion"
    # Build `brief_lines` and parallel `scan_lines` (identical except ONLY exact harness-owned local
    # path header lines mask `str(ws)` / verified PNG paths to prevent `path.home` self-blocking on
    # `/Users/<user>/...` hosts, while EVERY user/repo/diff/commit/context/DOM line stays 100% unmasked).
    brief_lines: list[str] = []
    scan_lines: list[str] = []
    ws_str = str(review_ctx["workspace_root"])

    def _add_line(line: str, *, scan_line: str | None = None) -> None:
        brief_lines.append(line)
        scan_lines.append(line if scan_line is None else scan_line)

    if is_evaluate:
        _add_line("# Independent QA Evaluation (Cross-Provider)")
    else:
        _add_line(
            f"# Cross-Provider {'Second Opinion' if is_second_opinion else 'Architecture-Aware Review'} Brief"
        )
    _add_line("")
    if is_evaluate:
        _add_line(
            "- Role: independent read-only skeptical evaluator (do NOT edit files; assume defects exist until independently verified against real observations and screenshots)."
        )
    else:
        _add_line(
            f"- Role: read-only {'second-opinion consultant' if is_second_opinion else 'independent reviewer'} (do not edit files)."
        )
    _add_line(
        f"- Author provider: `{pick['author_provider']}` -> Reviewer provider: `{pick['reviewer_provider']}` (`{pick['reviewer_model']}`)."
    )
    _add_line(
        f"- Workspace (full read-only codebase & architecture access): `{ws_str}`",
        scan_line="- Workspace (full read-only codebase & architecture access): `<WORKSPACE_ROOT>`",
    )
    repos_info = cast(list[dict[str, Any]], review_ctx["repos"])
    if repos_info:
        repo_summaries = [
            f"`{r['name']}` ({r['branch']}@{r['head']})"
            if r["head"]
            else f"`{r['name']}` ({r['branch']})"
            for r in repos_info
        ]
        _add_line("- Repositories: " + ", ".join(repo_summaries))
    if active_work:
        _add_line(
            f"- Active Work Item: `{active_work['id']}` [{active_work['status']}] — {active_work['title']}"
        )
    if topic.strip():
        _add_line(f"- Question / Focus: {topic.strip()}")
    if high_risk:
        _add_line(
            f"- High-risk paths touched ({len(high_risk)}): "
            + ", ".join(f"`{p}`" for p in high_risk[:6])
        )

    if clean_context:
        _add_line("")
        _add_line("## Goal & System Context")
        _add_line(clean_context)

    _add_line("")
    _add_line("## Codebase & Architecture Access (Read Before Judging)")
    _add_line(
        f"- You have full read-only access to `{ws_str}` — do NOT evaluate the diff in isolation.",
        scan_line="- You have full read-only access to `<WORKSPACE_ROOT>` — do NOT evaluate the diff in isolation.",
    )
    _add_line(
        "- Inspect the architecture docs, full modified modules, surrounding callers, schemas/contracts, and tests directly in the workspace."
    )
    _add_line(
        "- Stay independent of author claims: verify requirements, architectural invariants, edge cases, concurrency, scale (1 vs 1,000 items), and security/tenant isolation directly in code."
    )
    _add_line(
        "- Cite exact `file:line` for every finding. Separate confirmed defects from architectural trade-offs and open questions."
    )
    if not is_second_opinion:
        _add_line("")
        _add_line("## How You Write a Finding")
        _add_line(f"{readings.FORMED} {readings.FORM}")

    arch_docs = cast(list[str], review_ctx["architecture_docs"])
    if arch_docs:
        _add_line("")
        _add_line("## Architecture & Repository Docs")
        _add_line("- Available docs: " + ", ".join(f"`{d}`" for d in arch_docs[:15]))
        primary_doc = str(review_ctx["primary_architecture_doc"] or "")
        excerpt = str(review_ctx["architecture_excerpt"] or "")
        if excerpt and primary_doc:
            _add_line(f"\n### Excerpt from `{primary_doc}`")
            _add_line(excerpt)
        elif review_ctx.get("architecture_excerpt_redacted") and primary_doc:
            _add_line(
                f"- `{primary_doc}` excerpt omitted by leak filter; read it directly in the workspace."
            )

    callers = cast(list[str], review_ctx["callers"])
    mapped_tests = cast(list[str], review_ctx["mapped_tests"])
    if callers or mapped_tests:
        _add_line("")
        _add_line("## Surrounding Callers & Mapped Tests")
        if callers:
            _add_line(
                "- Files referencing modified modules: "
                + ", ".join(f"`{c}`" for c in callers[:12])
            )
        if mapped_tests:
            _add_line(
                "- Mapped test files: " + ", ".join(f"`{t}`" for t in mapped_tests[:12])
            )

    if repos_info and any(r.get("recent_commits") for r in repos_info):
        _add_line("")
        _add_line("## Recent Commit Context")
        for r in repos_info[:2]:
            for c in cast(list[str], r.get("recent_commits", []))[:5]:
                _add_line(f"- `{r['name']}`: {c}")

    if review_packet_text:
        _add_line("")
        # Mask ONLY the two exact harness-generated workspace header lines shared with `radar.build_review_packet`
        # (and strictly BEFORE any diff fence) so rendering and leak screening can never drift!
        in_diff = False
        header_mask_map = dict(radar.review_packet_workspace_headers(ws))
        for pkt_ln in review_packet_text.split("\n"):
            if pkt_ln.startswith("```"):
                in_diff = not in_diff
            if not in_diff and pkt_ln in header_mask_map:
                _add_line(pkt_ln, scan_line=header_mask_map[pkt_ln])
            else:
                _add_line(pkt_ln)
    elif leak_hits:
        _add_line(
            f"\n(Diff/context omitted: {len(leak_hits)} leak hit(s) detected — fix leaks before sharing.)"
        )

    # Multimodal Visual Proof & Design Fidelity section (automatically populated for UI changes or explicit screenshots).
    visual_ctx: dict[str, Any] = {
        "visual_id": "",
        "screenshots": [],
        "affected_routes": [],
        "default_view_traps": [],
        "artifact_errors": [],
    }
    v_rec: dict[str, Any] | None = None
    if include_visual:
        ui_impact: dict[str, Any] = (
            ui_proof.analyze_ui_impact(ws, targets)
            if targets
            else {
                "affected_routes": [],
                "default_capture_routes": [],
                "default_view_traps": [],
            }
        )
        aff_routes = cast(list[dict[str, Any]], ui_impact.get("affected_routes", []))
        def_routes = cast(list[str], ui_impact.get("default_capture_routes", []))
        traps = cast(list[dict[str, Any]], ui_impact.get("default_view_traps", []))
        visual_ctx["affected_routes"] = aff_routes
        visual_ctx["default_view_traps"] = traps
        historical_receipt_mismatch = ""
        if visual_receipt_id.strip():
            cand_rec = receipts.latest_visual_receipt(
                config, ws, visual_id=visual_receipt_id.strip()
            )
            if cand_rec is not None:
                cand_key = (str(cand_rec["repo"]), str(cand_rec["tree_sha"]))
                if not expected_repo_trees:
                    historical_receipt_mismatch = (
                        f"Could not establish current (repo, tree_sha) identity to validate "
                        f"visual receipt {cand_rec['visual_id']}; refusing to attach unverified receipt."
                    )
                elif cand_key not in expected_repo_trees:
                    historical_receipt_mismatch = (
                        f"Requested visual receipt {cand_rec['visual_id']} belongs to "
                        f"{cand_key[0]} @ historical tree {cand_key[1][:12]}, which does not match "
                        f"current workspace tree(s) ({', '.join(f'{rk}@{ts[:12]}' for rk, ts in sorted(expected_repo_trees)[:2])}); "
                        "re-capture visual proof on the current tree before relying on it."
                    )
                else:
                    v_rec = cand_rec
        elif targets or def_routes or force_visual:
            if fp_now is not None:
                v_rec = receipts.latest_visual_receipt(
                    config, ws, repo=fp_now.repo, tree_sha=fp_now.tree_sha
                )
                if v_rec is None:
                    for r_name, r_tree in fp_now.repo_trees.items():
                        v_rec = receipts.latest_visual_receipt(
                            config, ws, repo=r_name, tree_sha=r_tree
                        )
                        if v_rec is not None:
                            break
            elif force_visual:
                # Only match clean HEAD tree SHA when there are ZERO dirty UI files!
                for r in radar.discover_repos(ws):
                    h_tree = receipts.git_tree_sha_for_commit(r, "HEAD")
                    if h_tree:
                        r_k = receipts.canonical_repo_key(r, ws)
                        v_rec = receipts.latest_visual_receipt(
                            config, ws, repo=r_k, tree_sha=h_tree
                        )
                        if v_rec is not None:
                            break

        shot_entries: list[dict[str, str]] = []
        seen_shots: set[str] = set()
        artifact_errors: list[str] = []
        if historical_receipt_mismatch:
            artifact_errors.append(historical_receipt_mismatch)
        if v_rec is not None:
            visual_ctx["visual_id"] = str(v_rec["visual_id"])
            caps = cast(list[dict[str, Any]], v_rec.get("captures", []))
            arts_ok, art_errs = receipts.verify_capture_artifacts_on_disk(caps)
            if not arts_ok:
                artifact_errors.extend(art_errs)
            else:
                kind_order = {"compare": 0, "spec": 1, "fold": 2, "full": 3}
                for cap in caps:
                    c_shots = sorted(
                        cast(list[dict[str, Any]], cap.get("screenshots", [])),
                        key=lambda s: kind_order.get(str(s.get("kind", "")), 9),
                    )
                    for s in c_shots:
                        sp = str(s.get("path", "")).strip()
                        if (
                            sp
                            and sp not in seen_shots
                            and "\r" not in sp
                            and "\n" not in sp
                        ):
                            seen_shots.add(sp)
                            shot_entries.append(
                                {
                                    "route": str(cap.get("route", "")),
                                    "kind": str(s.get("kind", "fold")),
                                    "viewport": str(s.get("viewport", "")),
                                    "path": sp,
                                }
                            )
        for raw_sp in screenshot_paths:
            p = Path(raw_sp).expanduser()
            if p.is_symlink() or not p.is_file():
                artifact_errors.append(
                    f"Attached screenshot is missing or symlink: {raw_sp}"
                )
                continue
            try:
                data = p.read_bytes()
            except OSError:
                artifact_errors.append(f"Attached screenshot unreadable: {raw_sp}")
                continue
            valid_png, _w, _h = receipts.is_valid_png_bytes(data)
            if not valid_png:
                artifact_errors.append(
                    f"Attached screenshot is not a valid non-empty PNG: {raw_sp}"
                )
                continue
            sp = str(p.resolve())
            if sp not in seen_shots and "\r" not in sp and "\n" not in sp:
                seen_shots.add(sp)
                shot_entries.append(
                    {"route": "", "kind": "attached", "viewport": "", "path": sp}
                )
        visual_ctx["screenshots"] = shot_entries
        visual_ctx["artifact_errors"] = artifact_errors

        if (
            v_rec is not None
            or shot_entries
            or def_routes
            or traps
            or artifact_errors
            or force_visual
        ):
            _add_line("")
            _add_line("## Visual Proof & Design Fidelity Review (Multimodal)")
            if artifact_errors:
                _add_line(
                    f"- **VISUAL ARTIFACT INTEGRITY ERROR:** {'; '.join(artifact_errors[:3])}"
                )
            if shot_entries:
                _add_line(
                    "- **MANDATORY:** Open and visually inspect EVERY screenshot image below using your file/image reader before approving. Do NOT judge UI changes from code alone."
                )
                for se in shot_entries[:16]:
                    tag = f"{se['kind']}"
                    if se["route"]:
                        tag = f"{se['route']} · {tag}"
                    if se["viewport"]:
                        tag = f"{tag} ({se['viewport']})"
                    _add_line(
                        f"  - `{tag}`: `{se['path']}`",
                        scan_line=f"  - `{tag}`: `<VISUAL_PROOF_PNG>`",
                    )
                if len(shot_entries) > 16:
                    extra_n = len(shot_entries) - 16
                    _add_line(
                        f"  - *(+{extra_n} additional verified screenshot(s) omitted; inspect visual receipt `{visual_ctx['visual_id'] or 'attached'}` for full list)*"
                    )
            elif def_routes:
                by_repo: dict[str, list[dict[str, Any]]] = {}
                for page in aff_routes:
                    by_repo.setdefault(str(page["repo"]), []).append(page)
                base = str(ui_impact["policy"]["base_url"]) or "<base-url>"
                captures = " and ".join(
                    f"`{ui_proof.capture_command(pages, base, targets)}`"
                    for _, pages in sorted(by_repo.items())
                )
                _add_line(
                    f"- **MISSING VISUAL PROOF:** Modified UI files affect bare default route(s) ({ui_proof.routes_said(def_routes)}), but NO fresh visual receipt exists for this tree SHA. Ask the author to run {captures} before sign-off."
                )
            elif force_visual:
                _add_line(
                    "- **MISSING VISUAL PROOF:** `--visual` was requested, but NO verified visual receipt exists for the current tree SHA."
                )
            if v_rec is not None:
                _add_line(
                    f"- Visual Receipt: `{v_rec['visual_id']}` (capture_ok={v_rec['ok']}, review_verdict={v_rec['review_verdict']})"
                )
                for cap in cast(list[dict[str, Any]], v_rec.get("captures", []))[:8]:
                    dom = cast(dict[str, Any], cap.get("dom") or {})
                    heads = ", ".join(cast(list[str], dom.get("headings", []))[:4])
                    tabs = ", ".join(cast(list[str], dom.get("top_nav_items", []))[:6])
                    side = ", ".join(cast(list[str], dom.get("sidebar_items", []))[:6])
                    _add_line(
                        f"  - Route `{cap['route']}` ({cap.get('viewport', '')}): HTTP {cap.get('status_code', 0)}, "
                        f"auth_redirect={cap.get('auth_redirected', False)}, "
                        f"console_errors={len(cast(list[Any], cap.get('console_errors', [])))}, "
                        f"page_errors={len(cast(list[Any], cap.get('page_errors', [])))}, "
                        f"overflow={dom.get('horizontal_overflow', False)}, broken_images={dom.get('broken_images', 0)}"
                    )
                    if heads:
                        _add_line(f"    headings: {heads[:160]}")
                    if tabs:
                        _add_line(f"    top_nav: {tabs[:160]}")
                    if side:
                        _add_line(f"    sidebar: {side[:160]}")
            if traps:
                _add_line("- **Default-View Query-Param Traps Detected:**")
                for tr in traps[:6]:
                    _add_line(f"  - `{tr['path']}:{tr['line']}` — {tr['message']}")
            _add_line("- **Visual Fidelity Rubric (verify in screenshots):**")
            _add_line(
                "  1. Bare default URL (ZERO query params) renders the intended new view — not a legacy fallback screen."
            )
            _add_line(
                "  2. Top bar / tabs / sidebar structure matches the linked Colophon design spec (no legacy toolbar with bolted-on buttons)."
            )
            _add_line(
                "  3. Clean visual hierarchy, spacing, alignment, no horizontal overflow, no clipped labels, no broken images or console errors."
            )
            _add_line(
                "  4. State explicit `VISUAL_PASS` or `VISUAL_CHANGES_REQUESTED` with concrete visual defects."
            )

    dispatch_record: dict[str, Any] | None = None
    walkthrough_ctx: dict[str, Any] | None = None
    if contract_spec_ctx and int(contract_spec_ctx.get("generation", 0)) > 0:
        _add_line("")
        _add_line(
            f"## Immutable Work Contract (`{eff_work_id}` v{contract_spec_ctx['generation']})"
        )
        for c in cast(list[dict[str, Any]], contract_spec_ctx.get("criteria", []))[:20]:
            req_s = "REQUIRED" if c["required"] else "OPTIONAL"
            extra_c: list[str] = []
            if c.get("route"):
                extra_c.append(f"route={c['route']}")
            if c.get("invariant_id"):
                extra_c.append(f"invariant={c['invariant_id']}")
            extra_s = f", {', '.join(extra_c)}" if extra_c else ""
            _add_line(
                f"- `{c['code']}` [{req_s}, proof={c['proof_class']}{extra_s}]: {c['text']}"
            )
        inv_items = cast(list[dict[str, Any]], contract_spec_ctx.get("invariants", []))
        if inv_items:
            _add_line(
                "- **Required Typed Invariants (verify against raw observations):**"
            )
            for inv in inv_items[:15]:
                u_part = f", unit={inv['unit']}" if inv.get("unit") else ""
                r_part = f", route={inv['route']}" if inv.get("route") else ""
                spec_s = json.dumps(inv.get("spec", {}), sort_keys=True)
                _add_line(
                    f"  - `{inv['id']}` ({inv['kind']}{u_part}{r_part}): {inv['label']} — `{spec_s}`"
                )
        for ref_item in cast(
            list[dict[str, Any]], contract_spec_ctx.get("references", [])
        )[:8]:
            uri = str(ref_item["uri"])
            if uri.startswith(("http://", "https://")):
                _add_line(
                    f"- Reference `{ref_item['id']}` ({ref_item['kind']}, {ref_item['label']}): {uri}"
                )
            else:
                _add_line(
                    f"- Reference `{ref_item['id']}` ({ref_item['kind']}, {ref_item['label']}): `{uri}`",
                    scan_line=f"- Reference `{ref_item['id']}` ({ref_item['kind']}, {ref_item['label']}): `<APPROVED_LOCAL_REF>`",
                )

    if wt_rec is not None:
        wt_arts_ok, wt_art_errs = receipts.verify_walkthrough_artifacts_on_disk(wt_rec)
        walkthrough_ctx = {
            "walkthrough_id": wt_rec["walkthrough_id"],
            "manifest_sha": wt_rec["manifest_sha"],
            "environment": wt_rec["environment"],
            "deployed_frontend_sha": wt_rec["deployed_frontend_sha"],
            "deployed_backend_sha": wt_rec["deployed_backend_sha"],
            "deployment_id": wt_rec["deployment_id"],
            "artifacts_ok": wt_arts_ok,
            "artifact_errors": wt_art_errs,
        }
        _add_line("")
        _add_line("## Live Walkthrough Evidence (Unbiased Raw Observations)")
        _add_line(
            f"- Walkthrough Receipt: `{wt_rec['walkthrough_id']}` (env=`{wt_rec['environment']}`, "
            f"manifest=`{str(wt_rec['manifest_sha'])[:16]}`, certified_eligible=`{wt_rec['certified_eligible']}`)"
        )
        _add_line(
            f"- Deployment Binding: frontend=`{wt_rec['deployed_frontend_sha'] or '(unbound)'}`, "
            f"backend=`{wt_rec['deployed_backend_sha'] or '(unbound)'}`, "
            f"deployment_id=`{wt_rec['deployment_id'] or '(unbound)'}`, role=`{wt_rec['effective_role'] or '(default)'}`"
        )
        if not wt_arts_ok:
            _add_line(
                f"- **WALKTHROUGH ARTIFACT INTEGRITY ERROR:** {'; '.join(wt_art_errs[:3])}"
            )
        else:
            # Attach clean, un-badged step screenshots (avoiding PASS-badge anchoring bias!).
            for st_item in cast(list[dict[str, Any]], wt_rec.get("steps", []))[:12]:
                _add_line(
                    f"  - Step {st_item.get('index')} `{st_item.get('action')}` `{st_item.get('route')}` (HTTP {st_item.get('status_code', 0)})"
                )
                for sh in cast(list[dict[str, Any]], st_item.get("screenshots", [])):
                    sp = str(sh.get("path", "")).strip()
                    if sp and "\r" not in sp and "\n" not in sp:
                        _add_line(
                            f"    - screenshot ({sh.get('viewport', '')}): `{sp}`",
                            scan_line=f"    - screenshot ({sh.get('viewport', '')}): `<WALKTHROUGH_PNG>`",
                        )
        obs_list = cast(list[dict[str, Any]], wt_rec.get("observations", []))
        if obs_list:
            _add_line(
                "- **Observed Typed Measurements (verify arithmetic & units independently):**"
            )
            for ob in obs_list[:15]:
                u_s = f" unit={ob['unit']}" if ob.get("unit") else ""
                _add_line(
                    f"  - `{ob.get('name')}` [{ob.get('phase', '')}{u_s}] (HTTP {ob.get('status', 0)}): `{json.dumps(ob.get('fields', {}), sort_keys=True)}`"
                )
        if is_evaluate:
            _add_line("- **Independent Evaluator Checklist:**")
            _add_line(
                "  1. Inspect EVERY un-badged step screenshot and compare visible totals/units against observed API counts and expected domain definitions."
            )
            _add_line(
                "  2. Verify deployment binding matches the candidate revision — never certify an older deployment."
            )
            _add_line(
                "  3. Verify persistence across reload, role/permission boundaries, bare default routes, and zero forbidden legacy UI."
            )
    # Screen every command argument with the rest of the brief. Only the
    # harness-generated ID is appended after the leak gate has passed.
    dispatch_fields: dict[str, Any] | None = None
    command: list[str] = []
    outcomes = "pass or fail"
    if (
        not is_second_opinion
        and pick["cross_provider"]
        and (
            is_evaluate
            or receipts.resolve_model_families(
                actor.provider, model=str(pick.get("author_model", ""))
            )
            == receipts.resolve_model_families(
                pick["author_provider"], model=str(pick.get("author_model", ""))
            )
        )
    ):
        reviewer = str(pick["reviewer_provider"])
        model = str(pick["reviewer_model"])
        capture = (
            wt_rec
            if is_evaluate
            else (
                v_rec
                if (
                    force_visual
                    or bool(visual_receipt_id.strip())
                    or bool(visual_ctx.get("affected_routes"))
                )
                else None
            )
        )
        if capture is not None:
            clean = (
                walkthrough_ctx is not None and walkthrough_ctx["artifacts_ok"]
                if is_evaluate
                else not visual_ctx["artifact_errors"]
            )
            if (
                clean
                and capture["state"] == "captured"
                and bool(capture.get("ok"))
                and str(capture.get("review_verdict", "")) != "fail"
                and capture["manifest_sha"]
                and (
                    is_evaluate
                    or (
                        radar.owns_thread(actor, capture["author_thread"])
                        and normalize_provider(capture["author_provider"])
                        == pick["author_provider"]
                    )
                )
            ):
                receipt_id = capture["walkthrough_id" if is_evaluate else "visual_id"]
                dispatch_fields = {
                    "kind": "evaluate" if is_evaluate else "visual",
                    "receipt_id": receipt_id,
                    "repo": capture["repo"],
                    "tree_sha": capture["tree_sha"],
                    "manifest_sha": capture["manifest_sha"],
                    "work_id": capture.get("work_id", ""),
                    "contract_gen": capture.get("contract_gen", 0),
                }
                command = [
                    "harness",
                    "ui",
                    "record-walkthrough" if is_evaluate else "record",
                    "--receipt",
                    receipt_id,
                    "--verdict",
                    "RESULT",
                    "--reviewer",
                    reviewer,
                    "--model",
                    model,
                ]
        if (
            dispatch_fields is None
            and not is_evaluate
            and targets
            and fp_now
            and not (force_visual or visual_receipt_id)
        ):
            dispatch_fields = {
                "kind": "review",
                "repo": fp_now.repo,
                "tree_sha": fp_now.tree_sha,
                "manifest_sha": receipts.review_manifest_sha(fp_now),
            }
            command = [
                "harness",
                "consult",
                *("./" + path for path in targets),
                "--record-verdict",
                "RESULT",
                "--reviewer-provider",
                reviewer,
                "--reviewer-model",
                model,
            ]
            outcomes = "pass or changes_requested"
        if command:
            command.extend(["--reviewer-run-id", "RUN_ID"])
            _add_line(
                "Replace RUN_ID with the ID of your own run. Identity is self-declared."
            )
            _add_line(
                f"Record your verdict from your own reviewer thread. Replace RESULT with {outcomes}."
            )
            _add_line(f"`{shlex.join(command)} --dispatch-id ")

    brief = "\n".join(brief_lines)
    brief_for_scan = "\n".join(scan_lines)
    if is_evaluate:
        delegate_title = f"Independent evaluation ({pick['reviewer_provider']}): {eff_work_id or ws.name}"
    elif is_second_opinion and topic.strip():
        delegate_title = (
            f"Second opinion ({pick['reviewer_provider']}): {topic.strip()[:50]}"
        )
    else:
        delegate_title = (
            f"Cross-provider review ({pick['reviewer_provider']}): {ws.name}"
        )

    # Full outbound leak gate:
    # 1. Scan `delegate_title` and `brief_for_scan` with ALL patterns (including `path.home`).
    # 2. Also scan the unmasked `brief` with ALL non-`path.home` patterns (secrets + denylist)
    #    so nothing secret or denylisted can ever hide inside a masked path!
    active_ruleset = ruleset if ruleset is not None else leak.Ruleset.local()
    for field_name, field_text, ignore_home in (
        ("consult-title", delegate_title, False),
        ("consult-brief", brief_for_scan, False),
        ("consult-brief", brief, True),
    ):
        if not field_text:
            continue
        scan_res = leak.scan_text(active_ruleset, field_text, path=field_name)
        if scan_res.hits:
            for h in scan_res.hits:
                if ignore_home and h.pattern_id == "path.home":
                    continue
                hit_d = {
                    "path": h.path,
                    "line": h.line,
                    "col": h.col,
                    "pattern": h.pattern_id,
                }
                if hit_d not in leak_hits:
                    leak_hits.append(hit_d)

    if leak_hits:
        delegate_title = f"Consult blocked ({pick['reviewer_provider']}): {len(leak_hits)} leak hit(s)"
        brief = (
            f"Consult brief suppressed: {len(leak_hits)} outbound leak/secret hit(s) detected. "
            "Fix or redact sensitive terms before delegating."
        )

    elif dispatch_fields is not None:
        dispatch_record = receipts.create_review_dispatch(
            config,
            ws,
            actor,
            # An evaluation is issued by the caller, who is excluded by its IDs on
            # whatever host it runs. Its author is read from the capture.
            author_provider=(
                normalize_provider(author_provider)
                if author_provider.strip()
                else actor.provider
            )
            if is_evaluate
            else pick["author_provider"],
            author_model=detect_author_model(env, explicit=author_model)
            if is_evaluate
            else str(pick.get("author_model", "")),
            target_provider=pick["reviewer_provider"],
            target_model=pick["reviewer_model"],
            **dispatch_fields,
        )
        brief += f"{dispatch_record['dispatch_id']}`"
    elif is_evaluate:
        raise HarnessError("review_dispatch_incomplete")
    elif not is_second_opinion:
        brief += (
            "\nAdvisory only. No assignment could be bound to this author and evidence."
        )

    if item_evaluation is not None and judged:
        ui_policy = ui_proof.load_ui_policy(ws)
        item_evaluation = _counts_at_the_close(
            config,
            ws,
            item_evaluation,
            judged,
            targets,
            screenshots=pictures
            or (dispatch_fields is not None and dispatch_fields["kind"] != "review"),
            given=fp_now.repo_trees if dispatch_record and fp_now else None,
            unbound="The brief was withheld by the leak screen."
            if leak_hits
            else "The reviewer is of the model family of whoever asks. A thread of"
            " another family can ask for it."
            if receipts.resolve_model_families(
                pick["author_provider"], model=str(pick.get("author_model", ""))
            )
            else "The model family of whoever asks is not known. Name your model:"
            " `--author-model <model>`.",
            walkthrough_required=bool(
                ui_policy.require_walkthrough or ui_policy.require_evaluator
            ),
        )

    delegate_payload = {
        "role": "review" if not is_second_opinion else "research",
        "mode": "async",
        "target": pick["target"],
        "title": delegate_title,
        "task": "" if leak_hits else brief,
    }

    telemetry.record(
        config,
        ws,
        actor,
        "consult_routed",
        ok=not leak_hits,
        count=len(targets),
        meta={
            "mode": mode,
            "author_provider": pick["author_provider"],
            "reviewer_provider": pick["reviewer_provider"],
            "reviewer_model": pick["reviewer_model"],
            "cross_provider": pick["cross_provider"],
            "high_risk_count": len(high_risk),
            "arch_docs": len(arch_docs),
            "callers": len(callers),
        },
    )

    return {
        "ok": not leak_hits,
        "workspace": str(ws),
        "mode": mode,
        "targets": targets,
        "high_risk_paths": high_risk,
        "leak_hits": leak_hits,
        "selection": pick,
        "context": review_ctx,
        "visual_proof": visual_ctx,
        "walkthrough_proof": walkthrough_ctx,
        "dispatch": dispatch_record,
        "dispatch_id": dispatch_record["dispatch_id"] if dispatch_record else "",
        "walkthrough_receipt_id": wt_rec["walkthrough_id"] if wt_rec else "",
        "item_evaluation": item_evaluation,
        "delegate_task": delegate_payload,
        "brief": brief,
    }


def record_review_outcome(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    raw_paths: Sequence[str] = (),
    author_provider: str = "",
    reviewer_provider: str,
    reviewer_model: str = "",
    verdict: str = "pass",
    summary: str = "",
    author_thread: str = "",
    reviewer_thread: str = "",
    reviewer_run_id: str = "",
    dispatch_id: str = "",
    require_independent: bool = False,
    env: Mapping[str, str] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Record a review receipt binding author_provider, reviewer_provider, and independent run/dispatch identity."""
    ws = workspace.resolve()
    if raw_paths:
        targets = sorted({p for r in raw_paths for p in receipts.paths_given(ws, r)})
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = radar.owned_paths(claims, radar.actor_ids(actor))
    fp = receipts.compute_tree_fingerprint(ws, targets)
    # A dispatched review runs in the reviewer's environment; the author's
    # identity is pinned in the assignment. Without a dispatch, never fabricate
    # the reviewer's own runtime provider as the author when `--author-provider`
    # was omitted!
    reviewer = normalize_provider(reviewer_provider)
    if dispatch_id.strip():
        author = normalize_provider(author_provider) if author_provider.strip() else ""
    elif author_provider.strip():
        author = normalize_provider(author_provider)
    else:
        detected = detect_author_provider(env)
        author = (
            "unknown"
            if detected != "unknown" and receipts.same_host(detected, reviewer)
            else detected
        )
    rec = receipts.save_review_receipt(
        config,
        ws,
        actor,
        fingerprint=fp,
        author_provider=author,
        reviewer_provider=reviewer,
        reviewer_model=reviewer_model,
        verdict=verdict,
        summary=summary,
        author_thread=author_thread,
        reviewer_thread=reviewer_thread,
        reviewer_run_id=reviewer_run_id,
        dispatch_id=dispatch_id,
        require_independent=require_independent,
        targets=targets,
        now=now,
    )
    telemetry.record(
        config,
        ws,
        actor,
        "review_recorded",
        ok=(verdict == "pass"),
        meta={
            "review_id": rec["review_id"],
            "author_provider": rec["author_provider"],
            "reviewer_provider": reviewer,
            "reviewer_model": reviewer_model,
            "cross_provider": rec["cross_provider"],
            "authenticated": rec.get("authenticated", False),
            "verdict": verdict,
        },
        now=now,
    )
    return rec
