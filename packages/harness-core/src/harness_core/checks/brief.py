"""Check the facts supplied for an independent challenge and the returned evidence.

This is a receiver-side comparison. The recorder owns the inventory and the
transport owns delivery. Neither coverage nor a watch reply grants permission.
The caller rechecks authority and time at the actual effect.
"""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field, fields, replace
from typing import Literal, Protocol, cast

from harness_core import decisions as d
from harness_core import leak
from harness_core.checks import assignment, premise, watch
from harness_core.decisions.model import Count, Digest, Fact, Positive, canonical
from harness_core.errors import HarnessError
from harness_core.leak.scan import Json

Form = Literal["json", "markdown"]
type Gap = tuple[str, int]

_REASONS = {
    "writers": "missing-writer",
    "paths": "missing-writer",
    "workflows": "missing-workflow",
    "requirements": "missing-requirement",
    "constraints": "missing-constraint",
    "observations": "missing-observation",
    "contrary": "missing-contrary",
    "risks": "missing-risk",
    "findings": "missing-finding",
    "objections": "omitted-objection",
    "limits": "missing-limit",
    "claims": "missing-claim",
    "attachments": "missing-attachment",
}
CATEGORIES = tuple(_REASONS)
_GIT = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_FINDING_ID = re.compile(r"F-[1-9][0-9]*")
_LINE_FRAGMENT = re.compile(r"#L[0-9]+(?:-L?[0-9]+)?\Z")
_LEADING = re.compile(
    r"\b(?:please confirm|obviously|clearly correct|just approve|must be right)\b", re.I
)
_CHALLENGE = (
    "Check the facts independently at the supplied revision. Try a counterexample. "
    "Report what you checked, CONFIRMED, REFUTED or UNPROVEN, the evidence "
    "at that revision and any missing proof. "
    "Include severity for each finding or watch reply."
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Export(Fact):
    repo: str
    base: str
    head: str
    tree: str


@dataclass(frozen=True)
class Subject(Fact):
    binding: premise.Binding
    question: watch.Challenge
    checkpoint: d.VersionRef | None


@dataclass(frozen=True)
class Snapshot(Fact):
    baseline: Digest
    subject_revision: Digest
    group_revision: Digest
    group_generation: Positive
    initial: bool
    subjects: tuple[Subject, ...]


@dataclass(frozen=True, kw_only=True)
class Target(Fact):
    tenant: Digest
    project: Digest
    group: Digest
    environment: Digest
    policy: Positive
    release: Digest
    run: Digest
    assignment: d.VersionRef
    generation: Positive
    mode: Literal["review", "watch"]
    exports: tuple[Export, ...] = ()
    round: Positive | None = None
    snapshot: Snapshot | None = None


@dataclass(frozen=True, kw_only=True)
class Request(Fact):
    """Fixed by the receiving controller, including the prior dispatch on return."""

    target: Target
    operation: Literal["dispatch", "return"]
    sender: Digest
    recorder: Digest
    selected: watch.Execution
    form: Form
    dispatch: Digest | None = None


@dataclass(frozen=True)
class Contributor(Fact):
    unit: Digest
    actor: Digest
    slot: d.VersionRef
    context: Digest
    model: Digest
    run: Digest
    claims: Digest
    phase: Literal["confirmed", "released"]

    @property
    def key(self) -> str:
        """A path refers to a particular assignment, even after handover."""
        return _digest(canonical([self.unit, self.actor, self.slot.to_dict()]))


@dataclass(frozen=True)
class Reference(Fact):
    path: str
    version: str
    content: Digest


@dataclass(frozen=True)
class Change(Fact):
    repo: str
    path: str
    contributor: Digest | None
    before: Digest | None
    after: Digest | None
    reference: Reference | None = None
    tracked: bool = True
    generated: bool = False


@dataclass(frozen=True)
class Origin(Fact):
    group: Digest
    repo: str
    round: Positive
    key: str
    source: str
    tree: str


@dataclass(frozen=True)
class Item(Fact):
    """Source is a versioned evidence location, never a sender-selected trust root."""

    key: str
    source: str
    text: str = field(repr=False)
    reference: Reference | None = None
    origin: Origin | None = None
    state: str | None = None
    role: Literal["author_context", "hypothesis", "departed_context"] | None = None
    author: Digest | None = None


@dataclass(frozen=True, kw_only=True)
class Manifest(Fact):
    writers: tuple[Contributor, ...]
    paths: tuple[Change, ...]
    workflows: tuple[Item, ...]
    requirements: tuple[Item, ...]
    constraints: tuple[Item, ...]
    observations: tuple[Item, ...]
    contrary: tuple[Item, ...]
    risks: tuple[Item, ...]
    findings: tuple[Item, ...]
    objections: tuple[Item, ...]
    limits: tuple[Item, ...]
    claims: tuple[Item, ...]
    attachments: tuple[Item, ...]


@dataclass(frozen=True)
class Statement(Fact):
    kind: Literal["hypothesis", "constraint", "explanation"]
    text: str = field(repr=False)
    source: str | None = None


@dataclass(frozen=True)
class Packet(Fact):
    target: Target
    manifest: Manifest
    question: str = field(repr=False)
    independent: bool
    statements: tuple[Statement, ...] = ()
    context: tuple[str, ...] = field(default=(), repr=False)
    instructions: str = _CHALLENGE


@dataclass(frozen=True)
class Anchor(Fact):
    key: str
    repo: str
    head: str
    tree: str
    path: str
    line: Count
    quote: str = field(repr=False)
    kind: Literal["defect", "absence"]
    verified: Literal["anchored", "waived", "UNANCHORED"]
    waiver: Digest | None = None


@dataclass(frozen=True)
class Assessment(Fact):
    repo: str
    head: str | None
    checked: str = field(repr=False)
    counterexample: str = field(repr=False)
    status: Literal["CONFIRMED", "REFUTED", "UNPROVEN"] | None
    anchor: str | None
    missing: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Finding(Fact):
    """A submitted finding before U50 authentication, also for SHA-256 trees."""

    key: str
    round: Positive
    repo: str
    tree: str
    state: Literal["open", "disputed", "fixed", "declined"]
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] | None
    anchor: str | None


@dataclass(frozen=True)
class Recheck(Fact):
    origin: Origin
    checked_tree: str
    state: Literal["open", "fixed", "disputed", "declined", "partial"]
    anchor: str | None


@dataclass(frozen=True)
class Answer(Fact):
    assessment: Assessment | None = None
    findings: tuple[Finding, ...] = ()
    rechecks: tuple[Recheck, ...] = ()
    anchors: tuple[Anchor, ...] = ()
    replies: tuple[watch.Verdict, ...] = ()


@dataclass(frozen=True)
class Access(Fact):
    reference: Reference
    recipient: Digest
    accessible: bool


@dataclass(frozen=True)
class QuoteWaiver(Fact):
    key: str
    round: Positive
    tree: str
    scope: Literal["quote", "closure", "review"]
    digest: Digest


@dataclass(frozen=True, kw_only=True)
class Inventory(Fact):
    """One authenticated cut, including explicit coverage of empty categories."""

    target: Target
    publisher: d.Provenance
    covered: tuple[str, ...]
    manifest: Manifest
    verified_findings: tuple[d.Finding, ...] = ()
    references: tuple[Access, ...] = ()
    waivers: tuple[QuoteWaiver, ...] = ()
    executed: watch.Execution | None = None


@dataclass(frozen=True, kw_only=True)
class Evidence:
    inventory: Inventory
    claims: tuple[assignment.Claims, ...]
    packet: bytes = field(repr=False)
    answer: bytes | None = field(default=None, repr=False)


class BriefVerifier(Protocol):
    def verify(
        self,
        request: Request,
        evidence: Evidence,
        packet: Digest,
        answer: Digest | None,
        /,
    ) -> bool:
        """Independently authenticate the complete recorder cut and transport pins.

        Resolve membership and claims at their original assignments, both
        revisions, subject bindings, accessibility, U50 proofs and quote
        exceptions, selected/executed identity, and exact delivery in one batch.
        Confirm that each historical finding belongs to a unit of the present
        group, even when its authenticated origin names an earlier group; items
        marked ``departed_context`` carry open findings of departed units as
        read-only context.
        New findings belong to the current review target. Bind a recheck's
        quote exception to that exact origin at the current round and tree.
        Check all pins against this request, including the original dispatch.
        """
        ...


@dataclass(frozen=True)
class BriefResult:
    verdict: Literal["hold", "allow"]
    reason: str | None = None
    gaps: tuple[Gap, ...] = ()
    advice: bool = False
    # Subject index, displayed reason, original reason. Extra and duplicate
    # replies use the actual reply index because no unique subject identifies them.
    problems: tuple[tuple[int, str, str], ...] = ()
    remedy: str | None = None
    statuses: tuple[str, ...] = ()
    packet_digest: str | None = None
    answer_digest: str | None = None
    contradictions: tuple[str, ...] = ()
    # Resolve indexes only inside the authorized receiver. A path absent from
    # the message has not been through the outbound privacy scan.
    unattributed: tuple[int, ...] = ()


@dataclass
class _Report:
    reason: str | None = None
    gaps: list[Gap] = field(default_factory=list[Gap])
    problems: list[tuple[int, str, str]] = field(
        default_factory=list[tuple[int, str, str]]
    )
    advice: bool = False
    statuses: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()

    def add(self, reason: str, category: str, index: int = 0) -> None:
        self.reason = self.reason or reason
        self.gaps.append((category, index))


def _validate(fact: Fact) -> None:
    """Fact checks its immediate members. Also check each nested instance."""
    fact.__post_init__()
    for member in fields(fact):
        value: object = getattr(fact, member.name)
        if isinstance(value, Fact):
            _validate(value)
        elif type(value) is tuple:
            for child in cast(tuple[object, ...], value):
                if isinstance(child, Fact):
                    _validate(child)


def _wire(message: Packet | Answer, form: Form, content: dict[str, object]) -> bytes:
    if form == "json":
        return canonical(content).encode()
    heading = "Review brief" if type(message) is Packet else "Review answer"
    # Indented JSON preserves literal author text, even embedded Markdown fences.
    lines = json.dumps(
        content, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2
    )
    return (f"# {heading}\n\n    " + lines.replace("\n", "\n    ") + "\n").encode()


def render(message: Packet | Answer, form: Form) -> bytes:
    """Exact transport representation. Serialization alone makes no decision."""
    if type(message) not in (Packet, Answer) or form not in ("json", "markdown"):
        raise HarnessError("brief_invalid")
    return _wire(message, form, message.to_dict())


def _private(gaps: tuple[Gap, ...] = ()) -> BriefResult:
    return BriefResult("hold", "brief_private", gaps, remedy="use-versioned-reference")


def _field(pointer: str) -> Gap:
    # Only public field names and positions, never the matched value.
    parts = pointer.split("/")
    if len(parts) > 1 and parts[0] == "manifest":
        parts = parts[1:]
    return parts[0], int(parts[1]) if len(parts) > 1 and parts[1].isdecimal() else 0


def _scan(
    message: Packet | Answer, form: Form, wire: bytes, rules: leak.Ruleset
) -> BriefResult | None:
    content = message.to_dict()
    if type(wire) is not bytes or _wire(message, form, content) != wire:
        return BriefResult("hold", "delivery-changed")
    # Canonical equality checks JSON (including duplicate keys) without a
    # second parse. Markdown has no JSON parser on its transport boundary.
    structured = leak.scan_fields(rules, cast(Json, content))
    raw = leak.scan_text(rules, wire)
    gaps = {_field(hit.path.removeprefix("fields/")) for hit in structured.hits}

    # scan_fields and scan_text handle values. U2 applies its filename
    # classes separately, and JSON can transport escaped binary characters.
    def inspect(value: object, location: Gap, name: str) -> None:
        if type(value) is str:
            path = _LINE_FRAGMENT.sub("", value) if name == "source" else value
            if "\x00" in value or (
                name in ("path", "file", "source") and rules.path_hits(path)
            ):
                gaps.add(location)
        elif type(value) is dict:
            for key, child in cast(dict[str, object], value).items():
                inspect(child, location, key)
        elif type(value) is list:
            for child in cast(list[object], value):
                inspect(child, location, name)

    def inspect_fields(data: dict[str, object]) -> None:
        for key, value in data.items():
            if key == "manifest":
                inspect_fields(cast(dict[str, object], value))
            elif type(value) is list:
                for index, row in enumerate(cast(list[object], value)):
                    inspect(row, (key, index), key)
            else:
                inspect(value, (key, 0), key)

    inspect_fields(content)
    if gaps or not structured.ok or not raw.ok:
        return _private(tuple(sorted(gaps)) or (("wire", 0),))
    return None


def _valid_path(path: str) -> bool:
    try:
        watch.validate_path(path)
        return True
    except HarnessError as exc:
        if exc.code != "watch_anchor":
            raise
        return False


def _valid_target(target: Target, facts: Manifest) -> bool:
    slot = target.assignment.ref
    role = "reviewer" if target.mode == "review" else "watcher"
    if (
        slot.key.tenant,
        slot.key.project,
        slot.key.unit,
        slot.key.action,
        slot.kind,
        slot.record_id,
    ) != (
        target.tenant,
        target.project,
        target.group,
        "assign",
        "observation",
        _digest(role),
    ):
        return False
    snap = target.snapshot
    if target.mode == "review":
        return bool(
            snap is None
            and target.round
            and target.exports
            and facts.writers
            and len({e.repo for e in target.exports}) == len(target.exports)
            and all(
                e.repo.strip()
                and all(_GIT.fullmatch(s) for s in (e.base, e.head, e.tree))
                for e in target.exports
            )
        )
    if not snap or not snap.subjects or target.exports or target.round is not None:
        return False
    seen: set[str] = set()
    members = {(w.actor, w.slot) for w in facts.writers}
    actors: set[str] = set()
    planning = True
    for subject in snap.subjects:
        b, q, pin = subject.binding, subject.question, subject.checkpoint
        key = b.scope.ref.key
        if (
            q.actor.premise in seen
            or not q.actor.identity.known
            or q.actor.premise != b.pending
            or q.actor.identity.actor != b.actor
            or q.actor.role != b.risk.role
            or key.action != b.risk.action
            or q.revision != b.revision
            or b.revision != snap.subject_revision
            or (key.tenant, key.project, b.policy_version, b.release_id)
            != (target.tenant, target.project, target.policy, target.release)
            or (
                q.actor.role == "writer"
                and (b.actor, b.assignment_version) not in members
            )
            or (q.blocking and pin is None)
            or (
                pin is not None
                and (
                    pin.ref != premise.checkpoint_ref(b) or pin.revision != q.generation
                )
            )
        ):
            return False
        seen.add(q.actor.premise)
        actors.add(b.actor)
        planning &= b.risk.phase in ("plan", "impact")
    # 2F computes its delta by actor, across all of that actor's assignments.
    # A neighbouring writer can have changed the same path.
    owners = {w.key for w in facts.writers if w.actor in actors}
    changed = planning and any(
        row.contributor in owners and row.before != row.after for row in facts.paths
    )
    return snap.initial == (planning and not changed)


def _publisher(request: Request, evidence: Evidence) -> str | None:
    inv = evidence.inventory
    target, publisher = inv.target, inv.publisher
    writers = inv.manifest.writers
    if (
        publisher.source != "recorder"
        or publisher.role != "recorder"
        or publisher.actor != request.recorder
        or request.recorder in (request.sender, request.selected.identity.actor)
        or set(inv.covered) != set(CATEGORIES)
        or len(inv.covered) != len(CATEGORIES)
        or len(evidence.claims) != len(writers)
        or not inv.manifest.workflows
        or not inv.manifest.requirements
        or not inv.manifest.observations
    ):
        return "unverified-inventory"
    pins: Counter[tuple[str, str]] = Counter()
    for claims in evidence.claims:
        if type(claims) is not assignment.Claims:
            return "unverified-inventory"
        digest = assignment.claims_digest(claims)
        if isinstance(digest, assignment.Result):
            return digest.reason or "unverified-inventory"
        if (claims.tenant, claims.project, claims.group) != (
            target.tenant,
            target.project,
            target.group,
        ):
            return "unverified-inventory"
        pins[claims.unit, digest] += 1
    members: set[str] = set()
    for writer in writers:
        key = writer.slot.ref.key
        member = writer.key
        if (
            member in members
            or writer.actor == request.recorder
            or not pins[writer.unit, writer.claims]
            or (key.tenant, key.project, key.unit, key.action, writer.slot.ref.kind)
            != (target.tenant, target.project, writer.unit, "assign", "observation")
            or writer.slot.ref.record_id != _digest("writer")
        ):
            return "unverified-inventory"
        members.add(member)
        pins[writer.unit, writer.claims] -= 1
    for change in inv.manifest.paths:
        if change.contributor is not None and change.contributor not in members:
            return "unverified-inventory"
    return None


def _reference_key(
    row: Item | Change, access: set[Reference]
) -> tuple[Item | Change, str] | None:
    ref = row.reference
    if isinstance(row, Change):
        text = row.path
        descriptor = replace(row, path="", reference=None)
    else:
        text = row.text
        descriptor = replace(row, text="", reference=None)
    if ref is None:
        return descriptor, _digest(text)
    if (
        ref not in access
        or not ref.version.strip()
        or not _valid_path(ref.path)
        or (text and _digest(text) != ref.content)
    ):
        return None
    return descriptor, ref.content


def _compare(
    packet: Packet, inv: Inventory, recipient: str, report: _Report
) -> tuple[int, ...]:
    """One indexed comparison. The receiver's inventory is a lower bound."""
    expected, actual = inv.manifest, packet.manifest
    readable = {
        a.reference for a in inv.references if a.recipient == recipient and a.accessible
    }
    supplied = set(actual.writers)
    for index, writer in enumerate(expected.writers):
        if writer not in supplied:
            report.add("missing-writer", "writers", index)

    unattributed: list[int] = []
    for category in CATEGORIES[1:]:
        sent: tuple[Item | Change, ...] = getattr(actual, category)
        required: tuple[Item | Change, ...] = getattr(expected, category)
        available: set[tuple[Item | Change, str]] = set()
        for index, row in enumerate(sent):
            resolved = _reference_key(row, readable)
            if resolved is None:
                report.add("unverified-reference", category, index)
            else:
                available.add(resolved)
        for index, row in enumerate(required):
            if isinstance(row, Change):
                if row.before == row.after and row.before is not None:
                    continue
                if row.contributor is None:
                    unattributed.append(index)
                    report.add("unattributed", category, index)
                    continue
                if (row.before is None and row.after is None) or (
                    not row.reference and not _valid_path(row.path)
                ):
                    report.add("unverified-inventory", category, index)
            elif (
                not row.key.strip()
                or not row.source.strip()
                or (not row.text.strip() and row.reference is None)
                or (
                    category == "attachments"
                    and (row.role != "author_context" or not row.author)
                )
                or (category == "claims" and row.role != "hypothesis")
                or (
                    category == "findings"
                    and (
                        not row.origin
                        or row.role not in (None, "departed_context")
                        or not row.origin.repo.strip()
                        or not _FINDING_ID.fullmatch(row.origin.key)
                        or row.origin.key != row.key
                        or row.origin.source != row.source
                        or not row.state
                        or not _GIT.fullmatch(row.origin.tree)
                    )
                )
            ):
                report.add("unverified-inventory", category, index)
            needed = _reference_key(row, readable)
            if needed is None:
                report.add("unverified-reference", category, index)
            elif needed not in available:
                report.add(_REASONS[category], category, index)
    return tuple(unattributed)


def _question(packet: Packet, expected: Manifest, report: _Report) -> None:
    if (
        not packet.question.strip()
        or not packet.independent
        or packet.instructions != _CHALLENGE
    ):
        report.add("leading-only", "independent")
    sourced = {(item.source, item.text) for item in expected.constraints}
    report.advice = bool(_LEADING.search(packet.question)) or any(
        _LEADING.search(t) for t in packet.context
    )
    for index, statement in enumerate(packet.statements):
        report.advice |= bool(_LEADING.search(statement.text))
        if statement.kind == "explanation" or not statement.text.strip():
            report.add("leading-only", "statements", index)
        elif (
            statement.kind == "constraint"
            and (statement.source, statement.text) not in sourced
        ):
            report.add("unsourced-constraint", "statements", index)


def _watch(
    snap: Snapshot,
    answer: Answer,
    selected: watch.Execution,
    executed: watch.Execution | None,
    report: _Report,
) -> None:
    if answer.assessment or answer.findings or answer.rechecks or answer.anchors:
        report.add("inventory", "answer")
    questions = tuple(s.question for s in snap.subjects)
    result = watch.validate_verdicts(
        questions, answer.replies, selected=selected, executed=executed
    )
    if result.complete:
        report.statuses = tuple(reply.status for reply in result.answers)
        report.contradictions = result.contradictions
        return

    def token(reason: str) -> str:
        return "no-anchor" if reason == "unanchored" else reason

    primary = token(result.reason or "incomplete")
    if not result.problems:
        report.add(primary, "replies")
        return
    index = {q.actor.premise: i for i, q in enumerate(questions)}
    positions: dict[str, list[int]] = {}
    for i, reply in enumerate(answer.replies):
        positions.setdefault(reply.premise, []).append(i)
    duplicates: Counter[str] = Counter()
    for key, reason in result.problems:
        if reason in ("extra", "duplicate"):
            if reason == "duplicate":
                duplicates[key] += 1
            i = positions[key][duplicates[key]]
            report.add(primary, "replies", i)
        else:
            i = index[key]
            report.add(primary, "subjects", i)
        report.problems.append((i, token(reason), reason))


def _review(inv: Inventory, answer: Answer, report: _Report) -> None:
    target = inv.target
    exports = {e.repo: e for e in target.exports}
    anchors = {a.key: a for a in answer.anchors}
    if len(anchors) != len(answer.anchors) or answer.replies:
        report.add("inventory", "answer")

    def current(repo: str, key: str | None) -> Anchor | None:
        a = anchors.get(key) if key else None
        export = exports.get(repo)
        if not (
            a
            and export
            and a.repo == repo
            and export.head == a.head
            and export.tree == a.tree
            and _valid_path(a.path)
        ):
            return None
        if a.kind == "absence":
            if a.line or a.quote:
                return None
        elif not a.line or (not a.quote.strip() and a.verified != "waived"):
            return None
        return a

    waivers = set(inv.waivers)

    def anchored(a: Anchor | None, finding: Finding | Recheck | None = None) -> bool:
        if not a:
            return False
        if a.verified == "anchored":
            return a.waiver is None
        if (
            a.verified != "waived"
            or not a.waiver
            or not finding
            or finding.state != "open"
            or not target.round
        ):
            return False
        key = finding.key if isinstance(finding, Finding) else finding.origin.key
        return QuoteWaiver(key, target.round, a.tree, "quote", a.waiver) in waivers

    assessment = answer.assessment
    if not assessment:
        report.add("missing-answer", "assessment")
    else:
        export = exports.get(assessment.repo)
        if not export or assessment.head != export.head:
            report.add("stale", "revision")
        if not assessment.checked.strip():
            report.add("missing-check", "checked")
        if not assessment.counterexample.strip():
            report.add("missing-counterexample", "counterexample")
        if assessment.status is None:
            report.add("missing-status", "status")
        else:
            report.statuses = (assessment.status,)
        if (assessment.status == "UNPROVEN") != bool(
            assessment.missing and assessment.missing.strip()
        ):
            report.add("missing-proof", "missing")
        if not anchored(current(assessment.repo, assessment.anchor)):
            report.add("no-anchor", "anchor")

    verified = {(f.export_tree, f.round, f.id): f for f in inv.verified_findings}
    if len(verified) != len(inv.verified_findings):
        report.add("unverified-inventory", "findings")
    seen: set[tuple[str, int, str]] = set()
    for i, f in enumerate(answer.findings):
        key = (f.tree, f.round, f.key)
        if key in seen or f.round != target.round or not _FINDING_ID.fullmatch(f.key):
            report.add("inventory", "findings", i)
        seen.add(key)
        if f.severity is None:
            report.add("missing-severity", "severity", i)
        anchor = current(f.repo, f.anchor)
        if not anchor or anchor.tree != f.tree or not anchored(anchor, f):
            report.add("no-anchor", "anchor", i)
            continue
        # Native S15 verification receipts are SHA-1 only. For SHA-256 the
        # batch verifier authenticates the full, unmodified U50 evidence.
        if len(f.tree) == 40:
            receipt = verified.get(key)
            if (
                not receipt
                or receipt.severity != f.severity
                or receipt.status != f.state
                or receipt.kind != anchor.kind
                or receipt.line != anchor.line
                or receipt.anchor != _digest(canonical(anchor.to_dict()))
                or receipt.verified != anchor.verified
                or receipt.waiver != anchor.waiver
            ):
                report.add("no-anchor", "anchor", i)
    if verified.keys() - seen:
        report.add("inventory", "findings")

    checks = {r.origin: r for r in answer.rechecks}
    if len(checks) != len(answer.rechecks):
        report.add("inventory", "rechecks")
    for i, history in enumerate(inv.manifest.findings):
        origin = history.origin
        if not origin or history.role == "departed_context":
            continue
        check = checks.pop(origin, None)
        destination = exports.get(origin.repo)
        if not check or not destination or check.checked_tree != destination.tree:
            report.add("missing-recheck", "rechecks", i)
        elif not anchored(current(origin.repo, check.anchor), check):
            report.add("no-anchor", "rechecks", i)
    if checks:
        report.add("inventory", "rechecks")


def check_brief(
    request: Request,
    packet: Packet,
    evidence: Evidence,
    *,
    verifier: BriefVerifier | None,
    rules: leak.Ruleset | None,
    answer: Answer | None = None,
) -> BriefResult:
    """Compare one actual exchange. Receiver policy selects PRODUCT or STRICT.

    The caller constructs its per-project list. An absent configuration
    fails, while an explicitly empty list is configured.
    """
    try:
        if (
            type(rules) is not leak.Ruleset
            or not rules.has_denylist
            or rules.classes not in (leak.PRODUCT, leak.STRICT)
        ):
            return _private()
        if (
            type(request) is not Request
            or type(packet) is not Packet
            or type(evidence) is not Evidence
            or type(evidence.inventory) is not Inventory
            or type(evidence.claims) is not tuple
            or (answer is not None and type(answer) is not Answer)
        ):
            return BriefResult("hold", "brief_invalid")
        inv = evidence.inventory
        for fact in (request, packet, inv):
            _validate(fact)
        if failure := _scan(packet, request.form, evidence.packet, rules):
            return failure
        submitted = hashlib.sha256(evidence.packet).hexdigest()
        received = None
        if answer is not None:
            _validate(answer)
            if evidence.answer is None:
                return BriefResult("hold", "delivery-changed")
            if failure := _scan(answer, request.form, evidence.answer, rules):
                return failure
            received = hashlib.sha256(evidence.answer).hexdigest()
        elif evidence.answer is not None:
            return BriefResult("hold", "delivery-changed")
        returning = request.operation == "return"
        if returning and request.dispatch != submitted:
            return BriefResult("hold", "delivery-changed")
        if not returning and (
            request.dispatch is not None
            or answer is not None
            or inv.executed is not None
        ):
            return BriefResult("hold", "inventory")
        if (
            verifier is None
            or verifier.verify(request, evidence, submitted, received) is not True
        ):
            return BriefResult("hold", "unverified-inventory")
        if reason := _publisher(request, evidence):
            return BriefResult("hold", reason)
        report = _Report()
        target, selected = request.target, request.selected
        writers = inv.manifest.writers
        if (
            packet.target != target
            or inv.target != target
            or not _valid_target(target, inv.manifest)
        ):
            report.add("stale", "target")
        if not selected.identity.known:
            report.add("unverified-model", "recipient")
        if selected.identity.actor == request.sender or any(
            w.actor == selected.identity.actor or w.context == selected.context
            for w in writers
        ):
            report.add("self", "recipient")
        _question(packet, inv.manifest, report)
        unknown = _compare(packet, inv, selected.identity.actor, report)
        if returning:
            if answer is None:
                report.add("missing-answer", "answer")
            elif target.snapshot:
                _watch(target.snapshot, answer, selected, inv.executed, report)
            else:
                if inv.executed != selected:
                    report.add("execution-changed", "recipient")
                _review(inv, answer, report)
        if report.reason:
            return BriefResult(
                "hold",
                report.reason,
                tuple(dict.fromkeys(report.gaps)),
                report.advice,
                tuple(report.problems),
                unattributed=unknown,
            )
        return BriefResult(
            "allow",
            advice=report.advice,
            statuses=report.statuses,
            packet_digest=submitted,
            answer_digest=received,
            contradictions=report.contradictions,
        )
    except HarnessError as exc:
        return BriefResult("hold", exc.code)
    except Exception:
        return BriefResult("hold", "unavailable")
