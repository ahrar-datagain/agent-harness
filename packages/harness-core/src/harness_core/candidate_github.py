"""Live branch requirements and latest check runs for pinned commits."""

import json
import re
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from harness_core import credential_text, leak, parity, processes, work
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Rules = dict[str, int]
_RULES_DOC = "https://docs.github.com/rest/repos/rules#get-rules-for-a-branch"


def _require(ok: bool) -> None:
    if not ok:
        raise HarnessError("candidate_github_invalid")


def repository(repo: Path, line: str) -> str:
    """Only ask the GitHub repository behind the destination remote."""
    remote = line.removeprefix("refs/remotes/").partition("/")[0]
    url = parity.read(repo, "remote", "get-url", remote).decode().strip()
    match = re.fullmatch(
        r"(?:https://(?:[^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        url,
        re.ASCII | re.I,
    )
    if not match or any(x in (".", "..") for x in match[1].split("/")):
        raise work.LocalRefusal(
            "candidate_github_remote", "This line needs a GitHub remote."
        )
    return match[1].lower()


def _failure(
    repo: Path,
    endpoint: str,
    status: int,
    headers: bytes,
    body: bytes,
    *,
    first: bool,
    deadline: float,
) -> work.LocalRefusal:
    """Keep only the status and a diagnosis. Neither GitHub nor gh supplies display text."""
    root = "/".join(endpoint.split("/")[:3])
    slug = root.removeprefix("repos/")
    rules = endpoint.startswith(root + "/rules/branches/")
    try:
        payload: Row = json.loads(body)
    except ValueError:
        payload = {}
    if type(payload) is not dict:
        payload = {}
    message = str(payload.get("message", ""))
    if (
        status == 429
        or status == 403
        and (
            re.search(
                rb"(?im)^(?:retry-after:|x-ratelimit-remaining:\s*0\s*$)", headers
            )
            or "rate limit" in message.lower()
        )
    ):
        code, reason = (
            "rate_limit",
            "GitHub rate limit reached. Retry after the limit resets.",
        )
    elif status == 401:
        code, reason = "sign_in", "Sign in to GitHub for this checkout, then retry."
    elif status == 404:
        if endpoint == root:
            code, reason = (
                "access",
                f"The GitHub account for this checkout cannot access {slug}.",
            )
        else:
            api(repo, root, deadline=deadline)
            item = _operation(endpoint)
            code, reason = (
                "missing",
                f"Cannot read {item} in {slug}. Check the reference and permissions.",
            )
    elif status == 403:
        if (
            rules
            and first
            and message.startswith("Upgrade to GitHub")
            and payload.get("documentation_url") == _RULES_DOC
        ):
            code, reason = "plan", "This repository's plan has no branch rules."
        else:
            code, reason = (
                "forbidden",
                f"GitHub denied permission in {slug}. Check sign-in and access policy.",
            )
            if rules:
                reason += " The repository plan may also limit branch rules."
    elif (
        status == 422
        and "/check-runs" in endpoint
        and message.startswith("No commit found for SHA")
    ):
        tip = endpoint.split("/commits/")[1][:12]
        code, reason = "not_pushed", f"{tip} is not on GitHub yet. Push it for a trial."
    else:
        code, reason = "unavailable", "GitHub is unavailable. Retry the check."
    return work.LocalRefusal(
        "candidate_github_" + code,
        f"{reason} (HTTP {status})",
        detail={"http_status": status},
    )


def _responses(
    repo: Path, endpoint: str, raw: bytes, pages: bool, deadline: float
) -> bytes:
    """gh --include emits a separate status and header block for every page."""
    blocks = re.split(rb"\n(?=HTTP/)", raw.replace(b"\r\n", b"\n"))
    bodies: list[bytes] = []
    for block in blocks:
        headers, sep, body = block.partition(b"\n\n")
        match = re.match(rb"HTTP/[\d.]+ (\d{3})\b", headers)
        if not match or not sep:
            raise HarnessError("candidate_github_invalid")
        status = int(match[1])
        if status != 200:
            raise _failure(
                repo,
                endpoint,
                status,
                headers,
                body,
                first=len(blocks) == 1,
                deadline=deadline,
            )
        more = re.search(rb'(?im)^link:.*rel="next"', headers)
        _require(bool(more) == (len(bodies) + 1 < len(blocks)))
        bodies.append(body)
    if pages:
        return b"[" + b",".join(bodies) + b"]"
    _require(len(bodies) == 1)
    return bodies[0]


def _operation(endpoint: str) -> str:
    if "/rules/branches/" in endpoint:
        return "branch rules"
    if "/branches/" in endpoint:
        return "classic branch protection"
    if "/check-runs" in endpoint:
        return "latest checks for " + endpoint.split("/commits/")[1][:12]
    return "repository access"


def api(repo: Path, endpoint: str, *, deadline: float, pages: bool = False) -> bytes:
    args = ["gh", "api", "--hostname", "github.com", "--method", "GET", "--include"]
    if pages:
        args.append("--paginate")
        endpoint += ("&" if "?" in endpoint else "?") + "per_page=100"
    try:
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(args, 0)
        with subprocess.Popen(
            [*args, endpoint],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            try:
                raw, diagnostic = proc.communicate(
                    timeout=max(0, deadline - time.monotonic())
                )
            finally:
                processes.finish_group(proc)
        if raw:
            data = _responses(repo, endpoint, raw, pages, deadline)
            if proc.returncode == 0:
                return data
        if b"gh auth login" in diagnostic or b"GH_TOKEN" in diagnostic:
            raise work.LocalRefusal(
                "candidate_github_sign_in",
                "Sign in to GitHub for this checkout, then retry.",
            )
    except OSError:
        raise work.LocalRefusal(
            "candidate_github_cli", "Could not start the GitHub CLI in this checkout."
        ) from None
    except subprocess.TimeoutExpired:
        raise work.LocalRefusal(
            "candidate_github_timeout", f"Timed out waiting for {_operation(endpoint)}."
        ) from None
    raise work.LocalRefusal(
        "candidate_github_network",
        "GitHub request failed. Check the network and retry.",
    )


def _safe(text: str, rules: leak.Ruleset) -> str:
    if (
        not text.isprintable()
        or credential_text.find(text)
        or leak.scan_text(rules, text, path="candidate").hits
    ):
        return "[withheld]"
    return text


def _list(value: object) -> list[Any]:
    _require(type(value) is list)
    return cast(list[Any], value)


def _add(checks: Rules, name: str, app: int | None = None) -> None:
    _require(
        type(name) is str and bool(name.strip()) and (app is None or type(app) is int)
    )
    # A name alone must never lose a GitHub requirement for a particular app.
    required = max(app or 0, 0)
    prior = checks.get(name, 0)
    _require(not (required and prior) or prior == required)
    checks[name] = prior or required


def required(
    repo: Path,
    slug: str,
    line: str,
    base: str,
    additional: list[str],
    rules: leak.Ruleset,
    deadline: float,
) -> tuple[Rules, Row]:
    branch = quote(line.removeprefix("refs/remotes/").partition("/")[2], safe="")
    checks: Rules = {}
    limited = False
    admission: set[str] = set()
    try:
        pages = _list(
            json.loads(
                api(
                    repo,
                    f"repos/{slug}/rules/branches/{branch}",
                    deadline=deadline,
                    pages=True,
                )
            )
        )
        _require(bool(pages))
    except HarnessError as exc:
        if exc.code != "candidate_github_plan":
            raise
        pages = []
        limited = True
    for page in pages:
        for rule in _list(page):
            kind = rule["type"]
            if kind == "required_status_checks":
                for spec in _list(rule["parameters"]["required_status_checks"]):
                    _add(checks, spec["context"], spec.get("integration_id"))
            elif kind in (
                "pull_request",
                "required_linear_history",
                "required_signatures",
            ):
                admission.add(kind)
            elif kind not in ("creation", "update", "deletion", "non_fast_forward"):
                raise work.LocalRefusal(
                    "candidate_rule_unsupported",
                    f"The branch requires {_safe(kind, rules)}. This command cannot confirm that requirement.",
                )
    # Classic protection is separate from rulesets. A failure to read it
    # cannot be treated as an empty list of checks.
    try:
        info = json.loads(
            api(repo, f"repos/{slug}/branches/{branch}", deadline=deadline)
        )
        if info["commit"]["sha"] != base:
            raise work.LocalRefusal(
                "candidate_base_moved",
                "The published line moved. Fetch and run harness candidate refresh.",
            )
        protection = info["protection"]["required_status_checks"]
        if "checks" not in protection and "contexts" not in protection:
            raise ValueError
        for spec in _list(protection.get("checks", [])):
            _add(checks, spec["context"], spec.get("app_id"))
        for name in _list(protection.get("contexts", [])):
            _add(checks, name)
    except work.LocalRefusal as exc:
        raise work.LocalRefusal(
            exc.code,
            "Cannot confirm classic branch protection. " + exc.said,
            detail=exc.detail,
        ) from None
    except ValueError, TypeError, KeyError, HarnessError:
        raise work.LocalRefusal(
            "candidate_protection_unknown", "Cannot confirm classic branch protection."
        ) from None
    settings_only = not checks
    for name in additional:
        _add(checks, name)
    if not checks:
        raise work.LocalRefusal(
            "candidate_checks_missing",
            ("This repository's plan has no branch rules. " if limited else "")
            + 'Nobody says which checks are required. On the published line add [candidate] with required_checks = ["NAME"] to .harness.toml.',
        )
    return checks, dict(
        plan_limited=limited, settings_only=settings_only, not_checked=sorted(admission)
    )


def read(
    repo: Path, slug: str, tip: str, checks: Rules, rules: leak.Ruleset, deadline: float
) -> Row:
    pages = _list(
        json.loads(
            api(
                repo,
                f"repos/{slug}/commits/{tip}/check-runs?filter=latest",
                deadline=deadline,
                pages=True,
            )
        )
    )
    _require(bool(pages))
    total = pages[0]["total_count"]
    seen: set[int] = set()
    grouped: dict[str, list[Row]] = defaultdict(list)
    other: list[Row] = []
    for page in pages:
        _require(type(total) is int and page["total_count"] == total)
        for run in _list(page["check_runs"]):
            ident = run["id"]
            _require(
                type(ident) is int
                and ident > 0
                and ident not in seen
                and run["head_sha"] == tip
            )
            seen.add(ident)
            name = run["name"]
            _require(type(name) is str and bool(name))
            state = run["conclusion"] if run["status"] == "completed" else "running"
            if state not in (
                "success",
                "skipped",
                "failure",
                "cancelled",
                "running",
                "timed_out",
                "neutral",
                "action_required",
                "stale",
                "startup_failure",
            ):
                state = "incomplete"
            row = dict(
                name=_safe(name, rules),
                result=state,
                url=f"https://github.com/{slug}/runs/{ident}",
            )
            if name in checks and (
                not checks[name] or run["app"]["id"] == checks[name]
            ):
                grouped[name].append(row)
            elif state in (
                "failure",
                "timed_out",
                "cancelled",
                "action_required",
                "startup_failure",
            ):
                other.append(row)
    _require(len(seen) == total)
    jobs: list[Row] = []
    for name in sorted(checks):
        rows = grouped[name]
        states = {row["result"] for row in rows}
        if not rows:
            outcome = "missing"
        elif states <= {"success", "skipped"}:
            outcome = "success" if "success" in states else "skipped"
        elif states.intersection(
            {"failure", "timed_out", "action_required", "startup_failure", "cancelled"}
        ):
            outcome = "failed"
        elif "running" in states:
            outcome = "running"
        else:
            outcome = "incomplete"
        jobs.append(dict(name=_safe(name, rules), result=outcome, runs=rows))
    outcomes = {job["result"] for job in jobs}
    state = (
        "passed"
        if outcomes == {"success"}
        else "failed"
        if "failed" in outcomes
        else "running"
        if "running" in outcomes
        else "incomplete"
    )
    return dict(state=state, tip=tip, jobs=jobs, other=other)
