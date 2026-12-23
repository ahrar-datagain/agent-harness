"""Read the jobs of one GitHub Actions attempt. Logs can only explain a failure."""

import hashlib
import json
import re
import subprocess
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, BinaryIO, cast
from urllib.parse import quote

from harness_core import credential_text, leak, parity, processes, work
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Rules = list[tuple[str, int]] | None  # None only for the explicit plan refusal.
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
    repo: Path, endpoint: str, status: int, headers: bytes, body: bytes, *, first: bool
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
            # A private repository and a missing attempt can both give 404.
            api(repo, root)
            run = re.search(r"/runs/(\d+)/attempts/(\d+)", endpoint)
            item = (
                f"run {run[1]}, attempt {run[2]}"
                if run
                else "branch rules"
                if rules
                else "check suite"
            )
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
    else:
        code, reason = "unavailable", "GitHub is unavailable. Retry the same attempt."
    return work.LocalRefusal(
        "candidate_github_" + code,
        f"{reason} (HTTP {status})",
        detail={"http_status": status},
    )


def _responses(repo: Path, endpoint: str, raw: bytes, pages: bool) -> bytes:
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
                repo, endpoint, status, headers, body, first=len(blocks) == 1
            )
        more = re.search(rb'(?im)^link:.*rel="next"', headers)
        _require(bool(more) == (len(bodies) + 1 < len(blocks)))
        bodies.append(body)
    if pages:
        return b"[" + b",".join(bodies) + b"]"
    _require(len(bodies) == 1)
    return bodies[0]


def api(
    repo: Path, endpoint: str, *, pages: bool = False, output: BinaryIO | None = None
) -> bytes:
    args = ["gh", "api", "--hostname", "github.com", "--method", "GET"]
    if output is None:
        args.append("--include")
    if pages:
        args.append("--paginate")
    try:
        with subprocess.Popen(
            [*args, endpoint],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=output or subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            try:
                raw, diagnostic = proc.communicate(timeout=60)
                if output is not None:
                    if proc.returncode:
                        raise HarnessError("candidate_github_unavailable")
                    return b""
                if raw:
                    data = _responses(repo, endpoint, raw, pages)
                    if proc.returncode == 0:
                        return data
                if b"gh auth login" in diagnostic or b"GH_TOKEN" in diagnostic:
                    raise work.LocalRefusal(
                        "candidate_github_sign_in",
                        "Sign in to GitHub for this checkout, then retry.",
                    )
            finally:
                processes.finish_group(proc)
    except OSError:
        raise work.LocalRefusal(
            "candidate_github_cli", "Could not start the GitHub CLI in this checkout."
        ) from None
    except subprocess.TimeoutExpired:
        raise work.LocalRefusal(
            "candidate_github_timeout",
            "GitHub request timed out. Check the network and retry.",
        ) from None
    raise work.LocalRefusal(
        "candidate_github_network",
        "GitHub request failed. Check the network and retry.",
    )


def _pages(repo: Path, path: str) -> list[Any]:
    data = json.loads(api(repo, path + "?per_page=100", pages=True))
    _require(type(data) is list and bool(data))
    return data


def required(repo: Path, slug: str, line: str) -> Rules:
    branch = line.removeprefix("refs/remotes/").partition("/")[2]
    try:
        pages = _pages(repo, f"repos/{slug}/rules/branches/{quote(branch, safe='')}")
    except HarnessError as exc:
        if exc.code != "candidate_github_plan":
            raise
        return None
    checks: set[tuple[str, int]] = set()
    for page in pages:
        _require(type(page) is list)
        for rule in cast(list[Row], page):
            if rule["type"] == "required_status_checks":
                rules = rule["parameters"]["required_status_checks"]
                _require(type(rules) is list)
                for spec in cast(list[Row], rules):
                    name = spec["context"]
                    app = spec.get("integration_id")
                    _require(
                        type(name) is str
                        and bool(name)
                        and (app is None or type(app) is int)
                    )
                    checks.add((name, app or 0))
    # Two rules can constrain the same context. An unscoped rule accepts
    # the stricter one, but one job cannot come from two different apps.
    by_context: dict[str, int] = {}
    for name, app in sorted(checks):
        previous = by_context.get(name, 0)
        _require(previous <= 0 or previous == app)
        by_context[name] = max(app, previous)
    return sorted(by_context.items())


def _safe(text: str, rules: leak.Ruleset) -> str:
    if (
        not text.isprintable()
        or credential_text.find(text)
        or leak.scan_text(rules, text, path="candidate").hits
    ):
        return "[withheld]"
    return text


def _failures(archive: zipfile.ZipFile, rules: leak.Ruleset) -> Iterator[Row]:
    for entry in archive.infolist():
        if not entry.filename.endswith(".txt"):
            continue
        with archive.open(entry) as stream:
            for raw in stream:
                text = re.sub(
                    r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace")
                ).strip()
                summary = re.match(
                    r"^(?:\d{4}-\d\d-\d\dT\S+ +)?(FAILED|ERROR) +(.+)$", text
                )
                if summary:
                    phase, detail = summary.groups()
                    node, _, reason = detail.partition(" - ")
                    if "::" in node:
                        yield {
                            "id": digest([phase, node, reason]),
                            "test": _safe(node, rules),
                            "phase": phase,
                            "reason": _safe(reason, rules),
                        }


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _logs(repo: Path, endpoint: str, rules: leak.Ruleset) -> tuple[str, list[Row]]:
    try:
        with TemporaryFile() as logs:
            api(repo, endpoint + "/logs", output=logs)
            with zipfile.ZipFile(logs) as archive:
                failures = {f["id"]: f for f in _failures(archive, rules)}
        return ("available" if failures else "no test names", list(failures.values()))
    except (
        OSError,
        HarnessError,
        zipfile.BadZipFile,
        RuntimeError,
        EOFError,
        ValueError,
    ):
        return "unavailable", []


def _jobs(
    repo: Path, endpoint: str, run: int, attempt: int, tip: str
) -> dict[str, Row]:
    jobs: dict[str, Row] = {}
    ids: set[int] = set()
    total = None
    for page in _pages(repo, endpoint + "/jobs"):
        if total is None:
            total = page["total_count"]
        _require(
            type(total) is int
            and page["total_count"] == total
            and type(page["jobs"]) is list
        )
        for job in page["jobs"]:
            name = job["name"]
            _require(
                type(name) is str
                and bool(name)
                and name not in jobs
                and type(job["id"]) is int
                and job["id"] not in ids
            )
            _require(
                job["run_id"] == run
                and job.get("run_attempt", attempt) == attempt
                and job["head_sha"] == tip
            )
            ids.add(job["id"])
            jobs[name] = job
    _require(total == len(ids))
    return jobs


def _read(
    repo: Path, line: str, tip: str, run: int, attempt: int, rules: leak.Ruleset
) -> Row:
    _require(0 < run <= 2**63 - 1 and 0 < attempt <= 2**63 - 1)
    slug = repository(repo, line)
    root = f"repos/{slug}"
    endpoint = f"{root}/actions/runs/{run}/attempts/{attempt}"
    info = json.loads(api(repo, endpoint))
    if (
        info["id"] != run
        or info["run_attempt"] != attempt
        or info["head_sha"] != tip
        or any(
            info[key]["full_name"].lower() != slug
            for key in ("repository", "head_repository")
        )
    ):
        raise work.LocalRefusal(
            "candidate_wrong_run",
            "GitHub did not confirm the requested repository, commit and attempt.",
        )
    started = datetime.fromisoformat(info.get("run_started_at") or info["created_at"])
    _require(started.tzinfo is not None)
    jobs = _jobs(repo, endpoint, run, attempt, tip)
    required_checks = required(repo, slug, line)
    checks = required_checks or []
    app = 0
    if any(ident > 0 for _, ident in checks):
        suite = json.loads(api(repo, f"{root}/check-suites/{info['check_suite_id']}"))
        _require(suite["id"] == info["check_suite_id"] and suite["head_sha"] == tip)
        app = suite["app"]["id"]
    expected = checks or [(name, 0) for name in sorted(jobs)]
    results: dict[str, str] = {}
    for name, ident in expected:
        job = jobs.get(name)
        if not job or (ident > 0 and ident != app):
            outcome = "missing"
        elif job["status"] != "completed":
            outcome = "running"
        else:
            outcome = job["conclusion"] or "incomplete"
        results[name] = outcome
    done = info["status"] == "completed"
    states = set(results.values())
    if states.intersection(
        {"failure", "timed_out", "action_required", "startup_failure"}
    ):
        state = "failed"
    elif not done:
        state = "running"
    elif info["conclusion"] in ("cancelled", "timed_out", "stale", None):
        state = "incomplete"
    elif (
        states == {"success"}
        if checks
        else "success" in states
        and states <= {"success", "skipped"}
        and info["conclusion"] == "success"
    ):
        state = "passed"
    else:
        state = "incomplete"
    job_list = [
        {"name": _safe(name, rules), "result": status}
        for name, status in results.items()
    ]
    log_state, failures = (
        _logs(repo, endpoint, rules) if state == "failed" else ("not needed", [])
    )
    return dict(
        repository=slug,
        tip=tip,
        run=run,
        attempt=attempt,
        workflow=info["workflow_id"],
        started=started.astimezone(UTC).isoformat(timespec="microseconds"),
        url=f"https://github.com/{slug}/actions/runs/{run}/attempts/{attempt}",
        jobs=job_list,
        state=state,
        terminal=done,
        logs=log_state,
        failures=failures,
        policy=digest(checks),
        checks=digest(expected),
        fallback=not checks,
        plan_limited=required_checks is None,
    )


def read(
    repo: Path, line: str, tip: str, run: int, attempt: int, rules: leak.Ruleset
) -> Row:
    try:
        return _read(repo, line, tip, run, attempt, rules)
    except ValueError, TypeError, KeyError, AttributeError, IndexError:
        raise HarnessError("candidate_github_invalid") from None
