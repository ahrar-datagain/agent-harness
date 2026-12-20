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
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, cast

from harness_core import leak, paths, radar, receipts, telemetry, verify, work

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
    model: str
    options: dict[str, Any]
    driverKind: str = ""

    def delegate_target(self) -> dict[str, Any]:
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


DEFAULT_ALLOWED_MODELS: Final[tuple[ModelSpec, ...]] = (
    ModelSpec(
        provider="codex",
        providerInstanceId="codex",
        model="gpt-5.4",
        options={"reasoningEffort": "high"},
    ),
    ModelSpec(
        provider="claudeAgent",
        providerInstanceId="claudeAgent",
        model="claude-opus-4-6",
        options={"effort": "high"},
    ),
    ModelSpec(
        provider="antigravity",
        providerInstanceId="antigravity",
        model="gemini-3.1-pro",
        options={"effort": "high"},
    ),
)


@dataclass(frozen=True)
class ReviewPolicy:
    cross_provider_review: bool
    allowed_models: tuple[ModelSpec, ...]
    high_risk_paths: tuple[str, ...]
    source: str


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


def _parse_model_spec(raw: Mapping[str, Any]) -> ModelSpec | None:
    raw_prov = str(
        raw.get("provider")
        or raw.get("providerInstanceId")
        or raw.get("driverKind")
        or ""
    ).strip()
    model = str(raw.get("model") or "").strip()
    if not raw_prov or not model:
        return None
    prov = normalize_provider(raw_prov)
    inst = str(raw.get("providerInstanceId") or prov).strip()
    driver = str(raw.get("driverKind") or "").strip()
    opts_raw = raw.get("options")
    opts = dict(cast(dict[str, Any], opts_raw)) if isinstance(opts_raw, dict) else {}
    return ModelSpec(
        provider=prov,
        providerInstanceId=inst,
        model=model,
        options=opts,
        driverKind=driver,
    )


def load_policy(workspace: Path) -> ReviewPolicy:
    """Load workspace review/consult policy from `.harness.toml` (`[review]`/`[consult]`) or `.harness-review.json`."""
    ws = workspace.resolve()
    canon = radar.canonical_workspace(ws)
    candidates: list[Path] = []
    for base in (ws, canon):
        for fname in (".harness.toml", ".harness-review.json"):
            cand = base / fname
            if cand not in candidates:
                candidates.append(cand)

    merged: dict[str, Any] = {}
    source = "default"
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            if cand.suffix == ".toml":
                raw = tomllib.loads(cand.read_text(encoding="utf-8"))
                found = False
                for sec_name in ("review", "consult"):
                    sub = raw.get(sec_name)
                    if isinstance(sub, dict):
                        merged.update(cast(dict[str, Any], sub))
                        found = True
                if found:
                    source = cand.name
                    break
            else:
                raw_json = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(raw_json, dict):
                    merged.update(cast(dict[str, Any], raw_json))
                    source = cand.name
                    break
        except OSError, ValueError:
            continue

    cross = bool(merged.get("cross_provider_review", True))
    raw_models = merged.get("allowed_models")
    models: list[ModelSpec] = []
    if isinstance(raw_models, list):
        for entry in cast(list[Any], raw_models):
            if isinstance(entry, dict):
                spec = _parse_model_spec(cast(dict[str, Any], entry))
                if spec is not None:
                    models.append(spec)
    allowed = tuple(models) if models else DEFAULT_ALLOWED_MODELS

    raw_hr = merged.get("high_risk_paths")
    if isinstance(raw_hr, list):
        hr = tuple(
            str(x).strip()
            for x in cast(list[Any], raw_hr)
            if isinstance(x, str) and x.strip()
        )
    else:
        hr = DEFAULT_HIGH_RISK_PATHS

    return ReviewPolicy(
        cross_provider_review=cross,
        allowed_models=allowed,
        high_risk_paths=hr or DEFAULT_HIGH_RISK_PATHS,
        source=source,
    )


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


def pick_reviewer_target(
    workspace: Path,
    *,
    author_provider: str = "",
    prefer_provider: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Pick a concrete opposite-provider `delegate_task` target honoring the workspace allowlist."""
    policy = load_policy(workspace)
    author = detect_author_provider(env, explicit=author_provider)
    prefer = normalize_provider(prefer_provider) if prefer_provider.strip() else ""

    opposite = [m for m in policy.allowed_models if m.provider != author]
    chosen: ModelSpec | None = None
    same_provider_fallback = False

    if prefer and prefer != "unknown":
        # Honor explicit preference only if it is allowed and (when cross_provider_review is on) differs from author.
        pool = (
            opposite
            if (policy.cross_provider_review and opposite)
            else list(policy.allowed_models)
        )
        for m in pool:
            if m.provider == prefer:
                chosen = m
                break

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
        chosen = policy.allowed_models[0]
        same_provider_fallback = chosen.provider == author

    cross_ok = chosen.provider != author and author != "unknown"
    warning = ""
    if same_provider_fallback:
        warning = (
            f"Workspace allowlist only contains author's provider ({author}); "
            "add another provider in `.harness.toml` [[review.allowed_models]] for true cross-provider review."
        )

    return {
        "author_provider": author,
        "reviewer_provider": chosen.provider,
        "reviewer_model": chosen.model,
        "cross_provider": cross_ok or (author == "unknown"),
        "same_provider_fallback": same_provider_fallback,
        "policy_source": policy.source,
        "target": chosen.delegate_target(),
        "alternates": [m.delegate_target() for m in opposite if m != chosen],
        "warning": warning,
    }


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
                check=False,
            )
            if br.returncode == 0:
                branch = br.stdout.strip()
            lg = subprocess.run(
                ["git", "-C", str(repo), "log", "-n", "5", "--oneline"],
                capture_output=True,
                text=True,
                timeout=2,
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
    seen_tests: set[str] = set()

    for repo, repo_paths in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
        py_files = [p for p in repo_paths if p.endswith(".py")]
        if py_files:
            for mt in verify.discover_mapped_python_tests(repo, py_files):
                full_rel = prefix + mt
                if full_rel not in seen_tests:
                    seen_tests.add(full_rel)
                    mapped_tests.append(full_rel)

        # Also detect adjacent TS/JS test files (`foo.ts` -> `foo.test.ts` / `foo.spec.ts`)
        for rp in repo_paths:
            p = Path(rp)
            if p.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
                if ".test." in p.name or ".spec." in p.name:
                    full_rel = prefix + rp
                    if full_rel not in seen_tests:
                        seen_tests.add(full_rel)
                        mapped_tests.append(full_rel)
                    continue
                for ext in (f".test{p.suffix}", f".spec{p.suffix}"):
                    cand = repo / p.parent / f"{p.stem}{ext}"
                    if cand.is_file():
                        full_rel = cand.resolve().relative_to(ws).as_posix()
                        if full_rel not in seen_tests:
                            seen_tests.add(full_rel)
                            mapped_tests.append(full_rel)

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


def gather_review_context(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    targets: Sequence[str] = (),
    *,
    ruleset: leak.Ruleset | None = None,
    max_doc_chars: int = 3_500,
) -> dict[str, Any]:
    """Gather codebase, architecture docs, work-item intent, callers, and tests for grounded reviews."""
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

    active_work = work.read_active_for_thread(config, ws, actor.thread_id)
    work_ctx: dict[str, Any] | None = None
    if active_work is not None:
        title = str(active_work.get("title") or "")
        if ruleset is not None and title:
            if leak.scan_text(ruleset, title, path="work-item").hits:
                title = "(redacted: matched leak rule)"
        work_ctx = {
            "id": str(active_work.get("colophon_key") or active_work.get("id") or ""),
            "title": title,
            "status": str(active_work.get("status") or ""),
            "branch": str(active_work.get("branch") or ""),
        }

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
        "active_work": work_ctx,
        "callers": callers,
        "mapped_tests": mapped_tests,
    }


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
    prefer_provider: str = "",
    ruleset: leak.Ruleset | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Select opposite-provider reviewer target + build a context-rich, architecture-grounded brief & `delegate_task` payload."""
    ws = workspace.resolve()
    policy = load_policy(ws)
    pick = pick_reviewer_target(
        ws,
        author_provider=author_provider,
        prefer_provider=prefer_provider,
        env=env,
    )

    if raw_paths:
        targets = sorted(
            {
                p
                for raw in raw_paths
                if (p := radar.normalize_claim_path(ws, raw)) is not None
            }
        )
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = sorted(c.path for c in claims if c.thread_id == actor.thread_id)

    high_risk = match_high_risk_paths(targets, policy)
    review_ctx = gather_review_context(config, ws, actor, targets, ruleset=ruleset)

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
    if targets:
        lc = radar.land_check(
            config,
            ws,
            actor,
            targets,
            ruleset=ruleset,
            include_sensors=True,
            review_packet=True,
        )
        lc_leaks = cast(list[dict[str, Any]], lc.get("leak_hits", []))
        leak_hits.extend(lc_leaks)
        if not lc_leaks:
            review_packet_text = radar.build_review_packet(ws, lc, context=review_ctx)

    is_second_opinion = mode == "second-opinion"
    brief_lines = [
        f"# Cross-Provider {'Second Opinion' if is_second_opinion else 'Architecture-Aware Review'} Brief",
        "",
        f"- Role: read-only {'second-opinion consultant' if is_second_opinion else 'independent reviewer'} (do not edit files).",
        f"- Author provider: `{pick['author_provider']}` -> Reviewer provider: `{pick['reviewer_provider']}` (`{pick['reviewer_model']}`).",
        f"- Workspace (full read-only codebase & architecture access): `{review_ctx['workspace_root']}`",
    ]
    repos_info = cast(list[dict[str, Any]], review_ctx["repos"])
    if repos_info:
        repo_summaries = [
            f"`{r['name']}` ({r['branch']}@{r['head']})"
            if r["head"]
            else f"`{r['name']}` ({r['branch']})"
            for r in repos_info
        ]
        brief_lines.append("- Repositories: " + ", ".join(repo_summaries))
    active_work = cast(dict[str, Any] | None, review_ctx.get("active_work"))
    if active_work:
        brief_lines.append(
            f"- Active Work Item: `{active_work['id']}` [{active_work['status']}] — {active_work['title']}"
        )
    if topic.strip():
        brief_lines.append(f"- Question / Focus: {topic.strip()}")
    if high_risk:
        brief_lines.append(
            f"- High-risk paths touched ({len(high_risk)}): "
            + ", ".join(f"`{p}`" for p in high_risk[:6])
        )

    if clean_context:
        brief_lines.extend(["", "## Goal & System Context", clean_context])

    brief_lines.extend(
        [
            "",
            "## Codebase & Architecture Access (Read Before Judging)",
            f"- You have full read-only access to `{review_ctx['workspace_root']}` — do NOT evaluate the diff in isolation.",
            "- Inspect the architecture docs, full modified modules, surrounding callers, schemas/contracts, and tests directly in the workspace.",
            "- Stay independent of author claims: verify requirements, architectural invariants, edge cases, concurrency, scale (1 vs 1,000 items), and security/tenant isolation directly in code.",
            "- Cite exact `file:line` for every finding. Separate confirmed defects from architectural trade-offs and open questions.",
        ]
    )

    arch_docs = cast(list[str], review_ctx["architecture_docs"])
    if arch_docs:
        brief_lines.append("")
        brief_lines.append("## Architecture & Repository Docs")
        brief_lines.append(
            "- Available docs: " + ", ".join(f"`{d}`" for d in arch_docs[:15])
        )
        primary_doc = str(review_ctx["primary_architecture_doc"] or "")
        excerpt = str(review_ctx["architecture_excerpt"] or "")
        if excerpt and primary_doc:
            brief_lines.append(f"\n### Excerpt from `{primary_doc}`")
            brief_lines.append(excerpt)
        elif review_ctx.get("architecture_excerpt_redacted") and primary_doc:
            brief_lines.append(
                f"- `{primary_doc}` excerpt omitted by leak filter; read it directly in the workspace."
            )

    callers = cast(list[str], review_ctx["callers"])
    mapped_tests = cast(list[str], review_ctx["mapped_tests"])
    if callers or mapped_tests:
        brief_lines.append("")
        brief_lines.append("## Surrounding Callers & Mapped Tests")
        if callers:
            brief_lines.append(
                "- Files referencing modified modules: "
                + ", ".join(f"`{c}`" for c in callers[:12])
            )
        if mapped_tests:
            brief_lines.append(
                "- Mapped test files: " + ", ".join(f"`{t}`" for t in mapped_tests[:12])
            )

    if repos_info and any(r.get("recent_commits") for r in repos_info):
        brief_lines.append("")
        brief_lines.append("## Recent Commit Context")
        for r in repos_info[:2]:
            for c in cast(list[str], r.get("recent_commits", []))[:5]:
                brief_lines.append(f"- `{r['name']}`: {c}")

    if review_packet_text:
        brief_lines.extend(["", review_packet_text])
    elif leak_hits:
        brief_lines.append(
            f"\n(Diff/context omitted: {len(leak_hits)} leak hit(s) detected — fix leaks before sharing.)"
        )

    brief = "\n".join(brief_lines)
    delegate_title = (
        f"Second opinion ({pick['reviewer_provider']}): {topic.strip()[:50]}"
        if is_second_opinion and topic.strip()
        else f"Cross-provider review ({pick['reviewer_provider']}): {ws.name}"
    )

    # Full outbound leak gate: screen the ENTIRE assembled title + brief (topic, context, commits, diff deletions, docs)!
    active_ruleset = ruleset if ruleset is not None else leak.Ruleset.local()
    for field_name, field_text in (
        ("consult-title", delegate_title),
        ("consult-brief", brief),
    ):
        if not field_text:
            continue
        scan_res = leak.scan_text(active_ruleset, field_text, path=field_name)
        if scan_res.hits:
            for h in scan_res.hits:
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
    env: Mapping[str, str] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Record a blind review receipt with author_provider vs reviewer_provider for land & stats gating."""
    ws = workspace.resolve()
    if raw_paths:
        targets = sorted(
            {
                p
                for raw in raw_paths
                if (p := radar.normalize_claim_path(ws, raw)) is not None
            }
        )
    else:
        claims, _ = radar.active_claims(config, ws)
        targets = sorted(c.path for c in claims if c.thread_id == actor.thread_id)
    fp = receipts.compute_tree_fingerprint(ws, targets)
    author = detect_author_provider(env, explicit=author_provider)
    reviewer = normalize_provider(reviewer_provider)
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
            "author_provider": author,
            "reviewer_provider": reviewer,
            "reviewer_model": reviewer_model,
            "cross_provider": rec["cross_provider"],
            "verdict": verdict,
        },
        now=now,
    )
    return rec
