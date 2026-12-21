"""Direct Colophon CLI ticket client with leak gating and workspace project discovery.

Uses the authenticated `colophon` CLI directly when signed in (zero manual `user.toml`
ceremony), falls back gracefully when offline or unauthenticated, and never hardcodes
private project keys or internal URLs in harness source.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, cast

from harness_core import fs, leak, radar, workspace_policy
from harness_core.errors import HarnessError

ISSUE_KEY_RE: Final = re.compile(r"\b([A-Z][A-Z0-9]{1,15}-[1-9][0-9]*)\b")
PROJECT_KEY_RE: Final = re.compile(r"^[A-Z][A-Z0-9]{1,15}$")
_TOKEN_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
_URL_RE: Final = re.compile(r"https?://[^\s<>'\"`)\]]+")
_SITE_ROW_RE: Final = re.compile(
    r"^(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]{0,127})\s+"
    r"(?P<visibility>public|unlisted|password|restricted|private)\s+"
    r"(?P<url>https?://\S+)\s*$"
)
REASON_MAX_CHARS: Final = 500
_REASON_SCAN_CHARS: Final = 4000
_ANSI_RE: Final = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class TicketCallError(HarnessError):
    """A ticket call that Colophon answered with a refusal.

    ``reason`` is Colophon's own answer after `ticket_reason` cleaned it. It stays out of ``detail``, where
    the value-free renderer redacts free text, so a command prints it on purpose and nothing prints it by accident.
    """

    reason: str = ""

    def __init__(self, code: str, reason: str = "") -> None:
        super().__init__(code)
        self.reason = reason


def ticket_reason(text: str, ruleset: leak.Ruleset | None = None) -> str:
    """Colophon's answer as one printable line: no control characters, bounded, withheld on a leak-screen hit.

    The answer can echo ticket text, so it passes the same screen as outbound text before anything shows or
    keeps it. The screen reads more than the part that is kept, so a cut cannot print half of a secret.
    """
    flat = "".join(ch if ch.isprintable() else " " for ch in _ANSI_RE.sub("", text))
    cleaned = " ".join(flat.split())[:_REASON_SCAN_CHARS]
    if cleaned[:6].lower() == "error:":
        cleaned = cleaned[6:].strip()
    if not cleaned:
        return ""
    try:
        rs = leak.Ruleset.local() if ruleset is None else ruleset
        hits = leak.scan_text(rs, cleaned, path="ticket_reason").hits
    except HarnessError, OSError:
        return "(withheld: the leak screen could not check Colophon's answer)"
    if hits:
        rules = ", ".join(sorted({h.pattern_id for h in hits})[:5])
        return f"(withheld: Colophon's answer matched leak rule {rules})"
    if len(cleaned) > REASON_MAX_CHARS:
        return cleaned[: REASON_MAX_CHARS - 1].rstrip() + "…"
    return cleaned


def _refused(
    code: str,
    proc: subprocess.CompletedProcess[str],
    ruleset: leak.Ruleset | None = None,
) -> TicketCallError:
    """The refusal as an error. Without a ruleset the built-in rules screen the reason; a caller that holds the
    workspace's rules screens it again with them before showing it (`ticket_reason` is safe to repeat)."""
    return TicketCallError(code, ticket_reason(proc.stderr or proc.stdout, ruleset))


@dataclass(frozen=True)
class ColophonStatus:
    available: bool
    authenticated: bool
    tickets_enabled: bool
    binary: str = ""
    workspace_id: str = ""
    workspace_subdomain: str = ""
    person_name: str = ""
    scopes: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_binary(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    env_bin = os.environ.get("HARNESS_COLOPHON_BIN", "").strip()
    if env_bin:
        return env_bin
    return shutil.which("colophon")


def _run_colophon(
    args: Sequence[str],
    *,
    binary: str | None = None,
    stdin_text: str | None = None,
    timeout: int = 15,
) -> subprocess.CompletedProcess[str]:
    exe = resolve_binary(binary)
    if not exe:
        raise HarnessError("colophon_not_installed")
    try:
        return subprocess.run(
            [exe, *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("colophon_timeout") from None
    except OSError:
        raise HarnessError("colophon_exec_failed") from None


def whoami(*, binary: str | None = None, timeout: int = 8) -> ColophonStatus:
    """Read-only probe of Colophon CLI sign-in and ticket scopes."""
    exe = resolve_binary(binary)
    if not exe:
        return ColophonStatus(
            available=False,
            authenticated=False,
            tickets_enabled=False,
            reason="colophon CLI not found on PATH",
        )
    try:
        proc = _run_colophon(["whoami", "--json"], binary=exe, timeout=timeout)
    except HarnessError as exc:
        return ColophonStatus(
            available=True,
            authenticated=False,
            tickets_enabled=False,
            binary=exe,
            reason=exc.code,
        )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        return ColophonStatus(
            available=True,
            authenticated=False,
            tickets_enabled=False,
            binary=exe,
            reason=(ticket_reason(err[0])[:140] if err else "") or "not signed in",
        )
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return ColophonStatus(
            available=True,
            authenticated=False,
            tickets_enabled=False,
            binary=exe,
            reason="invalid whoami JSON",
        )
    if not isinstance(raw, dict):
        return ColophonStatus(
            available=True,
            authenticated=False,
            tickets_enabled=False,
            binary=exe,
            reason="unexpected whoami payload",
        )
    typed = cast(dict[str, Any], raw)
    ws = cast(dict[str, Any], typed.get("workspace") or {})
    person = cast(dict[str, Any], typed.get("person") or {})
    raw_scopes: Any = typed.get("scopes") or []
    scopes = (
        tuple(str(s) for s in cast(list[Any], raw_scopes) if isinstance(s, str))
        if isinstance(raw_scopes, list)
        else ()
    )
    tickets_ok = "tickets" in scopes or isinstance(typed.get("tickets"), dict)
    return ColophonStatus(
        available=True,
        authenticated=True,
        tickets_enabled=tickets_ok,
        binary=exe,
        workspace_id=str(ws.get("id", "")),
        workspace_subdomain=str(ws.get("subdomain", "")),
        person_name=str(person.get("name", person.get("role", ""))),
        scopes=scopes,
        reason="" if tickets_ok else "signed in without tickets scope",
    )


def list_projects(
    *, binary: str | None = None, timeout: int = 10
) -> list[dict[str, str]]:
    """List accessible Colophon projects (handles both JSON and tabular CLI output).

    A refused listing raises `TicketCallError` with Colophon's reason; it is never an empty list.
    """
    proc = _run_colophon(["project", "list"], binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_project_list_failed", proc)
    text = proc.stdout.strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed: Any = json.loads(text)
            rows: list[Any] = (
                cast(list[Any], parsed)
                if isinstance(parsed, list)
                else cast(list[Any], cast(dict[str, Any], parsed).get("projects", []))
                if isinstance(parsed, dict)
                else []
            )
            out: list[dict[str, str]] = []
            for item in rows:
                if isinstance(item, dict):
                    d = cast(dict[str, Any], item)
                    key = str(d.get("key", "")).strip()
                    if key:
                        out.append(
                            {
                                "key": key,
                                "role": str(d.get("role", "")),
                                "name": str(d.get("name", key)),
                            }
                        )
            return out
        except ValueError:
            pass
    # Tabular output: "KEY   role   Name"
    projects: list[dict[str, str]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 2)
        if not parts:
            continue
        key = parts[0].strip()
        if not PROJECT_KEY_RE.fullmatch(key):
            continue
        role = parts[1].strip() if len(parts) >= 2 else ""
        name = parts[2].strip() if len(parts) >= 3 else key
        projects.append({"key": key, "role": role, "name": name})
    return projects


def read_workspace_config(workspace: Path) -> dict[str, Any]:
    """Read optional workspace work/colophon config from `.harness.toml` or `.harness-work.json`."""
    raw, path = workspace_policy.section_with_source(workspace, "work")
    if path is not None:
        for key, value in raw.items():
            if key not in {"project", "project_key", "colophon_project"}:
                raise workspace_policy.invalid(
                    path.name,
                    workspace_policy.section_key(workspace, "work", key),
                    "unknown_key",
                )
            if not isinstance(value, str) or not PROJECT_KEY_RE.fullmatch(
                value.strip().upper()
            ):
                raise workspace_policy.invalid(
                    path.name,
                    workspace_policy.section_key(workspace, "work", key),
                    "expected_project_key",
                )
        if len(raw) > 1:
            raise workspace_policy.invalid(path.name, "work.project", "duplicate_alias")
    return raw


def _name_tokens(text: str) -> set[str]:
    lowered = text.lower()
    parts = {tok for tok in _TOKEN_SPLIT_RE.split(lowered) if len(tok) >= 3}
    compact = _TOKEN_SPLIT_RE.sub("", lowered)
    if len(compact) >= 3:
        parts.add(compact)
    return parts


def discover_project(
    workspace: Path,
    *,
    explicit: str = "",
    saved: str = "",
    projects: Sequence[Mapping[str, str]] = (),
) -> tuple[str, str]:
    """Resolve Colophon project key via explicit flag > `.harness.toml` > saved DB > name auto-match."""
    if explicit.strip():
        return explicit.strip().upper(), "flag"
    ws_cfg = read_workspace_config(workspace)
    for key_field in ("project", "project_key", "colophon_project"):
        val = ws_cfg.get(key_field)
        if isinstance(val, str) and val.strip():
            return val.strip().upper(), "workspace_config"
    if saved.strip():
        return saved.strip().upper(), "saved"
    if projects:
        ws = workspace.resolve()
        canon = radar.canonical_workspace(ws)
        ws_tokens = _name_tokens(ws.name) | _name_tokens(canon.name)
        matches: list[str] = []
        for proj in projects:
            pkey = str(proj.get("key", "")).strip().upper()
            pname = str(proj.get("name", "")).strip()
            if not pkey:
                continue
            ptokens = _name_tokens(pkey) | _name_tokens(pname)
            if ws_tokens & ptokens:
                matches.append(pkey)
        if len(matches) == 1:
            return matches[0], "auto_matched"
    return "", "unconfigured"


def ensure_no_leaks(
    fields: Sequence[tuple[str, str]],
    ruleset: leak.Ruleset | None = None,
) -> None:
    """Block any outbound Colophon write containing secrets or private denylist hits."""
    rs = leak.Ruleset.local() if ruleset is None else ruleset
    all_hits: list[dict[str, Any]] = []
    for label, text in fields:
        if not text:
            continue
        res = leak.scan_text(rs, text, path=label)
        for h in res.hits:
            all_hits.append(
                {
                    "field": label,
                    "line": h.line,
                    "col": h.col,
                    "pattern": h.pattern_id,
                }
            )
    if all_hits:
        raise HarnessError(
            "work_leak_detected",
            detail={"hits": all_hits[:10]},
        )


def list_issues(
    project_key: str,
    *,
    tql: str = "",
    limit: int = 50,
    binary: str | None = None,
    timeout: int = 15,
) -> list[dict[str, Any]]:
    """Read-only listing of Colophon issues for a project.

    A refused listing raises `TicketCallError` with Colophon's reason; it is never an empty list.
    """
    args = ["issue", "list"]
    if tql.strip():
        args.append(tql.strip())
    else:
        args.extend(["--project", project_key])
    args.extend(["--limit", str(max(1, min(200, limit))), "--json"])
    proc = _run_colophon(args, binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_issue_list_failed", proc)
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return []
    if isinstance(raw, list):
        return [
            cast(dict[str, Any], item)
            for item in cast(list[Any], raw)
            if isinstance(item, dict)
        ]
    if isinstance(raw, dict):
        items = cast(dict[str, Any], raw).get("issues", [])
        if isinstance(items, list):
            return [
                cast(dict[str, Any], item)
                for item in cast(list[Any], items)
                if isinstance(item, dict)
            ]
    return []


def view_issue(
    issue_key: str,
    *,
    binary: str | None = None,
    timeout: int = 12,
) -> dict[str, Any] | None:
    """Read-only view of a single Colophon issue.

    A refused read raises `TicketCallError` with Colophon's reason; ``None`` only means the answer was not an issue.
    """
    proc = _run_colophon(
        ["issue", "view", issue_key, "--json"], binary=binary, timeout=timeout
    )
    if proc.returncode != 0:
        raise _refused("colophon_issue_view_failed", proc)
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return None
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else None


def _parse_json_or_key(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            raw = json.loads(stripped)
            if isinstance(raw, dict):
                return cast(dict[str, Any], raw)
        except ValueError:
            pass
    match = ISSUE_KEY_RE.search(stripped)
    return {"key": match.group(1)} if match else {"raw": stripped[:300]}


def create_issue(
    project_key: str,
    summary: str,
    *,
    issue_type: str = "",
    priority: str = "",
    description: str = "",
    labels: Sequence[str] = (),
    conversation: Mapping[str, Any] | None = None,
    idempotency_key: str = "",
    ruleset: leak.Ruleset | None = None,
    binary: str | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Create a Colophon issue after scanning summary & description for secrets/leaks."""
    clean_summary = " ".join(summary.split()).strip()
    if not clean_summary:
        raise HarnessError("work_summary_required")
    ensure_no_leaks(
        [("summary", clean_summary), ("description", description)],
        ruleset=ruleset,
    )
    args = ["issue", "create", "--project", project_key, "--summary", clean_summary]
    if issue_type.strip():
        args.extend(["--type", issue_type.strip()])
    if priority.strip():
        args.extend(["--priority", priority.strip()])
    clean_labels = [lb.strip() for lb in labels if lb.strip()]
    if clean_labels:
        args.extend(["--labels", ",".join(clean_labels)])
    if conversation:
        args.extend(
            ["--created-in", json.dumps(dict(conversation), separators=(",", ":"))]
        )
    if idempotency_key.strip():
        args.extend(["--idempotency-key", idempotency_key.strip()])

    cleanup = ExitStack()
    try:
        if description.strip():
            area = cleanup.enter_context(fs.temporary_area("harness-colophon-"))
            name = "description.md"
            area.write_new(name, description.encode())
            saved = area.info(name)
            if saved is None:
                raise HarnessError("file_identity_changed")
            cleanup.callback(area.remove_file, name, saved)
            args.extend(["--description-file", str(area.path / name)])
        proc = _run_colophon(args, binary=binary, timeout=timeout)
    finally:
        # A cleanup refusal must never turn a completed create into a retry.
        try:
            cleanup.close()
        except HarnessError, OSError:
            print("warning colophon_description_cleanup_failed", file=sys.stderr)
    if proc.returncode != 0:
        raise _refused("colophon_create_failed", proc, ruleset)
    parsed = _parse_json_or_key(proc.stdout)
    if not parsed.get("key"):
        raise TicketCallError(
            "colophon_create_no_key", ticket_reason(proc.stdout, ruleset)
        )
    return parsed


def comment_issue(
    issue_key: str,
    body: str,
    *,
    kind: str = "",
    idempotency_key: str = "",
    ruleset: leak.Ruleset | None = None,
    binary: str | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Post a leak-screened comment on a Colophon issue."""
    clean_body = body.strip()
    if not clean_body:
        raise HarnessError("work_comment_empty")
    ensure_no_leaks([("comment", clean_body)], ruleset=ruleset)
    args = ["issue", "comment", issue_key]
    if kind.strip():
        args.extend(["--kind", kind.strip()])
    if idempotency_key.strip():
        args.extend(["--idempotency-key", idempotency_key.strip()])
    proc = _run_colophon(
        args, binary=binary, stdin_text=clean_body + "\n", timeout=timeout
    )
    if proc.returncode != 0:
        raise _refused("colophon_comment_failed", proc, ruleset)
    return {"ok": True, "key": issue_key, **_parse_json_or_key(proc.stdout)}


def edit_issue(
    issue_key: str,
    *,
    sets: Mapping[str, str] | None = None,
    working_in: Mapping[str, Any] | str | None = None,
    if_version: int | None = None,
    idempotency_key: str = "",
    ruleset: leak.Ruleset | None = None,
    binary: str | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Edit fields or active working conversation on a Colophon issue (leak-screened)."""
    pairs = list((sets or {}).items())
    ensure_no_leaks([(f"field:{k}", str(v)) for k, v in pairs], ruleset=ruleset)
    args = ["issue", "edit", issue_key]
    for k, v in pairs:
        args.extend(["--set", f"{k}={v}"])
    if working_in == "clear":
        args.extend(["--working-in", "clear"])
    elif isinstance(working_in, Mapping):
        args.extend(
            ["--working-in", json.dumps(dict(working_in), separators=(",", ":"))]
        )
    if if_version is not None:
        args.extend(["--if-version", str(if_version)])
    if idempotency_key.strip():
        args.extend(["--idempotency-key", idempotency_key.strip()])
    proc = _run_colophon(args, binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_edit_failed", proc, ruleset)
    return {"ok": True, "key": issue_key, **_parse_json_or_key(proc.stdout)}


def move_issue(
    issue_key: str,
    transition: str,
    *,
    comment: str = "",
    kind: str = "",
    if_version: int | None = None,
    idempotency_key: str = "",
    ruleset: leak.Ruleset | None = None,
    binary: str | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Transition a Colophon issue cleanly (leak-screened comment)."""
    if comment.strip():
        ensure_no_leaks([("comment", comment)], ruleset=ruleset)
    args = ["issue", "move", issue_key, transition]
    if comment.strip():
        args.extend(["--comment", comment.strip()])
        if kind.strip():
            args.extend(["--kind", kind.strip()])
    if if_version is not None:
        args.extend(["--if-version", str(if_version)])
    if idempotency_key.strip():
        args.extend(["--idempotency-key", idempotency_key.strip()])
    proc = _run_colophon(args, binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_move_failed", proc, ruleset)
    return {
        "ok": True,
        "key": issue_key,
        "transition": transition,
        **_parse_json_or_key(proc.stdout),
    }


def list_sites(
    *,
    binary: str | None = None,
    timeout: int = 12,
) -> list[dict[str, str]]:
    """List published sites/prototypes in the signed-in Colophon workspace (read-only)."""
    proc = _run_colophon(["list"], binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_list_sites_failed", proc)
    sites: list[dict[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _SITE_ROW_RE.match(line)
        if m:
            sites.append(
                {
                    "slug": m.group("slug"),
                    "visibility": m.group("visibility"),
                    "url": m.group("url"),
                }
            )
    return sites


def search_sites(
    query: str,
    *,
    limit: int = 10,
    binary: str | None = None,
    timeout: int = 12,
) -> list[dict[str, str]]:
    """Search live Colophon sites for matching design specs or walkthroughs (read-only)."""
    clean_q = query.strip()
    if not clean_q:
        return []
    bounded = max(1, min(int(limit), 50))
    proc = _run_colophon(
        ["search", clean_q, "--limit", str(bounded)],
        binary=binary,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise _refused("colophon_search_sites_failed", proc)
    results: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line.startswith((" ", "\t")):
            if current is not None and current.get("url"):
                results.append(current)
            current = {"title": raw_line.strip(), "url": "", "snippet": ""}
        elif current is not None:
            stripped = raw_line.strip()
            if not current["url"] and stripped.startswith(("http://", "https://")):
                current["url"] = stripped.split()[0]
            else:
                current["snippet"] = (current["snippet"] + " " + stripped).strip()[:260]
    if current is not None and current.get("url"):
        results.append(current)
    return results[:bounded]


def context_view(
    issue_key: str,
    *,
    binary: str | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    """Read structured Colophon issue context and any referenced design/prototype URLs."""
    proc = _run_colophon(["context", "view", issue_key], binary=binary, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_context_view_failed", proc)
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        raise HarnessError("colophon_context_invalid_json") from None
    if not isinstance(raw, dict):
        raise HarnessError("colophon_context_invalid_json")
    typed = cast(dict[str, Any], raw)
    urls: list[str] = []
    seen_urls: set[str] = set()

    def _collect_urls(obj: Any) -> None:
        if isinstance(obj, str):
            for match in _URL_RE.findall(obj):
                cleaned = match.rstrip(".,;:)")
                if cleaned not in seen_urls:
                    seen_urls.add(cleaned)
                    urls.append(cleaned)
        elif isinstance(obj, Mapping):
            for v in cast(Mapping[Any, Any], obj).values():
                _collect_urls(v)
        elif isinstance(obj, list):
            for v in cast(list[Any], obj):
                _collect_urls(v)

    _collect_urls(typed.get("context"))
    _collect_urls(typed.get("artifacts"))
    typed["extracted_urls"] = urls
    return typed
