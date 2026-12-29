"""Direct Colophon CLI ticket client with leak gating and workspace project discovery.

Uses the authenticated `colophon` CLI directly when signed in (zero manual `user.toml`
ceremony), falls back gracefully when offline or unauthenticated, and never hardcodes
private project keys or internal URLs in harness source.
"""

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
# What Colophon's client takes as a conversation: exactly these members beside `kind`, and for a session its machine.
_ADDRESS_RE: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,199}")
_CONVERSATIONS: Final = {
    "t3": {"environment_id": _ADDRESS_RE, "thread_id": _ADDRESS_RE},
    "native": {
        "provider": re.compile(r"[a-z0-9][a-z0-9._-]{0,39}"),
        "session_id": _ADDRESS_RE,
    },
}

# Names an issue type can require that `colophon issue create` (0.20.0) has no option to send.
UNSENDABLE_ON_CREATE: Final = frozenset(
    {"components", "fix_versions", "affects_versions", "due", "estimate", "remaining"}
)
# Names every create already satisfies.
_ALWAYS_PRESENT: Final = frozenset({"summary", "type", "status", "reporter"})
REASON_MAX_CHARS: Final = 500
_REASON_SCAN_CHARS: Final = 4000
_SERVICE: Final = "https://api.usercontent.colophon.fyi"
# What stands in place of an answer that is not shown: one sentence wherever that happens, whatever the
# cause, and it says what to do. The code of the call is printed beside it and names the command.
WITHHELD: Final = (
    "(withheld: this workspace's leak rules do not allow Colophon's answer to be shown here, or could "
    "not check it. To read it, run the same colophon command yourself.)"
)
_ANSI_RE: Final = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class TicketCallError(HarnessError):
    """A ticket call that Colophon refused, or a create its own configuration shows it would refuse.

    ``reason`` is Colophon's own answer after `ticket_reason` cleaned it. It stays out of ``detail``, where
    the value-free renderer redacts free text, so a command prints it on purpose and nothing prints it by accident.
    ``hints`` are the commands that supply what was refused, when they are known.

    ``uncut`` is the same answer before it was bounded. A call that holds no workspace rules has screened
    it with the built-in rules only, so nothing shows it as it is. A place that holds the workspace's rules
    passes it to `ticket_reason` with them, which reads all of it and then bounds it. Everything else reads
    ``reason``, which is never longer than it was before this field existed.
    """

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


def ticket_reason(
    text: str, ruleset: leak.Ruleset | None = None, *, hide: Sequence[str] = ()
) -> str:
    """Colophon's answer as one printable line: no control characters, bounded, withheld on a leak-screen hit.

    The answer can echo ticket text, so it passes the same screen as outbound text before anything shows or
    keeps it. The screen reads more than the part that is kept, so a cut cannot print half of a secret.
    ``hide`` names values that were sent and must not be shown even when the answer repeats them.
    A withheld answer is `WITHHELD`, the one sentence that says what to do instead.
    """
    return _bounded(_screened(text, ruleset, hide))


def _screened(text: str, ruleset: leak.Ruleset | None, hide: Sequence[str]) -> str:
    """`ticket_reason` before its cut: the answer cleaned and screened, as long as the screen read it."""
    text = _ANSI_RE.sub("", text)  # First: a colour code can stand inside a value.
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


def workspace_reason(
    exc: TicketCallError, workspace: Path, config: paths.HarnessPaths | None = None
) -> str:
    """The reason of a refused call, for a place that is given no rules (the doctor).

    It loads the rules every command loads for the workspace and screens the whole answer with them. When
    they cannot be read the answer is withheld: such a place reports on a workspace that may be broken, and
    must neither stop nor show text that was not screened.
    """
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
    """The refusal as an error. Without a ruleset the built-in rules screen the answer. The error then
    carries it twice: bounded, as ``reason``, and as long as the screen read it, as ``uncut``, for the caller
    that holds the workspace's rules to screen whole before it shows any of it (`ticket_reason` is safe to
    repeat)."""
    whole = _screened(proc.stderr or proc.stdout, ruleset, hide)
    return TicketCallError(code, _bounded(whole), uncut=whole)


def _printable(text: str) -> bool:
    return bool(text) and all(ch.isprintable() for ch in text)


@dataclass(frozen=True)
class CreateFields:
    """What a create sends besides project, summary and description. An empty member is not sent."""

    issue_type: str = ""
    priority: str = ""
    parent: str = ""
    assignee: str = ""
    labels: tuple[str, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()

    def over(self, base: CreateFields) -> CreateFields:
        """This create with ``base`` filling what it leaves empty; a custom field is filled per id."""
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
        """The members that are set, as stored in a pending create or a project's defaults."""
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
        """Read stored members back and check them again: a stored value is input like any other."""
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
            fields=[
                (str(key), str(value))
                for key, value in cast(Mapping[Any, Any], fields).items()
            ],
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
    """Check what a create is asked to carry and refuse anything outside the bounds by name, never by value."""
    kind = issue_type.strip()
    if kind and (len(kind) > MAX_NAME_CHARS or not _printable(kind)):
        raise HarnessError("work_type_invalid", detail={"limit": MAX_NAME_CHARS})
    prio = priority.strip()
    if prio and (len(prio) > MAX_NAME_CHARS or not _printable(prio)):
        raise HarnessError("work_priority_invalid", detail={"limit": MAX_NAME_CHARS})
    parent_key = parent.strip().upper()
    if parent_key and not ISSUE_KEY_RE.fullmatch(parent_key):
        raise HarnessError(
            "work_parent_invalid", detail={"reason": "expected_issue_key"}
        )
    person = assignee.strip()
    if person and (
        len(person) > MAX_ASSIGNEE_CHARS
        or not _printable(person)
        or any(ch.isspace() for ch in person)
    ):
        raise HarnessError(
            "work_assignee_invalid", detail={"limit": MAX_ASSIGNEE_CHARS}
        )
    clean_labels = tuple(
        dict.fromkeys(label.strip() for label in labels if label.strip())
    )
    if len(clean_labels) > MAX_LABELS:
        raise HarnessError(
            "work_labels_invalid", detail={"reason": "too_many", "limit": MAX_LABELS}
        )
    if any("," in label for label in clean_labels):
        # Labels reach the ticket CLI as one comma-separated value, so this one would arrive as two.
        raise HarnessError("work_labels_invalid", detail={"reason": "comma_in_label"})
    if any(
        not _LABEL_RE.fullmatch(label) or not _printable(label)
        for label in clean_labels
    ):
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
            raise HarnessError(
                "work_field_invalid", detail={"reason": "duplicate", "field": name}
            )
        if not value or "\x00" in value:
            raise HarnessError(
                "work_field_invalid", detail={"reason": "empty_value", "field": name}
            )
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
    return CreateFields(
        kind, prio, parent_key, person, clean_labels, tuple(sorted(seen.items()))
    )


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
    """What a project's issue types require, as its configuration states it.

    This mirrors Colophon's own check to tell someone what is missing before a create is sent. Colophon stays
    the authority: a create this mirror passes can still be refused, and its reason is shown then.
    """

    types: tuple[IssueTypeRule, ...]
    fields: tuple[FieldRule, ...]

    def type_named(self, name: str) -> IssueTypeRule | None:
        """The type a create with this ``--type`` gets: by id, then by name; with none, the first level-0 type
        that is not a sub-task, which is what Colophon uses."""
        wanted = name.strip()
        if not wanted:
            return next((t for t in self.types if not t.subtask and t.level == 0), None)
        by_id = next((t for t in self.types if t.id == wanted), None)
        if by_id is not None:
            return by_id
        return next((t for t in self.types if _fold(t.name) == _fold(wanted)), None)

    def field(self, name: str) -> FieldRule | None:
        return next((f for f in self.fields if f.id == name), None)

    def missing(
        self, create: CreateFields, *, has_description: bool
    ) -> list[str] | None:
        """The required names this create lacks, or ``None`` when its type cannot be told from here."""
        kind = self.type_named(create.issue_type)
        if kind is None:
            return None
        given = {name for name, _ in create.fields}
        folded = {_fold(name) for name in given}
        required = dict.fromkeys(
            [*kind.required, *(f.id for f in self.fields if kind.id in f.required_for)]
        )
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
                absent = name not in given and (
                    rule is None or _fold(rule.name) not in folded
                )
            if absent:
                lacking.append(name)
        return lacking


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_project_requirements(raw: Any) -> ProjectRequirements:
    """Read the two lists a create depends on from a project's configuration document; ignore the rest."""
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
                required=tuple(
                    name
                    for name in cast(list[Any], item.get("required") or [])
                    if isinstance(name, str)
                ),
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
            _text(cast(Mapping[str, Any], option).get("id"))
            for option in cast(list[Any], item.get("options") or [])
            if isinstance(option, Mapping)
        )
        fields.append(
            FieldRule(
                id=_text(item.get("id")),
                name=_text(item.get("name")) or _text(item.get("id")),
                options=tuple(option for option in options if option),
                required_for=frozenset(
                    name
                    for name in cast(list[Any], item.get("required_for") or [])
                    if isinstance(name, str)
                ),
            )
        )
    if not types:
        raise HarnessError("colophon_project_config_invalid")
    return ProjectRequirements(tuple(types), tuple(fields))


def project_requirements(project_key: str, *, timeout: int = 12) -> ProjectRequirements:
    """One read-only call for a project's issue types and what each requires (`colophon project export KEY`)."""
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
    """Workspace-key logins expose no stable principal to this CLI."""
    if not (
        isinstance(workspace, str) and workspace and isinstance(person, str) and person
    ):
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


# Where this code was loaded from: what says whether it is the installed release.
_CODE: Final = Path(__file__)
# What a build that is not the installed release says when no ticket program is named. It never looks at the
# path, so the sentence is the same on every machine, and it carries the name that allows a program on purpose.
PROGRAM_NOT_NAMED: Final = (
    "this is not the installed release: it runs the ticket program only when "
    "HARNESS_COLOPHON_BIN names it"
)
# The line that names the program, as a person pastes it into a shell. The lookup runs in a new `sh`, which
# knows none of that person's aliases or functions, so only a program on the path is ever named. The
# assignment carries the lookup's status: when nothing is found the line says so, fails, and exports nothing.
NAME_THE_PROGRAM: Final = (
    "HARNESS_COLOPHON_BIN=\"$(sh -c 'command -v colophon || "
    '{ echo "colophon is not on the path" >&2; false; }\')" '
    "&& export HARNESS_COLOPHON_BIN"
)


class _NotKept(Exception):
    """The answer rests on something that could not be read. It is "no" for this call, and asked again."""


@functools.lru_cache(maxsize=32)
def _installed_at(home: str, data_home: str, code: str) -> bool:
    """The answer for one home, one data folder and one code file, worked out once for the process.

    The first two arguments are all the answer depends on in the environment: the launcher is under the
    home and the installation under the data folder. The paths are worked out from those two values and
    nothing else, so no other setting can change the answer or make it fail. A bounded handful of paths
    are looked up; nothing here grows with items, calls or history.

    An answer that rests on a failure is not kept (`_NotKept`): the next call asks again. A kept answer
    lasts as long as the process: one that was running before an installation existed, or across an
    upgrade, keeps what it found until it ends.
    """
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
        return _installed_at(
            os.environ.get("HOME", ""), os.environ.get("XDG_DATA_HOME", ""), str(_CODE)
        )
    except _NotKept:
        return False


def _no_program() -> tuple[str, dict[str, str]]:
    """Why no ticket program was found: the sentence a status carries, and the same as an error's detail.

    The one place that says it, for every ticket call. The installed release looked on the path and found
    nothing there. Every other build looked nowhere, and names what allows a program on purpose.
    """
    if _is_installed_release():
        return "colophon CLI not found on PATH or in ~/.local/bin", {
            "reason": "not_on_path"
        }
    return PROGRAM_NOT_NAMED, {
        "reason": "program_not_named",
        "name_it_with": "HARNESS_COLOPHON_BIN",
    }


def resolve_binary(explicit: str | None = None) -> str | None:
    """The ticket program to run, or ``None`` when there is none to run.

    It is the one that is named: by the argument, or by ``HARNESS_COLOPHON_BIN``. Only the installed release
    also looks for ``colophon`` on the path. A checkout, an export of a tree and a wheel in a test or CI
    environment never find it by themselves, so a test, a probe and CI answer alike on every machine: as
    where the program is not installed. Naming it costs nothing; the other answer is kept for the process.
    """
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


stays: Callable[[Sequence[str]], Any] | None = None
"""Who is asked first, where a process keeps a program for it (`colophon_stays`)."""


def call(args: Sequence[str], *, stdin: str = "", timeout: int = 20) -> Any:
    """One call that Colophon answers with JSON. A refusal raises `TicketCallError` with its reason."""
    if stays and (said := stays(args)) is not None:
        return said
    proc = _run_colophon(args, stdin_text=stdin, timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_call_failed", proc)
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise HarnessError("colophon_answer_unreadable") from None


def run(args: Sequence[str], *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    """One command as the person who is signed in, for whoever wants to read its words or only whether it went well."""
    return _run_colophon(args, timeout=timeout)


def whoami(*, binary: str | None = None, timeout: int = 8) -> ColophonStatus:
    """Read-only probe of Colophon CLI sign-in and ticket scopes."""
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
            # The bound is for Colophon's words. The sentence that stands for a withheld answer is ours
            # and says what to do, so it stays whole.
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
        replay_scope=_scope(exe, ws.get("id"), person.get("id")),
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


def project_named(names: Sequence[str], projects: Sequence[Mapping[str, str]]) -> str:
    """The one project whose key, or every word of whose name, stands in one of these names. Empty for none, and for several:
    one word in common is no proof."""

    def said(text: str) -> list[str]:
        return [word for word in _TOKEN_SPLIT_RE.split(text.lower()) if word]

    found: set[str] = set()
    for name in names:
        # Also written as one word, as in `AgentHarness`.
        there = {*said(name), "".join(said(name))}
        for project in projects:
            key, called = (str(project.get(x, "")).strip() for x in ("key", "name"))
            own = said(called)
            if key and (key.lower() in there or (own and ({*own} <= there or "".join(own) in there))):  # fmt: skip
                found.add(key.upper())
    return found.pop() if len(found) == 1 else ""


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
        if found := project_named((ws.name, canon.name), projects):
            return found, "auto_matched"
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
        # The label and the rule id are tokens, never the matched text, so the error can say where to look.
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
    limit: int = 50,
    binary: str | None = None,
    timeout: int = 15,
) -> list[dict[str, Any]]:
    """Read-only listing of Colophon issues for a project.

    A refused listing raises `TicketCallError` with Colophon's reason; it is never an empty list.
    """
    # The project is a part of the question. `--project` is no option of this call, and Colophon then lists every project.
    asked = tql.strip() or f"project = {project_key}"
    args = ["issue", "list", asked, "--limit", str(max(1, min(200, limit))), "--json"]  # fmt: skip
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
    timeout: int = 12,
) -> dict[str, Any] | None:
    """Read-only view of a single Colophon issue.

    A refused read raises `TicketCallError` with Colophon's reason; ``None`` only means the answer was not an issue.
    """
    proc = _run_colophon(["issue", "view", issue_key, "--json"], timeout=timeout)
    if proc.returncode != 0:
        raise _refused("colophon_issue_view_failed", proc)
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return None
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else None


def issue_text(issue_key: str, *, as_json: bool = False) -> str:
    """The ticket as Colophon shows it to a person, or its JSON. Nothing is read out of it or left out."""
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
    """Whether Colophon's client takes this conversation. With any other it refuses the whole command.

    The number of a delegated T3 thread has a `%` in it and can be too long.
    """
    members = _CONVERSATIONS.get(str(ref.get("kind")))
    if members and ref["kind"] == "native" and "device" in ref:
        members = {**members, "device": _ADDRESS_RE}
    return (
        members is not None
        and set(ref) == {"kind", *members}
        and all(
            isinstance(ref[name], str) and rule.fullmatch(ref[name])
            for name, rule in members.items()
        )
    )


def service_address() -> str:
    """Where Colophon answers. Only a build that is not installed may be pointed at a stand-in, on this machine.

    Whoever answers there is given a key, so anything else that is named stops the call.
    """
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
    """Send a folder as one site, with a key of the caller's, and without one as the person who is signed in. No ``visibility`` keeps
    the site's access, and no ``name`` its name.

    The program packs the folder beside it, not in the machine's temporary folder: if it is killed, its
    archive goes with the private copy it was made from.
    """
    # Written as one word: the program takes a name that starts with dashes for a flag of its own.
    args = ["publish", str(folder), "--slug", slug, *[f"--name={name}"] * bool(name)]
    if visibility:
        args.extend(["--visibility", visibility])
    own = {"COLOPHON_API": service_address(), "TMPDIR": str(folder.parent)}
    env = {name: said for name, said in os.environ.items() if name != "COLOPHON_TOKEN"}
    env |= own | ({"COLOPHON_TOKEN": key} if key else {})
    return _run_colophon(args, timeout=timeout, env=env, stopping=stopping)


def storage(
    args: Sequence[str], workspace: str, *, stopping: Stopping, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    """One `colophon storage` command as the person who is signed in, held to one workspace.

    A connected bucket belongs to a person, so the program refuses a key for it. The list of connections
    alone was seen to take over 45 seconds.
    """
    env = {
        name: value for name, value in os.environ.items() if name != "COLOPHON_TOKEN"
    }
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
