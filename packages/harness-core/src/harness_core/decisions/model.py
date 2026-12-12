"""Versioned decision facts. Only the premise can contain ordinary prose.

An opaque digest identifies a source. It conveys no authority. All records from
the decision store remain advisory at read time, while a Scope is a permission
recorded only with source person, policy, or delegation; what a file or tool
says about permissions is an Observation with subject="source".
"""

import json
import re
from dataclasses import dataclass, field, fields
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import (
    Annotated,
    Any,
    ClassVar,
    Literal,
    Protocol,
    Self,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    runtime_checkable,
)

from harness_core.clock import parse_utc_stamp, utc_stamp
from harness_core.errors import HarnessError

SCHEMA = "agent-harness/decision/1"
# 1. Original grant rules.
# 2. Require an authorized issuer for root grants.
# 3. Only the parent holder, in that role, can delegate.
# 4. Exclude files, recorders and administrator self-grants.
MEANING = 4
Digest = Annotated[str, "digest"]
EventID = Annotated[str, "event_id"]
Stamp = Annotated[str, "stamp"]
Positive = Annotated[int, "positive"]
Count = Annotated[int, "count"]
Kind = Literal["scope", "premise", "observation", "claim"]
Action = Literal[
    "read",
    "investigate",
    "edit",
    "test",
    "build",
    "review",
    "approve",
    "assign",
    "delegate",
    "publish",
    "release",
    "transfer",
    "watch",
    "production",
    "elevate_reviewer",
    "approve_unit",
    "verify",
    "report",
    "deploy",
    "resume",
    "plan",
    "dispatch",
    "send",
    "write",
]
Role = Literal[
    "lead",
    "deputy",
    "writer",
    "reviewer",
    "watcher",
    "recorder",
    "person",
    "agent",
    "system",
    "reader",
    "admin",
]
Phase = Literal[
    "impact",
    "plan",
    "edit",
    "approval",
    "review",
    "claim",
    "handoff",
    "resume",
    "mid_run",
    "dispatch",
    "release",
    "acceptance",
]
Venue = Literal["local", "private", "remote", "production", "staging", "ci", "service"]
Mode = Literal[
    "private",
    "managed",
    "observe",
    "enforce",
    "file",
    "service",
    "headless",
    "headful",
    "live",
    "offline",
    "test",
    "local",
    "manual",
]
Stage = Literal["written", "checked", "reviewed", "live"]
Gap = Literal[
    "failed",
    "unmeasured",
    "degraded",
    "missing",
    "skipped",
    "deselected",
    "error",
    "retry",
    "unavailable",
    "unknown_capability",
    "stale",
    "missing_artifact",
    "wrong_scope",
    "unverifiable",
    "incomplete",
    "cancelled",
    "timeout",
    "unreadable",
    "partial",
]
INVALIDATIONS: dict[Kind, frozenset[str]] = {
    "scope": frozenset(
        (
            "revoked",
            "superseded",
            "wrong_owner",
            "missing_identity",
            "failed_condition",
            "wider_scope",
            "expired",
        )
    ),
    "premise": frozenset(
        ("changed_input", "contrary_observation", "new_constraint", "reader_rejection")
    ),
    "observation": frozenset(
        (
            "wrong_scope",
            "missing_artifact",
            "unknown_capability",
            "failed_producer",
            "intervening_change",
            "stale_observation",
        )
    ),
    "claim": frozenset(
        (
            "stale_dependency",
            "wrong_revision",
            "open_blocker",
            "skipped_case",
            "invalid_proof",
        )
    ),
}


def require(condition: bool, code: str = "decision_invalid") -> None:
    if not condition:
        raise HarnessError(code)


@runtime_checkable
class PublicationLike(Protocol):
    @property
    def event_id(self) -> str: ...
    def to_dict(self) -> dict[str, object]: ...


class PublicationCodec(Protocol):
    def from_dict(self, value: object) -> PublicationLike: ...


def publication(value: object, codec: PublicationCodec | None) -> PublicationLike:
    if codec is None:
        raise HarnessError("decision_publication_unavailable")
    try:
        result = codec.from_dict(value)
        require(result.to_dict() == value)
        return result
    except Exception:
        raise HarnessError("decision_publication_invalid") from None


_PATTERNS = {
    "digest": re.compile("[0-9a-f]{64}"),
    "event_id": re.compile("[0-9a-f]{32}"),
    "tree": re.compile("[0-9a-f]{40}"),
    "finding": re.compile(r"F-[1-9][0-9]*"),
}


class _Field:
    """Resolve the finite schema once. Never cache a submitted value."""

    def __init__(self, hint: Any) -> None:
        self.hint = hint
        self.origin = get_origin(hint)
        self.args = get_args(hint)
        self.children: tuple[_Field, ...] = (
            tuple(_Field(arg) for arg in self.args if arg not in (type(None), Ellipsis))
            if self.origin in (UnionType, tuple)
            else ()
        )


@cache
def _spec(cls: type[Fact]) -> dict[str, _Field]:
    annotations = get_type_hints(cls, include_extras=True)
    return {f.name: _Field(annotations[f.name]) for f in fields(cls)}


def _value(
    spec: _Field, value: Any, *, wire: bool, codec: PublicationCodec | None
) -> Any:
    """One closed decoder for both constructors and wire inputs. Never coerce primitive types."""
    hint, origin, args = spec.hint, spec.origin, spec.args
    if origin is Annotated:
        base, name = args
        require(type(value) is base)
        if name == "stamp":
            require(utc_stamp(parse_utc_stamp(value)) == value)
        elif base is int:
            require(value >= int(name == "positive"))
        else:
            require(_PATTERNS[name].fullmatch(value) is not None)
    elif origin is Literal:
        require(type(value) is str and value in args)
    elif origin is UnionType:
        if value is None and type(None) in args:
            return None
        for alternative in spec.children:
            if alternative.hint is PublicationLike:
                return _value(alternative, value, wire=wire, codec=codec)
            try:
                return _value(alternative, value, wire=wire, codec=codec)
            except HarnessError:
                continue
        raise HarnessError("decision_invalid")
    elif origin is tuple:
        require(type(value) is (list if wire else tuple))
        return tuple(
            _value(spec.children[0], item, wire=wire, codec=codec)
            for item in cast(tuple[Any, ...], value)
        )
    elif hint is PublicationLike:
        if wire:
            value = publication(value, codec)
        require(isinstance(value, PublicationLike))
    elif issubclass(hint, Fact):
        if wire:
            return hint.from_dict(value, stamp_codec=codec)
        require(type(value) is hint)
    elif issubclass(hint, StrEnum) and wire:
        require(type(value) is str and value in hint)
        return hint(value)
    else:
        require(type(value) is hint)
    return value


def _wire(value: Any) -> Any:
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is tuple:
        return [_wire(item) for item in cast(tuple[Any, ...], value)]
    if isinstance(value, Fact):
        return value.to_dict()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, PublicationLike):
        return value.to_dict()
    return value


@dataclass(frozen=True)
class Fact:
    def __post_init__(self) -> None:
        for name, hint in _spec(type(self)).items():
            _value(hint, getattr(self, name), wire=False, codec=None)
        self.validate()

    def validate(self) -> None:
        """Check invariants across fields after exact field validation."""

    @classmethod
    def from_dict(
        cls, value: object, *, stamp_codec: PublicationCodec | None = None
    ) -> Self:
        spec = _spec(cls)
        if type(value) is not dict:
            raise HarnessError("decision_invalid")
        data = cast(dict[str, object], value)
        require(data.keys() == spec.keys())
        # _value already checks every field, including nested facts and the
        # publication protocol. A second constructor pass repeats all those checks.
        # Publish the frozen object only after its cross-field invariants hold.
        result = object.__new__(cls)
        for name, hint in spec.items():
            value = _value(hint, data[name], wire=True, codec=stamp_codec)
            object.__setattr__(result, name, value)
        result.validate()
        return result

    def to_dict(self) -> dict[str, object]:
        return {name: _wire(getattr(self, name)) for name in _spec(type(self))}


@dataclass(frozen=True)
class DecisionKey(Fact):
    tenant: Digest
    project: Digest
    unit: Digest
    action: Action
    scope_revision: Positive
    input_digest: Digest


@dataclass(frozen=True)
class Family(Fact):
    unit: Digest
    action: Action
    kind: Kind
    record_id: Digest


@dataclass(frozen=True)
class RecordRef(Fact):
    key: DecisionKey
    kind: Kind
    record_id: Digest

    @property
    def family(self) -> Family:
        return Family(self.key.unit, self.key.action, self.kind, self.record_id)


@dataclass(frozen=True)
class VersionRef(Fact):
    ref: RecordRef
    revision: Positive
    event_id: EventID
    position: Positive


class GrantVerifier(Protocol):
    """The authenticated authority must resolve ownership, conditions and expiry independently."""

    def verify(
        self,
        scope: VersionRef,
        *,
        actor: str,
        role: Role,
        action: Action,
        target: str,
        run: str,
    ) -> bool: ...


@dataclass(frozen=True)
class Provenance(Fact):
    """Identify who the authority comes from, not who typed the event.

    A person or policy Scope grant names the person or admin who approved it,
    never whoever will use it except a person acting as a person, also when a
    lead applies the policy or hands a project over. Everybody else delegates by
    narrowing a parent Scope they already hold. Files and recorders cannot
    issue Scope grants.
    """

    source: Literal["file", "person", "policy", "delegation", "recorder"]
    source_id: Digest
    source_digest: Digest
    actor: Digest
    role: Role
    run: Digest


@dataclass(frozen=True)
class Scope(Fact):
    """A recorded permission, sourced only from person, policy, or delegation.

    A file or recorder cannot give a permission and is never recorded as a
    Scope; what a file or tool says about permissions is an Observation with
    subject="source".
    """

    kind: ClassVar[Kind] = "scope"
    policy_version: Positive
    workflow: Digest
    actor: Digest
    role: Role
    lead: Digest
    allowed: tuple[Action, ...]
    targets: tuple[Digest, ...]
    conditions: tuple[Digest, ...]
    exclusions: tuple[Digest, ...]
    expires: Stamp
    parent: VersionRef | None = None

    def validate(self) -> None:
        require(bool(self.allowed and self.targets))
        if self.parent is not None:
            require(self.parent.ref.kind == "scope")

    @property
    def effective(self) -> frozenset[str]:
        """Targets still covered after applying explicit exclusions."""
        return frozenset(self.targets).difference(self.exclusions)

    def narrows(self, parent: Self) -> bool:
        return (
            self.workflow == parent.workflow
            and self.policy_version == parent.policy_version
            and self.lead == parent.lead
            and (
                self.role == parent.role
                or parent.role == "lead"
                and self.role in {"writer", "reviewer", "watcher", "reader"}
            )
            and set(self.allowed) <= set(parent.allowed)
            and set(self.targets) <= set(parent.targets)
            and set(self.conditions) >= set(parent.conditions)
            and set(self.exclusions) >= set(parent.exclusions)
            and self.expires <= parent.expires
        )


# Refuse paste and execution shapes before the required strict and local content scan.
_UNSAFE = re.compile(
    r"""[\\/<>@=$|\x60;&{}\[\]]|://|(?:^|\s)(?:~|--|\.\.)|(?:^|\s)(?:www\.|[\w.-]+\.(?:com|org|net|invalid|io|dev|example)\b)|\b(?:token|secret|password|passphrase|bearer|api\s*key|access\s*key|private\s*key|credentials?)\b|(?:^|\s)(?:user|system|assistant|prompt|developer|tool|thought|command)\s*:|(?:^|:\s*)(?:sudo|git|sh|bash|zsh|python\d*|node|npm|curl|wget|echo|cat|rm|ls|cd|make|pip|uv|ssh|docker|export|env|run)\s+""",
    re.I,
)


@dataclass(frozen=True)
class PremiseCheckpoint(Fact):
    kind: ClassVar[Kind] = "premise"
    parent: VersionRef
    phase: Phase
    next_action: Action
    premise: str = field(repr=False)
    counterexample: Digest
    expected: Digest
    source: Digest
    source_digest: Digest
    actual: Digest
    verdict: Literal["CONFIRMED", "REFUTED", "UNPROVEN"]
    action_taken: Literal["proceed", "withdraw", "hold", "investigate", "revise"]
    release_id: Digest

    def validate(self) -> None:
        require(
            bool(self.premise.strip())
            and self.premise == self.premise.strip()
            and self.premise.isprintable()
            and not _UNSAFE.search(self.premise)
        )
        require(self.verdict == "CONFIRMED" or self.action_taken != "proceed")


class ObservationStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"
    UNMEASURED = "unmeasured"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class Coverage(Fact):
    expected: Count
    observed: Count
    inventory: Digest | None = None
    result: Digest | None = None

    def validate(self) -> None:
        require(self.observed <= self.expected)


@dataclass(frozen=True)
class Gate(Fact):
    lane: Digest
    exit: int
    tests_ran: Count
    count_source: Literal["junit", "summary", "none"]
    expect_zero: bool
    verdict: Literal["ok", "ZERO-RUN", "UNCOUNTED", "red"]

    def validate(self) -> None:
        expected = (
            "red"
            if self.exit
            else "UNCOUNTED"
            if self.count_source == "none"
            else "ZERO-RUN"
            if not self.tests_ran and not self.expect_zero
            else "ok"
        )
        require(self.verdict == expected)


@dataclass(frozen=True)
class Assignment(Fact):
    role: Literal["writer", "reviewer", "watcher"]
    phase: Literal["reserved", "unresolved", "confirmed", "released"]
    destination: Digest


@dataclass(frozen=True)
class Observation(Fact):
    kind: ClassVar[Kind] = "observation"
    parent: VersionRef
    subject: Literal[
        "files_present",
        "skill_discovered",
        "entry_read",
        "behavior_exercised",
        "transport_enforced",
        "gate",
        "publication",
        "assignment",
        "watch",
        "runtime",
        "evidence",
        "coverage",
        "artifact",
        "read",
        "capability",
        "test",
        "deployment",
        "walkthrough",
        "review",
        "source",
        "cost",
        "ownership",
        "policy",
    ]
    release_id: Digest
    runtime: Digest
    venue: Venue
    mode: Mode
    role: Role
    observed_at: Stamp
    outcome: ObservationStatus
    coverage: Coverage
    gaps: tuple[Gap, ...]
    gate: Gate | None = None
    publication: PublicationLike | None = None
    assignment: Assignment | None = None

    def validate(self) -> None:
        require((self.outcome == ObservationStatus.OK) == (not self.gaps))
        if self.outcome == ObservationStatus.OK:
            require(
                self.coverage.observed == self.coverage.expected
                and self.coverage.expected > 0
            )
        if self.outcome == ObservationStatus.UNMEASURED:
            require(self.coverage.observed == 0)
        require(
            (self.gate is not None) == (self.subject == "gate")
            and (self.publication is not None) == (self.subject == "publication")
            and (self.assignment is not None) == (self.subject == "assignment")
        )
        if self.subject == "watch":
            key = self.parent.ref.key
            require(
                self.role == "watcher"
                and self.parent.ref.kind == "scope"
                and self.coverage.expected > 0
                and self.coverage.inventory is not None
            )
            if self.outcome == ObservationStatus.FAILED:
                # The recorder can close a claim after its watch scope retires.
                require(
                    key.action == "assign"
                    and key.unit == key.project
                    and self.coverage.observed == 0
                    and self.coverage.result is None
                    and self.gaps == ("failed",)
                )
            else:
                require(key.action == "watch")
                if self.outcome == ObservationStatus.UNMEASURED:
                    require(
                        self.gaps == ("unmeasured",) and self.coverage.result is None
                    )
                else:
                    # OK records full response coverage, never approval of the action.
                    require(
                        self.outcome == ObservationStatus.OK
                        and self.coverage.result is not None
                    )
        if self.gate and self.gate.verdict != "ok":
            require(self.outcome != ObservationStatus.OK)
        if self.assignment and self.assignment.phase == "unresolved":
            require(self.outcome != ObservationStatus.OK)


@dataclass(frozen=True)
class Finding(Fact):
    id: Annotated[str, "finding"]
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    status: Literal["open", "fixed", "disputed", "declined"]
    round: Positive
    kind: Literal["defect", "absence"]
    anchor: Digest
    line: Count
    source_tag: Literal["last-fix", "missed-earlier", "older", "other-unit", "checks"]
    reviewers: tuple[Digest, ...]
    verified: Literal["anchored", "UNANCHORED", "waived"]
    export_tree: Annotated[str, "tree"]
    waiver: Digest | None = None

    def validate(self) -> None:
        require(bool(self.reviewers) and (self.kind == "absence") == (self.line == 0))
        require((self.waiver is not None) == (self.verified == "waived"))


@dataclass(frozen=True)
class Evidence(Fact):
    id: Digest
    field: Literal[
        "outcome",
        "coverage",
        "verdict",
        "stage",
        "revision",
        "artifact",
        "source",
        "tests_ran",
        "role",
        "exit",
        "anchor",
        "runtime",
        "cost",
        "generation",
        "digest",
        "sequence",
        "release_id",
    ]


@dataclass(frozen=True)
class Claim(Fact):
    kind: ClassVar[Kind] = "claim"
    assertion: Digest
    assertion_kind: Literal[
        "behavior",
        "cause",
        "fix",
        "safety",
        "coverage",
        "readiness",
        "finding",
        "deployment",
        "review",
        "status",
        "cost",
    ]
    status: Literal["supported", "gap", "withdrawn", "refuted", "unproven"]
    stage: Stage
    required_rungs: tuple[
        Literal[
            "read",
            "written",
            "checked",
            "reviewed",
            "live",
            "reproduction",
            "negative",
            "positive",
            "independent",
            "walkthrough",
            "source",
            "runtime",
            "test",
        ],
        ...,
    ]
    evidence: tuple[Evidence, ...]
    dependencies: tuple[VersionRef, ...]
    disposition: Literal[
        "open", "accepted", "rejected", "disputed", "pending", "waived"
    ]
    next_owner: Digest | None
    finding: Finding | None = None

    def validate(self) -> None:
        require(bool(self.dependencies and self.required_rungs))
        require(self.status != "supported" or bool(self.evidence))
        require(self.status not in {"gap", "unproven"} or self.next_owner is not None)


Record = Scope | PremiseCheckpoint | Observation | Claim


@dataclass(frozen=True)
class Withdrawal(Fact):
    reason: str

    def validate(self) -> None:
        require(any(self.reason in reasons for reasons in INVALIDATIONS.values()))


@dataclass(frozen=True)
class Event(Fact):
    ref: RecordRef
    event_id: EventID
    sequence: Positive
    provenance: Provenance
    body: Record | Withdrawal

    def validate(self) -> None:
        body = self.body
        if isinstance(body, Withdrawal):
            require(body.reason in INVALIDATIONS[self.ref.kind])
            return
        require(self.ref.kind == body.kind)
        if isinstance(body, Scope):
            require(self.ref.key.action in body.allowed)
            origin = self.provenance
            require(
                origin.source in ("person", "policy", "delegation"),
                "decision_authority",
            )
            require((body.parent is not None) == (origin.source == "delegation"))
            if origin.source in ("person", "policy"):
                require(
                    origin.role in ("person", "admin")
                    and (origin.source != "person" or origin.role == "person")
                    and (
                        origin.actor != body.actor
                        or origin.role == body.role == "person"
                    ),
                    "decision_authority",
                )
        if isinstance(body, Observation):
            if body.subject == "watch":
                require(
                    self.ref.key.action == "watch"
                    and self.provenance.source == "recorder"
                    and self.provenance.role == "recorder"
                )
            if body.publication is not None:
                require(body.publication.event_id == self.event_id)
            if body.assignment is not None:
                require(
                    self.ref.key.action == "assign" and body.parent.ref.kind == "scope"
                )
        for v in self.parents:
            k = v.ref.key
            require(
                (k.tenant, k.project) == (self.ref.key.tenant, self.ref.key.project)
                and self.ref.family != v.ref.family
            )

    @property
    def parents(self) -> tuple[VersionRef, ...]:
        if isinstance(self.body, Claim):
            return self.body.dependencies
        if isinstance(self.body, Withdrawal) or self.body.parent is None:
            return ()
        return (self.body.parent,)

    @property
    def operation(self) -> str:
        return "invalidate" if isinstance(self.body, Withdrawal) else "append"


def canonical(data: object) -> str:
    return json.dumps(
        data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def encode(event: Event) -> str:
    require(type(event) is Event)
    return canonical({"schema": SCHEMA, **event.to_dict()})


def decode(raw: str, *, stamp_codec: PublicationCodec | None = None) -> Event:
    try:
        data: dict[str, object] = json.loads(raw)
        require(type(data) is dict and data.pop("schema") == SCHEMA)
        result = Event.from_dict(data, stamp_codec=stamp_codec)
        require(encode(result) == raw)
        return result
    except ValueError, TypeError, KeyError, RecursionError, OverflowError, HarnessError:
        raise HarnessError("decision_invalid") from None
