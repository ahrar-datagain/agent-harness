"""Verify failure and recovery on authenticated immutable suite runs.

The caller supplies the approved manifest and the authority independently of
the recorder. This module executes no commands and never mutates a project.
"""

import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from harness_core import clock as clocks
from harness_core import decisions as d
from harness_core.checks import coverage
from harness_core.decisions.model import Digest, Fact, Positive
from harness_core.errors import HarnessError


@dataclass(frozen=True, kw_only=True)
class RunPin(Fact):
    """context binds normalized selection, command, settings and dependencies.

    inputs identifies effective implementation bytes excluding the approved
    check overlay. The full invocation and revision are separately pinned.
    """

    binding: coverage.CoverageBinding
    tree: Digest
    inputs: Digest
    context: Digest
    overlay: Digest
    producer: Digest
    version: Digest


@dataclass(frozen=True, kw_only=True)
class Comparison(Fact):
    key: Digest
    method: Literal["repair", "mutation", "revert"]
    before: RunPin
    after: RunPin
    delta: Digest
    failure_exit: Positive
    baseline: RunPin | None = None


Probe = Literal["test", "work", "isolation", "interval", "combined"]


@dataclass(frozen=True, kw_only=True)
class Obligation(Fact):
    """One material change. An unavailable expected predicate is malformed."""

    change: Digest
    comparison: Digest
    requirement: Digest
    check: Digest
    case_id: Digest
    body: Digest | None
    failure_class: Digest | None
    assertion: Digest | None
    probe: Probe = "test"
    workload: Digest | None = None
    budget: Digest | None = None


@dataclass(frozen=True, kw_only=True)
class CalibrationPlan(Fact):
    scope: d.VersionRef
    workflow: Digest
    manifest: Digest
    policy_version: Positive
    release_id: Digest
    writer: Digest
    integrated: Digest
    tree: Digest
    synthetic: bool
    comparisons: tuple[Comparison, ...]
    obligations: tuple[Obligation, ...]


@dataclass(frozen=True, kw_only=True)
class RunReceipt:
    pin: RunPin
    record: Digest
    sequence: int
    clean: bool
    synthetic: bool
    outcome: coverage.CoverageOutcome


@dataclass(frozen=True, kw_only=True)
class Observation(Fact):
    """Recorder facts joined to one coverage attempt by its full identity."""

    run: Digest
    shard: Digest
    case_id: Digest
    number: Positive
    evidence: Digest
    phase: Literal["body", "setup", "collection", "teardown"] | None
    body: Digest | None
    assertion: Digest | None
    failure_class: Digest | None = None
    workload: Digest | None = None
    budget: Digest | None = None
    adjacent: bool | None = None
    capped: bool | None = None


@dataclass(frozen=True, kw_only=True)
class Witness(Fact):
    change: Digest
    before: Observation | None
    after: Observation | None
    baseline: Observation | None = None


@dataclass(frozen=True, kw_only=True)
class Restoration(Fact):
    baseline_record: Digest
    delta: Digest
    inputs: Digest
    tree: Digest
    sequence: Positive
    evidence: Digest


@dataclass(frozen=True, kw_only=True)
class Rename(Fact):
    original: Digest
    current: Digest
    body: Digest
    reviewer: Digest
    origin: Literal["service", "file", "delegated-file"]
    review: Digest | None


@dataclass(frozen=True, kw_only=True)
class Pair(Fact):
    """Verified recorder link. Endpoints name the original immutable records."""

    comparison: Digest
    before_record: Digest | None
    after_record: Digest
    delta: Digest
    link: Digest | None
    flipped: tuple[Digest, ...] | None
    witnesses: tuple[Witness, ...]
    restoration: Restoration | None = None
    renames: tuple[Rename, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CalibrationReceipts:
    batch: Digest
    runs: tuple[RunReceipt, ...]
    pairs: tuple[Pair, ...]


class CalibrationVerifier(coverage.CoverageVerifier, Protocol):
    """Resolve the whole batch against current trusted pins once.

    Authenticate the exact manifest and scope, ordered executions, producer
    versions, base and test overlay, intended delta, link and its flipped IDs,
    control authorization, restore, observation pointers and non-file review
    lineage. The batch digest commits to every receipt. The inherited verify
    method checks each suite against that same resolved snapshot.
    """

    def verify_calibration(
        self, plan: CalibrationPlan, receipts: CalibrationReceipts, /
    ) -> bool: ...


@dataclass(frozen=True, kw_only=True)
class CalibrationProof:
    plan: CalibrationPlan
    batch: Digest


@dataclass(frozen=True, kw_only=True)
class CalibrationResult:
    verdict: Literal["hold", "allow"]
    reason: str | None
    pending: bool = False
    affected: tuple[Digest, ...] = ()
    # Only the outcomes returned by verify_coverage. Refusals are diagnostic.
    suites: tuple[coverage.CoverageOutcome, ...] = ()
    proof: CalibrationProof | None = None

    @property
    def next_step(self) -> str | None:
        if self.verdict == "allow":
            return None
        return "supply-evidence" if self.pending else "review-calibration"


class _Hold(Exception):
    def __init__(self, reason: str, *, pending: bool = False) -> None:
        self.reason = reason
        self.pending = pending


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise _Hold(reason)


def _known[T](value: T | None, reason: str = "unproven") -> T:
    if value is None:
        raise _Hold(reason, pending=True)
    return value


def _index[T](items: tuple[T, ...], key: Callable[[T], Digest]) -> dict[Digest, T]:
    result: dict[Digest, T] = {}
    for item in items:
        ident = key(item)
        _require(type(ident) is str, "malformed")
        _require(ident not in result, "duplicate")
        result[ident] = item
    return result


def _pin(pin: RunPin) -> None:
    _require(type(pin) is RunPin, "malformed-run")
    pin.__post_init__()
    binding = pin.binding
    binding.__post_init__()
    binding.scope.__post_init__()
    binding.scope.ref.__post_init__()
    binding.scope.ref.key.__post_init__()


def _same_run(expected: RunPin, actual: RunPin, controlled: bool) -> None:
    left, right = expected.binding, actual.binding
    _require(left.scope.ref.key.project == right.scope.ref.key.project, "wrong-project")
    _require(left.suite == right.suite, "wrong-suite")
    _require(left.revision == right.revision, "wrong-revision")
    _require(
        (expected.producer, expected.version) == (actual.producer, actual.version),
        "wrong-producer",
    )
    _require(
        expected.inputs == actual.inputs,
        "wrong-restore" if controlled else "wrong-delta",
    )
    _require(expected == actual, "binding-mismatch")


def _comparable(left: RunPin, right: RunPin) -> None:
    a, b = left.binding, right.binding
    _require(
        a.suite == b.suite
        and a.runner == b.runner
        and a.runner_version == b.runner_version
        and a.adapter == b.adapter
        and a.environment == b.environment
        and a.venue == b.venue
        and a.mode == b.mode
        and a.gate_digest == b.gate_digest
        and left.producer == right.producer
        and left.version == right.version
        and left.overlay == right.overlay
        and left.context == right.context,
        "incomparable",
    )


# A separate authorization for this experiment is also required.
_ISOLATED = frozenset({("private", "test"), ("local", "offline"), ("ci", "test")})


def _pins(plan: CalibrationPlan) -> dict[Digest, RunPin]:
    pins: dict[Digest, RunPin] = {}
    for group in plan.comparisons:
        group.__post_init__()
        old, new, base = group.before, group.after, group.baseline
        for pin in (old, new, base):
            if pin is None:
                continue
            _pin(pin)
            binding = pin.binding
            _require(
                binding.scope == plan.scope and binding.release_id == plan.release_id,
                "wrong-scope",
            )
        _require(
            new.binding.revision == plan.integrated and new.tree == plan.tree,
            "wrong-revision",
        )
        _require(old.binding.run != new.binding.run, "reused-execution")
        _require(old.inputs != new.inputs and old.tree != new.tree, "unchanged-retry")
        _comparable(old, new)
        if group.method == "repair":
            _require(base is None, "unexpected-baseline")
        else:
            _require(
                (new.binding.venue, new.binding.mode) in _ISOLATED, "unsafe-control"
            )
            base = _known(base, "missing-baseline")
            _comparable(base, new)
            _require(
                base.binding.run not in (old.binding.run, new.binding.run),
                "reused-execution",
            )
            # Invocation identifies configuration. A fresh run of the same
            # command on the restored tree may have an identical digest.
            _require(
                base.tree == new.tree and base.inputs == new.inputs, "wrong-restore"
            )
        for pin in (old, new, base):
            if pin is not None:
                _require(
                    pins.setdefault(pin.binding.run, pin) == pin, "conflicting-run"
                )
    return pins


@dataclass(frozen=True)
class _Suite:
    receipt: RunReceipt
    result: coverage.CoverageOutcome
    attempts: dict[tuple[Digest, Digest, int], coverage.Attempt]


@dataclass
class _Failures:
    """All obligations sharing a negative run contribute to its one check."""

    cases: set[Digest] = field(default_factory=set[Digest])
    exits: dict[Digest, int] = field(default_factory=dict[Digest, int])

    def reconcile(self, outcome: coverage.CoverageOutcome) -> None:
        _require(
            outcome.verdict == "hold"
            and outcome.reason == "failed"
            and set(outcome.issues) == {"failed", "nonzero-exit"}
            and outcome.failed == frozenset(self.cases)
            and not outcome.retried,
            "unrelated-failure",
        )
        for gate in outcome.gates:
            _require(gate.exit == self.exits.get(gate.lane, 0), "wrong-exit")


def _suites(
    pins: dict[Digest, RunPin],
    supplied: tuple[RunReceipt, ...],
    verifier: CalibrationVerifier,
    clock: clocks.Clock,
    checked: list[coverage.CoverageOutcome],
    synthetic: bool,
) -> dict[Digest, _Suite]:
    records: set[Digest] = set()
    for run in supplied:
        _require(type(run) is RunReceipt, "malformed-run")
        _pin(run.pin)
        _require(
            type(run.sequence) is int
            and run.sequence > 0
            and type(run.record) is str
            and re.fullmatch("[a-f0-9]{64}", run.record) is not None
            and run.record not in records,
            "malformed-run",
        )
        records.add(run.record)
        _require(run.clean is True, "dirty-run")
        _require(run.synthetic is synthetic, "wrong-origin")
    runs = _index(supplied, lambda run: run.pin.binding.run)
    _require(runs.keys() <= pins.keys(), "unexpected-run")
    for key, run in runs.items():
        checked.append(
            coverage.verify_coverage(
                pins[key].binding, run.outcome, verifier=verifier, clock=clock
            )
        )
    # Reconcile the entire submitted batch even when its first suite holds.
    for result in checked:
        if result.status != "complete":
            raise _Hold(result.reason or "unproven", pending=result.status == "pending")
    suites: dict[Digest, _Suite] = {}
    evidence: set[Digest] = set()
    for result in checked:
        key = _known(result.binding).run
        attempts: dict[tuple[Digest, Digest, int], coverage.Attempt] = {}
        for attempt in result.attempts:
            _require(attempt.evidence not in evidence, "reused-evidence")
            evidence.add(attempt.evidence)
            attempts[attempt.shard, attempt.case_id, attempt.number] = attempt
        suites[key] = _Suite(runs[key], result, attempts)
    return suites


def _renames(
    pair: Pair, writer: Digest, old: _Suite, new: _Suite
) -> dict[Digest, Rename]:
    moves: dict[Digest, Rename] = {}
    sources: set[Digest] = set()
    for move in pair.renames:
        move.__post_init__()
        _require(
            move.review is not None and move.origin == "service", "unreviewed-rename"
        )
        _require(move.reviewer != writer, "self-review")
        _require(
            move.original not in sources and move.current not in moves,
            "ambiguous-rename",
        )
        sources.add(move.original)
        moves[move.current] = move
    _require(sources.isdisjoint(moves), "ambiguous-rename")
    _require(
        sources <= old.result.required
        and moves.keys() <= new.result.required
        and sources.isdisjoint(new.result.expected)
        and moves.keys().isdisjoint(old.result.expected),
        "wrong-rename",
    )
    return moves


def _restore(
    group: Comparison, pair: Pair, base: _Suite | None, old: _Suite, new: _Suite
) -> None:
    if base is None:
        _require(pair.restoration is None, "unexpected-restore")
        return
    _require(base.result.verdict == "allow", "failed-baseline")
    restore = _known(pair.restoration, "missing-restore")
    restore.__post_init__()
    _require(
        base.receipt.record == restore.baseline_record
        and restore.delta == group.delta
        and restore.inputs == group.after.inputs
        and restore.tree == group.after.tree
        and base.receipt.sequence
        < old.receipt.sequence
        < restore.sequence
        < new.receipt.sequence,
        "wrong-restore",
    )


def _probe(item: Obligation, row: Observation, *, integrated: bool) -> None:
    if item.probe != "combined":
        return
    _require(
        _known(row.workload, "missing-observation") == item.workload, "changed-workload"
    )
    _require(_known(row.budget, "missing-observation") == item.budget, "changed-budget")
    _require(not _known(row.capped, "missing-observation"), "unsupported-cap")
    if integrated:
        _require(_known(row.adjacent, "missing-observation"), "missing-adjacent")


def _attempt(
    suite: _Suite,
    item: Obligation,
    observed: Observation | None,
    case: Digest,
    *,
    red: bool = False,
    integrated: bool = False,
) -> coverage.Attempt:
    row = _known(observed, "missing-observation")
    _require(row.run == suite.receipt.pin.binding.run, "wrong-run")
    _require(row.case_id == case, "neighbor-flip")
    result = suite.result
    _require(
        case in result.required and case in result.executed and case in result.selected,
        "missing-case",
    )
    attempt = suite.attempts.get((row.shard, case, row.number))
    _require(attempt is not None and attempt.evidence == row.evidence, "wrong-evidence")
    _require(case not in result.retried, "unchanged-retry")
    phase = _known(row.phase, "missing-observation")
    _require(phase == "body", phase + "-failure")
    _require(_known(row.body, "missing-observation") == item.body, "changed-body")
    _require(
        _known(row.assertion, "missing-observation") == item.assertion,
        "wrong-assertion",
    )
    _probe(item, row, integrated=integrated)
    actual = _known(attempt)
    if red and actual.outcome == "failed":
        _require(
            _known(row.failure_class, "missing-observation") == item.failure_class,
            "wrong-class",
        )
    if actual.outcome == "passed":
        _require(row.failure_class is None, "wrong-class")
    return actual


_UNRECOVERED = {
    "test": "integrated-failure",
    "work": "union-cost",
    "isolation": "union-isolation",
    "interval": "assumed-interval",
    "combined": "worst-combination",
}


def _compare(
    plan: CalibrationPlan,
    group: Comparison,
    pair: Pair,
    tasks: list[Obligation],
    suites: dict[Digest, _Suite],
    red: _Failures,
    affected: list[Digest],
) -> None:
    old = _known(suites.get(group.before.binding.run), "green-only")
    new = _known(suites.get(group.after.binding.run), "missing-integrated")
    base = (
        _known(suites.get(group.baseline.binding.run), "missing-baseline")
        if group.baseline
        else None
    )
    controlled = group.method != "repair"
    if not controlled:
        _require(old.receipt.pin.inputs != new.receipt.pin.inputs, "unchanged-retry")
    _same_run(group.before, old.receipt.pin, False)
    _same_run(group.after, new.receipt.pin, controlled)
    if group.baseline and base:
        _same_run(group.baseline, base.receipt.pin, True)
    _require(
        old.receipt.record == _known(pair.before_record, "green-only")
        and new.receipt.record == pair.after_record
        and old.receipt.sequence < new.receipt.sequence,
        "wrong-link",
    )
    _require(pair.delta == group.delta, "wrong-delta")
    _restore(group, pair, base, old, new)
    moves = _renames(pair, plan.writer, old, new)
    rows = _index(pair.witnesses, lambda proof: proof.change)
    _require(rows.keys() <= {item.change for item in tasks}, "unexpected-witness")
    failures: set[Digest] = set()
    moved: set[Digest] = set()
    for item in tasks:
        affected.append(item.change)
        witness = _known(rows.get(item.change), "missing-observation")
        case = item.case_id
        move = moves.get(case)
        if move is not None:
            moved.add(case)
            _require(move.body == item.body, "changed-body")
        if base:
            start = _attempt(base, item, witness.baseline, case)
            _require(start.outcome == "passed", "failed-baseline")
        else:
            _require(witness.baseline is None, "unexpected-baseline")
        failure = _attempt(
            old, item, witness.before, move.original if move else case, red=True
        )
        _require(
            failure.outcome == "failed",
            "revert-undetected" if group.method == "revert" else "failure-undetected",
        )
        failures.add(failure.case_id)
        _require(
            red.exits.setdefault(failure.shard, group.failure_exit)
            == group.failure_exit,
            "wrong-exit",
        )
        final = _attempt(new, item, witness.after, case, integrated=True)
        _require(final.outcome == "passed", _UNRECOVERED[item.probe])
        affected.pop()
    _require(moved == moves.keys(), "wrong-rename")
    red.cases.update(failures)
    _require(new.result.verdict == "allow", new.result.reason or "integrated-failure")
    _known(pair.link, "missing-link")
    flipped = _known(pair.flipped, "missing-link")
    _require(len(flipped) == len(failures) and set(flipped) == failures, "wrong-link")


def _requirements(plan: CalibrationPlan) -> dict[Digest, list[Obligation]]:
    groups: dict[Digest, list[Obligation]] = defaultdict(list)
    changes: set[Digest] = set()
    identities: set[tuple[Digest, ...]] = set()
    for item in plan.obligations:
        item.__post_init__()
        _require(
            item.body is not None
            and item.failure_class is not None
            and item.assertion is not None,
            "malformed-obligation",
        )
        if item.probe == "combined":
            _require(
                item.budget is not None and item.workload is not None,
                "malformed-obligation",
            )
        key = (
            item.comparison,
            item.requirement,
            item.check,
            item.case_id,
            _known(item.assertion),
        )
        _require(item.change not in changes and key not in identities, "duplicate")
        changes.add(item.change)
        identities.add(key)
        groups[item.comparison].append(item)
    return groups


def check_calibration(
    plan: CalibrationPlan,
    receipts: CalibrationReceipts,
    *,
    verifier: CalibrationVerifier | None,
    clock: clocks.Clock = clocks.SYSTEM,
) -> CalibrationResult:
    """Compare the complete material change set against frozen execution evidence."""
    checked: list[coverage.CoverageOutcome] = []
    affected: list[Digest] = []
    pending = False
    try:
        _require(
            type(plan) is CalibrationPlan and type(receipts) is CalibrationReceipts,
            "malformed",
        )
        plan.__post_init__()
        plan.scope.__post_init__()
        plan.scope.ref.__post_init__()
        plan.scope.ref.key.__post_init__()
        _require(
            plan.scope.ref.kind == "scope" and bool(plan.obligations),
            "malformed-obligation",
        )
        _require(
            type(receipts.batch) is str
            and re.fullmatch("[a-f0-9]{64}", receipts.batch) is not None
            and type(receipts.runs) is tuple
            and type(receipts.pairs) is tuple
            and all(type(pair) is Pair for pair in receipts.pairs),
            "malformed",
        )
        # Reject malformed attempt numbers before calling a verifier that
        # compares structural equality (True and 1 compare equal in Python).
        for pair in receipts.pairs:
            pair.__post_init__()
            for witness in pair.witnesses:
                witness.__post_init__()
                for row in (witness.before, witness.after, witness.baseline):
                    if row is not None:
                        _require(
                            type(row.number) is int and row.number > 0,
                            "malformed-attempt",
                        )
                        row.__post_init__()
        authority = _known(verifier)
        clocks.read_ns(clock=clock)
        _require(authority.verify_calibration(plan, receipts) is True, "unverified")
        pins = _pins(plan)
        tasks = _requirements(plan)
        groups = _index(plan.comparisons, lambda group: group.key)
        _require(groups.keys() == tasks.keys(), "wrong-manifest")
        pairs = _index(receipts.pairs, lambda pair: pair.comparison)
        _require(pairs.keys() <= groups.keys(), "unexpected-pair")
        suites = _suites(pins, receipts.runs, authority, clock, checked, plan.synthetic)
        reds: dict[Digest, _Failures] = defaultdict(_Failures)
        for key, group in groups.items():
            pair = _known(pairs.get(key), "missing-pair")
            _compare(
                plan,
                group,
                pair,
                tasks[key],
                suites,
                reds[group.before.binding.run],
                affected,
            )
        for run, red in reds.items():
            red.reconcile(suites[run].result)
        # A later verification can outlive an earlier approval. Judge every
        # returned suite at the same instant, including after clock rollback.
        now = clocks.utc_stamp(clocks.read_ns(clock=clock))
        for result in checked:
            _require(all(now < w.expires for w in result.waivers), "expired-waiver")
            _require(
                result.started_at is not None and result.started_at <= now,
                "invalid-start",
            )
        return CalibrationResult(
            verdict="allow",
            reason=None,
            suites=tuple(checked),
            proof=CalibrationProof(plan=plan, batch=receipts.batch),
        )
    except _Hold as stop:
        reason, pending = stop.reason, stop.pending
    except HarnessError as exc:
        reason = exc.code
    except Exception:
        reason = "unavailable"
    return CalibrationResult(
        verdict="hold",
        reason=reason,
        pending=pending,
        affected=tuple(affected),
        suites=tuple(checked),
    )
