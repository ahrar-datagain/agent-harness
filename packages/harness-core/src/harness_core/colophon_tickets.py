from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import installation, leak, paths, radar, workspace_policy
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan
from harness_core.stopping import Stopping

ISSUE_KEY_RE: Final = re.compile(r"\b([A-Z][A-Z0-9]{1,15}-[1-9][0-9]*)\b")
PROJECT_KEY_RE: Final = re.compile(r"^[A-Z][A-Z0-9]{1,15}$")
_TOKEN_SPLIT_RE: Final = re.compile(r"[^a-z0-9]+")
_URL_RE: Final = re.compile(r"https?://[^\s<>'\"`)\]]+")
_SITE_ROW_RE: Final = re.compile(
    r"^(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]{0,127})\s+"
    r"(?P<visibility>public|unlisted|password|restricted|private)\s+"
    r"(?P<url>https?://\S+)\s*$"
)
MAX_CREATE_FIELDS: Final = 50
MAX_FIELD_VALUE_BYTES: Final = 8192
MAX_LABELS: Final = 50
MAX_NAME_CHARS: Final = 80
MAX_ASSIGNEE_CHARS: Final = 254
FIELD_ID_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_LABEL_RE: Final = re.compile(r"[^\s,]{1,64}")
_ADDRESS_RE: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,199}")
_CONVERSATIONS: Final = {
    "t3": {"environment_id": _ADDRESS_RE, "thread_id": _ADDRESS_RE},
    "native": {
        "provider": re.compile(r"[a-z0-9][a-z0-9._-]{0,39}"),
        "session_id": _ADDRESS_RE,
    },
}

UNSENDABLE_ON_CREATE: Final = frozenset({"components", "fix_versions", "affects_versions", "due", "estimate", "remaining"})
_ALWAYS_PRESENT: Final = frozenset({"summary", "type", "status", "reporter"})
REASON_MAX_CHARS: Final = 500
_REASON_SCAN_CHARS: Final = 4000
_SERVICE: Final = "https://api.usercontent.colophon.fyi"
WITHHELD: Final = (
    "(withheld: this workspace's leak rules do not allow Colophon's answer to be shown here, or could "
    "not check it. To read it, run the same colophon command yourself.)"
)
_ANSI_RE: Final = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class TicketCallError(HarnessError):
    reason: str = ""
    hints: tuple[str, ...] = ()
    uncut: str = ""

    def __init__(
        self,
        code: str,
        reason: str = "",
        hints: Sequence[str] = (),
        *,
        uncut: str = "",
    ) -> None:
        super().__init__(code)
        self.reason = reason
        self.hints = tuple(hints)
        self.uncut = uncut or reason


def _bounded(cleaned: str) -> str:
    if len(cleaned) > REASON_MAX_CHARS:
        return cleaned[: REASON_MAX_CHARS - 1].rstrip() + "…"
    return cleaned


def ticket_reason(text: str, ruleset: leak.Ruleset | None = None, *, hide: Sequence[str] = ()) -> str:
    return _bounded(_screened(text, ruleset, hide))


def _screened(text: str, ruleset: leak.Ruleset | None, hide: Sequence[str]) -> str:
    text = _ANSI_RE.sub("", text)
    for value in hide:
        if value:
            text = re.sub(re.escape(value), "(not shown)", text, flags=re.IGNORECASE)
    flat = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = " ".join(flat.split())[:_REASON_SCAN_CHARS]
    if cleaned[:6].lower() == "error:":
        cleaned = cleaned[6:].strip()
    if not cleaned:
        return ""
    try:
        rs = leak.Ruleset.local() if ruleset is None else ruleset
        hits = leak.scan_text(rs, cleaned, path="ticket_reason").hits
    except HarnessError, OSError:
        return WITHHELD
    return WITHHELD if hits else cleaned


def workspace_reason(exc: TicketCallError, workspace: Path, config: paths.HarnessPaths | None = None) -> str:
    if not exc.uncut:
        return ""
    try:
        rules = WorkspaceScan(config).ruleset(workspace)
    except HarnessError, OSError:
        return WITHHELD
    return ticket_reason(exc.uncut, rules)


def _refused(
    code: str,
    proc: subprocess.CompletedProcess[str],
    ruleset: leak.Ruleset | None = None,
    *,
    hide: Sequence[str] = (),
) -> TicketCallError:
    whole = _screened(proc.stderr or proc.stdout, ruleset, hide)
    return TicketCallError(code, _bounded(whole), uncut=whole)


def _printable(text: str) -> bool:
    return bool(text) and all(ch.isprintable() for ch in text)


@dataclass(frozen=True)
class CreateFields:
    issue_type: str = ""
    priority: str = ""
    parent: str = ""
    assignee: str = ""
    labels: tuple[str, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()

    def over(self, base: CreateFields) -> CreateFields:
        merged = dict(base.fields)
        merged.update(self.fields)
        return CreateFields(
            issue_type=self.issue_type or base.issue_type,
            priority=self.priority or base.priority,
            parent=self.parent or base.parent,
            assignee=self.assignee or base.assignee,
            labels=self.labels or base.labels,
            fields=tuple(sorted(merged.items())),
        )

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.issue_type:
            out["issue_type"] = self.issue_type
        if self.priority:
            out["priority"] = self.priority
        if self.parent:
            out["parent"] = self.parent
        if self.assignee:
            out["assignee"] = self.assignee
        if self.labels:
            out["labels"] = list(self.labels)
        if self.fields:
            out["fields"] = dict(self.fields)
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> CreateFields:
        labels: Any = raw.get("labels") or ()
        fields: Any = raw.get("fields") or {}
        if not isinstance(labels, (list, tuple)) or not isinstance(fields, Mapping):
            raise HarnessError("work_create_fields_invalid")
        return create_fields(
            issue_type=str(raw.get("issue_type") or ""),
            priority=str(raw.get("priority") or ""),
            parent=str(raw.get("parent") or ""),
            assignee=str(raw.get("assignee") or ""),
            labels=[str(label) for label in cast(Sequence[Any], labels)],
            fields=[(str(key), str(value)) for key, value in cast(Mapping[Any, Any], fields).items()],
        )


def create_fields(
    *,
    issue_type: str = "",
    priority: str = "",
    parent: str = "",
    assignee: str = "",
    labels: Sequence[str] = (),
    fields: Sequence[tuple[str, str]] = (),
) -> CreateFields:
    kind = issue_type.strip()
    if kind and (len(kind) > MAX_NAME_CHARS or not _printable(kind)):
        raise HarnessError("work_type_invalid", detail={"limit": MAX_NAME_CHARS})
    prio = priority.strip()
    if prio and (len(prio) > MAX_NAME_CHARS or not _printable(prio)):
        raise HarnessError("work_priority_invalid", detail={"limit": MAX_NAME_CHARS})
    parent_key = parent.strip().upper()
    if parent_key and not ISSUE_KEY_RE.fullmatch(parent_key):
        raise HarnessError("work_parent_invalid", detail={"reason": "expected_issue_key"})
    person = assignee.strip()
    if person and (len(person) > MAX_ASSIGNEE_CHARS or not _printable(person) or any(ch.isspace() for ch in person)):
        raise HarnessError("work_assignee_invalid", detail={"limit": MAX_ASSIGNEE_CHARS})
    clean_labels = tuple(dict.fromkeys(label.strip() for label in labels if label.strip()))
    if len(clean_labels) > MAX_LABELS:
        raise HarnessError("work_labels_invalid", detail={"reason": "too_many", "limit": MAX_LABELS})
    if any("," in label for label in clean_labels):
        raise HarnessError("work_labels_invalid", detail={"reason": "comma_in_label"})
    if any(not _LABEL_RE.fullmatch(label) or not _printable(label) for label in clean_labels):
        raise HarnessError("work_labels_invalid", detail={"reason": "bad_label"})
    if len(fields) > MAX_CREATE_FIELDS:
        raise HarnessError(
            "work_field_invalid",
            detail={"reason": "too_many", "limit": MAX_CREATE_FIELDS},
        )
    seen: dict[str, str] = {}
    for name, value in fields:
        if not FIELD_ID_RE.fullmatch(name):
            raise HarnessError("work_field_invalid", detail={"reason": "bad_id"})
        if name in seen:
            raise HarnessError("work_field_invalid", detail={"reason": "duplicate", "field": name})
        if not value or "\x00" in value:
            raise HarnessError("work_field_invalid", detail={"reason": "empty_value", "field": name})
        if len(value.encode("utf-8")) > MAX_FIELD_VALUE_BYTES:
            raise HarnessError(
                "work_field_invalid",
                detail={
                    "reason": "too_long",
                    "field": name,
                    "limit": MAX_FIELD_VALUE_BYTES,
                },
            )
        seen[name] = value
    return CreateFields(kind, prio, parent_key, person, clean_labels, tuple(sorted(seen.items())))


def _fold(name: str) -> str:
    return " ".join(name.split()).casefold()


@dataclass(frozen=True)
class IssueTypeRule:
    id: str
    name: str
    level: int
    subtask: bool
    required: tuple[str, ...]


@dataclass(frozen=True)
class FieldRule:
    id: str
    name: str
    options: tuple[str, ...]
    required_for: frozenset[str]


@dataclass(frozen=True)
class ProjectRequirements:
    types: tuple[IssueTypeRule, ...]
    fields: tuple[FieldRule, ...]

    def type_named(self, name: str) -> IssueTypeRule | None:
        wanted = name.strip()
        if not wanted:
            return next((t for t in self.types if not t.subtask and t.level == 0), None)
        by_id = next((t for t in self.types if t.id == wanted), None)
        if by_id is not None:
            return by_id
        return next((t for t in self.types if _fold(t.name) == _fold(wanted)), None)

    def field(self, name: str) -> FieldRule | None:
        return next((f for f in self.fields if f.id == name), None)

    def missing(self, create: CreateFields, *, has_description: bool) -> list[str] | None:
        kind = self.type_named(create.issue_type)
        if kind is None:
            return None
        given = {name for name, _ in create.fields}
        folded = {_fold(name) for name in given}
        required = dict.fromkeys([*kind.required, *(f.id for f in self.fields if kind.id in f.required_for)])
        lacking: list[str] = []
        for name in required:
            if name in _ALWAYS_PRESENT:
                continue
            if name == "priority":
                absent = not create.priority
            elif name == "description":
                absent = not has_description
            elif name == "labels":
                absent = not create.labels
            elif name == "assignee":
                absent = not create.assignee
            elif name == "parent":
                absent = not create.parent
            elif name in UNSENDABLE_ON_CREATE:
                absent = True
            else:
                rule = self.field(name)
                absent = name not in given and (rule is None or _fold(rule.name) not in folded)
            if absent:
                lacking.append(name)
        return lacking


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_project_requirements(raw: Any) -> ProjectRequirements:
    if not isinstance(raw, Mapping):
        raise HarnessError("colophon_project_config_invalid")
    doc = cast(Mapping[str, Any], raw)
    types: list[IssueTypeRule] = []
    for entry in cast(list[Any], doc.get("issue_types") or []):
        if not isinstance(entry, Mapping):
            continue
        item = cast(Mapping[str, Any], entry)
        if not _text(item.get("id")):
            continue
        level = item.get("level")
        types.append(
            IssueTypeRule(
                id=_text(item.get("id")),
                name=_text(item.get("name")) or _text(item.get("id")),
                level=level if isinstance(level, int) else 0,
                subtask=item.get("subtask") is True,
                required=tuple(name for name in cast(list[Any], item.get("required") or []) if isinstance(name, str)),
            )
        )
    fields: list[FieldRule] = []
    for entry in cast(list[Any], doc.get("fields") or []):
        if not isinstance(entry, Mapping):
            continue
        item = cast(Mapping[str, Any], entry)
        if not _text(item.get("id")):
            continue
        options = tuple(
            _text(cast(Mapping[str, Any], option).get("id")) for option in cast(list[Any], item.get("options") or []) if isinstance(option, Mapping)
        )
        fields.append(
            FieldRule(
                id=_text(item.get("id")),
                name=_text(item.get("name")) or _text(item.get("id")),
                options=tuple(option for option in options if option),
                required_for=frozenset(name for name in cast(list[Any], item.get("required_for") or []) if isinstance(name, str)),
            )
        )
    if not types:
        raise HarnessError("colophon_project_config_invalid")
    return ProjectRequirements(tuple(types), tuple(fields))


def project_requirements(project_key: str, *, timeout: int = 12) -> ProjectRequirements:
    proc = _run_colophon(["project", "export", project_key], timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_project_export_failed", proc)
    try:
        raw: Any = json.loads(proc.stdout)
    except ValueError:
        raise HarnessError("colophon_project_config_invalid") from None
    return parse_project_requirements(raw)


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
    replay_scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k != "replay_scope"}


def _scope(exe: str, workspace: object, person: object) -> str:
    if not (isinstance(workspace, str) and workspace and isinstance(person, str) and person):
        return ""
    try:
        path = Path(exe).resolve(strict=True)
        stamp = path.stat()
    except OSError:
        return ""
    program = (str(path), stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns)
    api, agent = os.getenv("COLOPHON_API"), os.getenv("COLOPHON_AGENT")
    scope = (workspace, person, program, api, agent)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


_CODE: Final = Path(__file__)
PROGRAM_NOT_NAMED: Final = "this is not the installed release: it runs the ticket program only when HARNESS_COLOPHON_BIN names it"
NAME_THE_PROGRAM: Final = (
    'HARNESS_COLOPHON_BIN="$(sh -c \'command -v colophon || { echo "colophon is not on the path" >&2; false; }\')" && export HARNESS_COLOPHON_BIN'
)


class _NotKept(Exception):
    pass


@functools.lru_cache(maxsize=32)
def _installed_at(home: str, data_home: str, code: str) -> bool:
    try:
        config = paths.resolve({"HOME": home, "XDG_DATA_HOME": data_home})
    except HarnessError:
        raise _NotKept from None
    answer = installation.runs_from_installed(config, Path(code))
    if answer is None:
        raise _NotKept
    return answer


def _is_installed_release() -> bool:
    try:
        return _installed_at(os.environ.get("HOME", ""), os.environ.get("XDG_DATA_HOME", ""), str(_CODE))
    except _NotKept:
        return False


def _no_program() -> tuple[str, dict[str, str]]:
    if _is_installed_release():
        return "colophon CLI not found on PATH or in ~/.local/bin", {"reason": "not_on_path"}
    return PROGRAM_NOT_NAMED, {
        "reason": "program_not_named",
        "name_it_with": "HARNESS_COLOPHON_BIN",
    }


def resolve_binary(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    env_bin = os.environ.get("HARNESS_COLOPHON_BIN", "").strip()
    if env_bin:
        return env_bin
    return shutil.which("colophon") if _is_installed_release() else None


def _run_colophon(
    args: Sequence[str],
    *,
    binary: str | None = None,
    stdin_text: str | None = None,
    timeout: int = 15,
    env: Mapping[str, str] | None = None,
    stopping: Stopping | None = None,
) -> subprocess.CompletedProcess[str]:
    exe = resolve_binary(binary)
    if not exe:
        raise HarnessError("colophon_not_installed", detail=_no_program()[1])
    try:
        if stopping:
            return stopping.run([exe, *args], timeout=timeout, env=env)
        return subprocess.run(
            [exe, *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("colophon_timeout") from None
    except OSError:
        raise HarnessError("colophon_exec_failed") from None


stays: Callable[[Sequence[str], str], Any] | None = None


def call(args: Sequence[str], *, stdin: str = "", timeout: int = 20) -> Any:
    if stays and (said := stays(args, stdin)) is not None:
        return said
    proc = _run_colophon(args, stdin_text=stdin, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_call_failed", proc)
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise HarnessError("colophon_answer_unreadable") from None


def whoami(*, binary: str | None = None, timeout: int = 8) -> ColophonStatus:
    exe = resolve_binary(binary)
    if not exe:
        return ColophonStatus(
            available=False,
            authenticated=False,
            tickets_enabled=False,
            reason=_no_program()[0],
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
        said = ticket_reason(err[0]) if err else ""
        return ColophonStatus(
            available=True,
            authenticated=False,
            tickets_enabled=False,
            binary=exe,
            reason=(said if said == WITHHELD else said[:140]) or "not signed in",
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
    scopes = tuple(str(s) for s in cast(list[Any], raw_scopes) if isinstance(s, str)) if isinstance(raw_scopes, list) else ()
    tickets_ok = "tickets" in scopes or isinstance(typed.get("tickets"), dict)
    return ColophonStatus(
        available=True,
        authenticated=True,
        tickets_enabled=tickets_ok,
        binary=exe,
        workspace_id=str(ws.get("id", "")),
        workspace_subdomain=str(ws.get("subdomain", "")),
        person_name=str(person.get("name", person.get("role", ""))),
        replay_scope=_scope(exe, ws.get("id"), person.get("id")),
        scopes=scopes,
        reason="" if tickets_ok else "signed in without tickets scope",
    )


def list_projects(*, binary: str | None = None, timeout: int = 10) -> list[dict[str, str]]:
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
    raw, path = workspace_policy.section_with_source(workspace, "work")
    if path is not None:
        for key, value in raw.items():
            if key not in {"project", "project_key", "colophon_project"}:
                raise workspace_policy.invalid(
                    path.name,
                    workspace_policy.section_key(workspace, "work", key),
                    "unknown_key",
                )
            if not isinstance(value, str) or not PROJECT_KEY_RE.fullmatch(value.strip().upper()):
                raise workspace_policy.invalid(
                    path.name,
                    workspace_policy.section_key(workspace, "work", key),
                    "expected_project_key",
                )
        if len(raw) > 1:
            raise workspace_policy.invalid(path.name, "work.project", "duplicate_alias")
    return raw


def project_named(names: Sequence[str], projects: Sequence[Mapping[str, str]]) -> str:

    def said(text: str) -> list[str]:
        return [word for word in _TOKEN_SPLIT_RE.split(text.lower()) if word]

    found: set[str] = set()
    for name in names:
        there = {*said(name), "".join(said(name))}
        for project in projects:
            key, called = (str(project.get(x, "")).strip() for x in ("key", "name"))
            own = said(called)
            if key and (key.lower() in there or (own and ({*own} <= there or "".join(own) in there))):
                found.add(key.upper())
    return found.pop() if len(found) == 1 else ""


def discover_project(
    workspace: Path,
    *,
    explicit: str = "",
    saved: str = "",
    projects: Sequence[Mapping[str, str]] = (),
) -> tuple[str, str]:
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
        if found := project_named((ws.name, canon.name), projects):
            return found, "auto_matched"
    return "", "unconfigured"


def ensure_no_leaks(
    fields: Sequence[tuple[str, str]],
    ruleset: leak.Ruleset | None = None,
) -> None:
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
            detail={
                "field": all_hits[0]["field"],
                "pattern": all_hits[0]["pattern"],
                "count": len(all_hits),
            },
        )


def list_issues(
    project_key: str,
    *,
    tql: str = "",
    limit: int | None = 50,
    exclude_done: bool = False,
    binary: str | None = None,
    timeout: int = 15,
    pagination: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    if limit is not None and limit < 1:
        raise HarnessError("invalid_issue_limit")
    asked = tql.strip() or f"project = {project_key}"
    all_pages = limit is None or limit > 200
    bounds = ["--all", "--limit", "200"] if all_pages else ["--limit", str(limit)]
    args = ["issue", "list", asked, *bounds, "--json"]
    try:
        proc = _run_colophon(args, binary=binary, timeout=timeout)
    except UnicodeError:
        raise TicketCallError("colophon_answer_unreadable") from None
    if proc.returncode != 0:
        if proc.stdout.lstrip().startswith(("[", "{")):
            raise TicketCallError("colophon_issue_list_incomplete", ticket_reason(proc.stderr))
        raise _refused("colophon_issue_list_failed", proc)
    try:
        raw: Any = json.loads(proc.stdout)
    except ValueError, RecursionError:
        raise TicketCallError("colophon_answer_unreadable") from None
    more = "--all follows every page" in proc.stderr
    if isinstance(raw, dict):
        page = cast(dict[str, Any], raw)
        if page.get("error") or page.get("ok") is False:
            raise TicketCallError("colophon_issue_list_failed")
        more = more or bool(page.get("next"))
        raw = page.get("issues")
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in cast(list[Any], raw)):
        raise TicketCallError("colophon_answer_unreadable")
    rows = cast(list[dict[str, Any]], raw)
    if exclude_done:
        rows = [row for row in rows if str(row.get("status_category", "")).lower() != "done"]
    if limit is not None and len(rows) > limit:
        more = True
        del rows[limit:]
    if pagination is not None:
        pagination["more"] = more
    return rows


def view_issue(
    issue_key: str,
    *,
    timeout: int = 12,
) -> dict[str, Any] | None:
    proc = _run_colophon(["issue", "view", issue_key, "--json"], timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_issue_view_failed", proc)
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return None
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else None


def issue_text(issue_key: str, *, as_json: bool = False) -> str:
    proc = _run_colophon(["issue", "view", issue_key, *["--json"][: int(as_json)]])
    if proc.returncode != 0:
        raise _refused("colophon_issue_view_failed", proc)
    return proc.stdout


def ticket_time(value: str) -> float:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("missing timestamp offset")
    return at.timestamp()


def takes_conversation(ref: Mapping[str, Any]) -> bool:
    members = _CONVERSATIONS.get(str(ref.get("kind")))
    if members and ref["kind"] == "native" and "device" in ref:
        members = {**members, "device": _ADDRESS_RE}
    return (
        members is not None
        and set(ref) == {"kind", *members}
        and all(isinstance(ref[name], str) and rule.fullmatch(ref[name]) for name, rule in members.items())
    )


def service_address() -> str:
    named = os.environ.get("COLOPHON_API", "").rstrip("/")
    if named in ("", _SERVICE):
        return _SERVICE
    if not _is_installed_release() and re.fullmatch(r"http://127\.0\.0\.1:\d+", named):
        return named
    raise HarnessError("colophon_address_refused", detail={"unset": "COLOPHON_API"})


def publish_folder(
    folder: Path,
    slug: str,
    *,
    name: str,
    visibility: str,
    key: str,
    timeout: int,
    stopping: Stopping,
) -> subprocess.CompletedProcess[str]:
    args = ["publish", str(folder), "--slug", slug, *[f"--name={name}"] * bool(name)]
    if visibility:
        args.extend(["--visibility", visibility])
    own = {"COLOPHON_API": service_address(), "TMPDIR": str(folder.parent)}
    env = {name: said for name, said in os.environ.items() if name != "COLOPHON_TOKEN"}
    env |= own | ({"COLOPHON_TOKEN": key} if key else {})
    return _run_colophon(args, timeout=timeout, env=env, stopping=stopping)


def storage(args: Sequence[str], workspace: str, *, stopping: Stopping, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name != "COLOPHON_TOKEN"}
    return _run_colophon(
        ["storage", *args, "--workspace-id", workspace, "--json"],
        timeout=timeout,
        env={**env, "COLOPHON_API": service_address()},
        stopping=stopping,
    )


def list_sites(
    *,
    binary: str | None = None,
    timeout: int = 12,
) -> list[dict[str, str]]:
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
