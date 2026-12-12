"""Reconcile one suite invocation against an independently pinned inventory.

The trusted caller chooses both sources. A report, its digest, and a materialized
outcome confer no authority. No parser, repository lookup or live verifier here.
"""

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Literal, Protocol, get_args

from harness_core import clock as clocks
from harness_core import decisions as d
from harness_core.decisions.model import Digest, Fact, Stamp, canonical
from harness_core.errors import HarnessError


@dataclass(frozen=True, kw_only=True)
class CoverageBinding(Fact):
    scope: d.VersionRef
    run: Digest
    suite: Digest
    invocation: Digest
    runner: Digest
    runner_version: Digest
    adapter: Digest
    revision: Digest
    environment: Digest
    venue: d.Venue
    mode: d.Mode
    release_id: Digest
    inventory: Digest
    gate_digest: Digest


Disposition = Literal["passed", "failed", "error", "skipped", "xfail", "xpass"]
Status = Literal["complete", "pending", "invalid"]


@dataclass(frozen=True, kw_only=True)
class Attempt:
    shard: Digest
    case_id: Digest
    number: int
    outcome: Disposition
    evidence: Digest


@dataclass(frozen=True, kw_only=True)
class OptionalSkip:
    case_id: Digest
    environment: Digest
    reason: Digest
    approver: Digest
    expires: Stamp
    alternate: Digest
    approval: Digest


@dataclass(frozen=True, kw_only=True)
class EmptyPartition:
    shard: Digest
    reason: Digest
    approver: Digest
    approved_at: Stamp
    approval: Digest


@dataclass(frozen=True, kw_only=True)
class CoverageOutcome:
    binding: CoverageBinding | None
    started_at: Stamp | None
    status: Status
    verdict: Literal["allow", "hold"]
    reason: str | None
    dynamic: bool = False
    issues: tuple[str, ...] = ()
    expected: frozenset[Digest] = frozenset()
    required: frozenset[Digest] = frozenset()
    discovered: frozenset[Digest] = frozenset()
    selected: frozenset[Digest] = frozenset()
    executed: frozenset[Digest] = frozenset()
    missing: frozenset[Digest] = frozenset()
    deselected: frozenset[Digest] = frozenset()
    skipped: frozenset[Digest] = frozenset()
    failed: frozenset[Digest] = frozenset()
    errors: frozenset[Digest] = frozenset()
    retried: frozenset[Digest] = frozenset()
    xfailed: frozenset[Digest] = frozenset()
    xpassed: frozenset[Digest] = frozenset()
    waived: frozenset[Digest] = frozenset()
    attempts: tuple[Attempt, ...] = ()
    gates: tuple[d.Gate, ...] = ()
    waivers: tuple[OptionalSkip, ...] = ()
    empty_partitions: tuple[EmptyPartition, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Partition:
    shard: Digest
    cases: tuple[Digest, ...]


@dataclass(frozen=True, kw_only=True)
class Inventory:
    """Static ownership or one dynamic pool and a list of workers without assignments."""

    suite: Digest
    recorder: Digest
    partitions: tuple[Partition, ...]
    dynamic: tuple[Digest, ...] | None = None
    optional: tuple[Digest, ...] = ()
    expected_failures: tuple[Digest, ...] = ()
    waivers: tuple[OptionalSkip, ...] = ()
    empty_partitions: tuple[EmptyPartition, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Invocation:
    """Effective input digests and retry capability observed at runner startup.

    Include runner-readable environment, project files and active plugins. Loops
    inside test code or session hooks belong to gate review, outside this check.
    """

    arguments: Digest
    environment: Digest
    repository: Digest
    plugins: Digest
    argument_retry: bool | None
    environment_retry: bool | None
    repository_retry: bool | None
    plugin_retry: bool | None


def _digest(schema: str, data: object) -> Digest:
    return hashlib.sha256(canonical([schema, data]).encode()).hexdigest()


def inventory_digest(inventory: Inventory) -> Digest:
    return _digest("suite-inventory/1", asdict(inventory))


def invocation_digest(invocation: Invocation) -> Digest:
    return _digest("suite-invocation/1", asdict(invocation))


def discovery_digest(discovered: tuple[Digest, ...]) -> Digest:
    """Ordered shared discovery. Each dynamic worker supplies only this digest."""
    return _digest("suite-discovery/1", discovered)


@dataclass(frozen=True, kw_only=True)
class Selection:
    discovered: Iterable[Digest] | None
    selected: Iterable[Digest] | None
    deselected: Iterable[Digest] | None
    discovered_count: int | None
    selected_count: int | None
    deselected_count: int | None


@dataclass(frozen=True, kw_only=True)
class ReportCounts:
    attempts: int
    retries: int
    passed: int
    failed: int
    error: int
    skipped: int
    xfail: int
    xpass: int


@dataclass(frozen=True, kw_only=True)
class ShardReport:
    """Normalized counts include every attempt. Gate.tests_ran excludes skips."""

    binding: CoverageBinding | None
    gate: d.Gate | None
    report_exit: int | None
    base_judgment: Literal["pass", "failed", "rejected"] | None
    completion: Literal["completed", "interrupted", "timeout", "cancelled"] | None
    end: bool | None
    collection_errors: int | None
    counts: ReportCounts | None
    selection: Selection | None
    discovery_digest: Digest | None
    attempts: Iterable[Attempt] | None
    history_complete: bool | None
    executed_xfails: tuple[Digest, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CoverageBatch:
    binding: CoverageBinding | None
    inventory: Inventory | None
    invocation: Invocation | None
    provenance: d.Provenance | None
    started_at: Stamp | None
    gate_edited: bool | None
    reports: Iterable[ShardReport] | None
    shared_selection: Selection | None = None


class CoverageAdapter(Protocol):
    """Emit one lane per real process exit, even with internal distribution.

    Only independent worker exits can back separate lanes. In a pinned dynamic
    pool the adapter marks a successful idle lane expect_zero. It has no
    executed attempts; its only rows may be approved skips. Static partitions
    need prior, explicit approval instead.
    """

    def read(self, binding: CoverageBinding, /) -> CoverageBatch | None: ...


class CoverageVerifier(Protocol):
    """Match the entire candidate to current independent facts in one operation.

    On receipt, confirm check_coverage issued this exact outcome for this
    binding. The outcome omits the inventory's expected-failure declarations
    and the producer's retry configuration and history guarantees.
    Include the start, every attempt and gate, exact inventory, exception and
    xfail approvals, recorder and invocation. A caller-supplied receipt alone
    cannot prove any of those facts. The receiver never opens reports.
    """

    def verify(self, binding: CoverageBinding, outcome: CoverageOutcome, /) -> bool: ...


_REASONS = frozenset(
    {
        "all-skipped",
        "attempt-sequence",
        "base-judgment",
        "binding-mismatch",
        "collection-error",
        "count-mismatch",
        "deselected",
        "discovery-mismatch",
        "duplicate-shard",
        "empty",
        "empty-approval",
        "error",
        "exit-mismatch",
        "expired-waiver",
        "failed",
        "gate-edit",
        "incomplete",
        "inconsistent",
        "interrupted",
        "invalid-start",
        "invalid-waiver",
        "inventory-mismatch",
        "missing-shard",
        "mixed-skip",
        "nonzero-exit",
        "outcome",
        "partition-mismatch",
        "provenance",
        "removed",
        "retry-contradiction",
        "retry-hidden",
        "retry-history",
        "selection-mismatch",
        "shard-mismatch",
        "truncated",
        "unattributed-exit",
        "unavailable",
        "unexpected-case",
        "unexpected-shard",
        "unproven",
        "unverified",
        "xfail",
        "xpass",
    }
)


def _reason(token: str) -> bool:
    # HarnessError enforces the alphabet and length. Also require the
    # documented area_what form so a bare word cannot invent a domain reason.
    return type(token) is str and (
        token in _REASONS
        or (
            re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", token) is not None
            and HarnessError(token).code == token
        )
    )


def _primary(status: Status, reason: str | None) -> bool:
    """Check a recognized reason in the role the reader can give it."""
    if status == "complete":
        return reason in (None, "failed", "error", "retry-hidden", "xpass")
    if status == "pending":
        return reason in ("unproven", "retry-history")
    # A raised HarnessError can also produce invalid/unproven. Retry history
    # is only pending, and a nonzero exit always follows another issue.
    return reason not in (None, "retry-history", "nonzero-exit")


class _Refusal(Exception):
    """Local validation result. Keep upstream HarnessError codes separate."""

    def __init__(self, reason: str, status: Status = "invalid") -> None:
        self.reason = reason
        self.status: Status = status


def _require(ok: bool, reason: str = "inconsistent") -> None:
    if not ok:
        raise _Refusal(reason)


def _known[T](value: T | None) -> T:
    if value is None:
        raise _Refusal("unproven", "pending")
    return value


def _items[T](stream: Iterable[T] | None) -> Iterable[T]:
    value = _known(stream)
    _require(not isinstance(value, (str, bytes, bytearray, Mapping)))
    return value


def _id(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _stamp(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        return clocks.utc_stamp(clocks.parse_utc_stamp(value)) == value
    except HarnessError:
        return False


def _now(clock: clocks.Clock) -> Stamp:
    return clocks.utc_stamp(clocks.read_ns(clock=clock))


def _binding(binding: CoverageBinding) -> None:
    _require(type(binding) is CoverageBinding, "binding-mismatch")
    binding.__post_init__()
    scope = binding.scope
    scope.__post_init__()
    scope.ref.__post_init__()
    scope.ref.key.__post_init__()
    _require(scope.ref.kind == "scope" and binding.mode != "file", "binding-mismatch")


def _match(expected: CoverageBinding, actual: CoverageBinding | None) -> None:
    value = _known(actual)
    if value is not expected:
        _binding(value)
        _require(value == expected, "binding-mismatch")


def _unique(values: tuple[Digest, ...], reason: str) -> frozenset[Digest]:
    _require(type(values) is tuple and all(map(_id, values)), reason)
    found = frozenset(values)
    _require(len(found) == len(values), reason)
    return found


def _count(value: int | None, expected: int) -> None:
    _require(type(_known(value)) is int and value == expected, "count-mismatch")


def _hold(
    reason: str, status: Status = "invalid", result: CoverageOutcome | None = None
) -> CoverageOutcome:
    if not _reason(reason):
        reason = "inconsistent"
    if result is None:
        return CoverageOutcome(
            binding=None,
            started_at=None,
            status=status,
            verdict="hold",
            reason=reason,
            issues=(reason,),
        )
    return replace(
        result,
        status=status,
        verdict="hold",
        reason=reason,
        issues=tuple(dict.fromkeys((reason, *result.issues))),
        waived=frozenset(),
        waivers=(),
        empty_partitions=(),
    )


class _Trace:
    """One local index shared by the reader and the in-memory receipt check."""

    def __init__(self) -> None:
        self.gates: dict[Digest, d.Gate] = {}
        self.rows: list[Attempt] = []
        self.last: dict[Digest, Attempt] = {}
        self.results: dict[str, set[Digest]] = {k: set() for k in get_args(Disposition)}
        self.ran: Counter[Digest] = Counter()
        self.retried: set[Digest] = set()
        self.executed: set[Digest] = set()
        self.red: set[Digest] = set()
        self.nonzero: set[Digest] = set()
        self.evidence: set[Digest] = set()

    def gate(self, lane: d.Gate) -> None:
        _require(type(lane) is d.Gate)
        lane.__post_init__()
        _require(lane.lane not in self.gates, "duplicate-shard")
        self.gates[lane.lane] = lane
        if lane.exit:
            self.nonzero.add(lane.lane)

    def add(self, row: Attempt, *, dynamic: bool, no_retry: bool) -> None:
        _require(
            type(row) is Attempt
            and _id(row.case_id)
            and _id(row.shard)
            and _id(row.evidence),
            "outcome",
        )
        _require(type(row.outcome) is str and row.outcome in self.results, "outcome")
        case = row.case_id
        prior = self.last.get(case)
        _require(row.shard in self.gates, "shard-mismatch")
        if prior and prior.shard != row.shard:
            raise _Refusal("partition-mismatch" if dynamic else "shard-mismatch")
        if no_retry and (row.number != 1 or prior is not None):
            raise _Refusal("retry-contradiction")
        _require(
            type(row.number) is int
            and row.number == (prior.number + 1 if prior else 1),
            "attempt-sequence",
        )
        _require(dynamic or not self.gates[row.shard].expect_zero, "empty-approval")
        _require(row.evidence not in self.evidence, "attempt-sequence")
        self.evidence.add(row.evidence)
        self.rows.append(row)
        self.last[case] = row
        if prior:
            self.retried.add(case)
        self.results[row.outcome].add(case)
        if row.outcome != "skipped":
            self.ran[row.shard] += 1
            self.executed.add(case)
        if row.outcome in ("failed", "error", "xpass"):
            self.red.add(row.shard)

    def _issues(self) -> tuple[str, ...]:
        """Only diagnostics derivable from this prefix of the observed stream."""
        issues: list[str] = []
        if not self.nonzero <= self.red:
            issues.append("unattributed-exit")
        if self.retried & (self.results["failed"] | self.results["error"]):
            issues.append("retry-hidden")
        for outcome in ("failed", "error", "xpass"):
            if self.results[outcome]:
                issues.append(outcome)
        if self.nonzero:
            issues.append("nonzero-exit")
        return tuple(issues)

    def outcome(
        self,
        binding: CoverageBinding | None,
        start: Stamp | None,
        expected: frozenset[Digest],
        required: frozenset[Digest],
        discovered: frozenset[Digest],
        selected: frozenset[Digest],
        deselected: frozenset[Digest],
        waivers: tuple[OptionalSkip, ...],
        empty: tuple[EmptyPartition, ...],
        *,
        dynamic: bool,
    ) -> CoverageOutcome:
        issues = self._issues()
        return CoverageOutcome(
            binding=binding,
            started_at=start,
            status="complete",
            verdict="hold" if issues else "allow",
            reason=issues[0] if issues else None,
            issues=issues,
            expected=expected,
            required=required,
            discovered=discovered,
            selected=selected,
            deselected=deselected,
            executed=frozenset(self.executed),
            missing=expected - self.executed,
            skipped=frozenset(self.results["skipped"]),
            failed=frozenset(self.results["failed"]),
            errors=frozenset(self.results["error"]),
            retried=frozenset(self.retried),
            xfailed=frozenset(self.results["xfail"]),
            xpassed=frozenset(self.results["xpass"]),
            attempts=tuple(self.rows),
            gates=tuple(self.gates.values()),
            waivers=waivers,
            empty_partitions=empty,
            dynamic=dynamic,
        )


def _exceptions(result: CoverageOutcome, now: Stamp) -> frozenset[Digest]:
    start = result.started_at
    _require(_stamp(start), "invalid-start")
    start = _known(start)
    approved: set[Digest] = set()
    for part in result.empty_partitions:
        _require(
            type(part) is EmptyPartition
            and _id(part.shard)
            and part.shard not in approved
            and _id(part.approval)
            and _id(part.approver)
            and _id(part.reason)
            and _stamp(part.approved_at)
            and part.approved_at < start,
            "empty-approval",
        )
        approved.add(part.shard)
    _require(
        not approved
        if result.dynamic
        else approved == {lane.lane for lane in result.gates if lane.expect_zero},
        "empty-approval",
    )
    waived: set[Digest] = set()
    for waiver in result.waivers:
        _require(type(waiver) is OptionalSkip, "invalid-waiver")
        case = waiver.case_id
        alt = waiver.alternate
        _require(
            _id(case)
            and _id(alt)
            and _id(waiver.environment)
            and _id(waiver.reason)
            and _id(waiver.approver)
            and _id(waiver.approval)
            and waiver.environment == _known(result.binding).environment
            and case in result.expected
            and case not in result.required
            and case in result.skipped
            and case not in result.executed
            and case not in waived
            and alt in result.required
            and alt in result.executed
            and alt not in result.failed
            and alt not in result.errors
            and alt not in result.skipped
            and alt not in result.xfailed
            and alt not in result.xpassed
            and alt not in result.retried,
            "invalid-waiver",
        )
        _require(
            _stamp(waiver.expires) and waiver.expires > start and waiver.expires > now,
            "expired-waiver",
        )
        waived.add(case)
    _require(start <= now, "invalid-start")
    return frozenset(waived)


def _judge(result: CoverageOutcome, trace: _Trace, now: Stamp) -> CoverageOutcome:
    """Derive the same decision from normalized or already materialized rows."""
    zero = False
    unexpected_execution = False
    wrong_count = False
    uncounted = False
    for gate in result.gates:
        if gate.count_source == "none":
            uncounted = True
        else:
            wrong_count |= gate.tests_ran != trace.ran[gate.lane]
        zero |= not gate.expect_zero and not trace.ran[gate.lane]
        unexpected_execution |= gate.expect_zero and trace.ran[gate.lane] > 0

    if result.xfailed & trace.results["passed"]:
        return _hold("xpass", result=result)
    if unexpected_execution:
        return _hold("empty-approval", result=result)
    # A worker owns every assignment it reported, including explicit skips.
    # Check waiver eligibility separately from this disjoint-union invariant.
    if result.dynamic and result.selected != trace.last.keys():
        return _hold("partition-mismatch", result=result)
    # All diagnostics above came from validated attempts and gates. A late
    # refusal must not erase them or return a malformed approval as evidence.
    try:
        waived = _exceptions(result, now)
    except _Refusal as exc:
        return _hold(exc.reason, exc.status, result)
    result = replace(result, waived=waived)
    if "unattributed-exit" in result.issues:
        return _hold("unattributed-exit", result=result)
    if wrong_count:
        return _hold("count-mismatch", result=result)
    if uncounted:
        return _hold("unproven", "pending", result)
    if not result.executed:
        return _hold("all-skipped" if result.skipped else "empty", result=result)
    if zero:
        return _hold("empty", result=result)
    if result.discovered != result.expected:
        return _hold("removed", result=result)
    if result.deselected:
        return _hold("deselected", result=result)
    if not result.dynamic and result.selected != trace.last.keys():
        return _hold("incomplete", result=result)
    if result.skipped != waived or result.missing != waived:
        return _hold("mixed-skip", result=result)
    if result.retried - result.failed - result.errors - result.xpassed:
        return _hold("attempt-sequence", result=result)
    # A final failure with a successful process exit cannot prove an intentional red.
    if any(
        row.outcome in ("failed", "error") and not trace.gates[row.shard].exit
        for row in trace.last.values()
    ):
        return _hold(_known(result.reason), result=result)
    return result


class _Reader:
    def __init__(self, binding: CoverageBinding, batch: CoverageBatch) -> None:
        self.binding = binding
        self.batch = batch
        self.trace = _Trace()
        self.plan: dict[Digest, frozenset[Digest]] = {}
        self.expected: frozenset[Digest] = frozenset()
        self.discovered: set[Digest] = set()
        self.selected: set[Digest] = set()
        self.deselected: set[Digest] = set()
        self.shared: Digest | None = None
        self.proven_xfails: set[Digest] = set()
        self.no_retry = False
        self.pending = False

    def _plan(self, inventory: Inventory) -> None:
        _require(
            type(inventory) is Inventory
            and _id(inventory.suite)
            and inventory.suite == self.binding.suite
            and _id(inventory.recorder)
            and type(inventory.partitions) is tuple
            and type(inventory.waivers) is tuple
            and type(inventory.empty_partitions) is tuple,
            "inventory-mismatch",
        )
        ids: set[Digest] = set()
        for part in inventory.partitions:
            _require(
                type(part) is Partition
                and _id(part.shard)
                and part.shard not in self.plan,
                "inventory-mismatch",
            )
            cases = _unique(part.cases, "inventory-mismatch")
            _require(ids.isdisjoint(cases), "inventory-mismatch")
            ids.update(cases)
            self.plan[part.shard] = cases
        if inventory.dynamic is not None:
            _require(not ids, "inventory-mismatch")
            self.expected = _unique(inventory.dynamic, "inventory-mismatch")
        else:
            self.expected = frozenset(ids)
        _require(
            all(type(w) is OptionalSkip for w in inventory.waivers), "invalid-waiver"
        )
        _require(
            all(type(p) is EmptyPartition for p in inventory.empty_partitions),
            "empty-approval",
        )
        _require(
            _unique(inventory.optional, "inventory-mismatch") <= self.expected
            and _unique(inventory.expected_failures, "inventory-mismatch")
            <= self.expected
            and inventory_digest(inventory) == self.binding.inventory,
            "inventory-mismatch",
        )

    def _inputs(self, inventory: Inventory) -> None:
        batch = self.batch
        _match(self.binding, batch.binding)
        self._plan(inventory)
        origin = _known(batch.provenance)
        _require(type(origin) is d.Provenance, "provenance")
        origin.__post_init__()
        _require(
            origin.source == "recorder"
            and origin.role == "recorder"
            and origin.run == self.binding.run
            and origin.actor == inventory.recorder
            and origin.source_id == self.binding.adapter,
            "provenance",
        )
        _require(_known(batch.gate_edited) is False, "gate-edit")
        invocation = _known(batch.invocation)
        _require(type(invocation) is Invocation, "binding-mismatch")
        flags = (
            invocation.argument_retry,
            invocation.environment_retry,
            invocation.repository_retry,
            invocation.plugin_retry,
        )
        _require(
            all(flag is None or type(flag) is bool for flag in flags)
            and all(
                map(
                    _id,
                    (
                        invocation.arguments,
                        invocation.environment,
                        invocation.repository,
                        invocation.plugins,
                    ),
                )
            )
            and invocation_digest(invocation) == self.binding.invocation,
            "binding-mismatch",
        )
        self.no_retry = all(f is False for f in flags)
        if inventory.dynamic is not None:
            self.shared = self._selection(_known(batch.shared_selection), self.expected)
        else:
            _require(batch.shared_selection is None, "selection-mismatch")

    def _selection(self, selection: Selection, assigned: frozenset[Digest]) -> Digest:
        _require(type(selection) is Selection, "selection-mismatch")
        ordered = tuple(_items(selection.discovered))
        discovered = _unique(ordered, "discovery-mismatch")
        selected = _unique(tuple(_items(selection.selected)), "selection-mismatch")
        deselected = _unique(tuple(_items(selection.deselected)), "selection-mismatch")
        _require(discovered <= self.expected, "discovery-mismatch")
        _require(discovered <= assigned, "shard-mismatch")
        _require(
            selected.isdisjoint(deselected) and selected | deselected == discovered,
            "selection-mismatch",
        )
        _count(selection.discovered_count, len(discovered))
        _count(selection.selected_count, len(selected))
        _count(selection.deselected_count, len(deselected))
        self.discovered.update(discovered)
        self.selected.update(selected)
        self.deselected.update(deselected)
        return discovery_digest(ordered)

    def _report(self, report: ShardReport) -> None:
        _require(type(report) is ShardReport)
        _match(self.binding, report.binding)
        gate = _known(report.gate)
        self.trace.gate(gate)
        shard = gate.lane
        _require(shard in self.plan, "unexpected-shard")
        _require(
            type(_known(report.report_exit)) is int and report.report_exit == gate.exit,
            "exit-mismatch",
        )
        _require(_known(report.end) is True, "truncated")
        completion = _known(report.completion)
        _require(type(completion) is str and completion == "completed", "interrupted")
        _require(
            type(_known(report.collection_errors)) is int
            and not report.collection_errors,
            "collection-error",
        )
        base = _known(report.base_judgment)
        _require(
            type(base) is str and base == ("failed" if gate.exit else "pass"),
            "base-judgment",
        )
        if self.shared is None:
            _require(report.discovery_digest is None, "discovery-mismatch")
            self._selection(_known(report.selection), self.plan[shard])
            _require(not gate.expect_zero or not self.plan[shard], "empty-approval")
        else:
            _require(
                report.selection is None
                and _id(_known(report.discovery_digest))
                and report.discovery_digest == self.shared,
                "discovery-mismatch",
            )

        counts = _known(report.counts)
        _require(type(counts) is ReportCounts, "count-mismatch")
        history = report.history_complete
        _require(history is None or type(history) is bool, "retry-contradiction")
        self.pending |= history is False or (history is None and not self.no_retry)
        if self.no_retry and counts.retries:
            raise _Refusal("retry-contradiction")

        totals: Counter[str] = Counter()
        retries = 0
        xfails: set[Digest] = set()
        for row in _items(report.attempts):
            _require(
                type(row) is Attempt and _id(row.shard) and row.shard == shard,
                "shard-mismatch",
            )
            self.trace.add(row, dynamic=self.shared is not None, no_retry=self.no_retry)
            _require(row.case_id in self.expected, "unexpected-case")
            _require(
                self.shared is not None or row.case_id in self.plan[shard],
                "shard-mismatch",
            )
            retries += int(row.number > 1)
            totals[row.outcome] += 1
            if row.outcome == "xfail":
                xfails.add(row.case_id)
        _count(counts.attempts, totals.total())
        _count(counts.retries, retries)
        for key in get_args(Disposition):
            _count(getattr(counts, key), totals[key])
        proven = _unique(report.executed_xfails, "xfail")
        _require(proven <= xfails, "xfail")
        self.proven_xfails.update(proven)

    def read(self, clock: clocks.Clock) -> CoverageOutcome:
        inventory = _known(self.batch.inventory)
        start = _known(self.batch.started_at)
        _require(_stamp(start), "invalid-start")
        self._inputs(inventory)
        try:
            for report in _items(self.batch.reports):
                self._report(report)
        except _Refusal as exc:
            # Earlier validated diagnostics remain visible even if a later
            # partition lacks a field. Do not reopen the incomplete stream.
            partial = self.trace.outcome(
                self.binding,
                start,
                self.expected,
                self.expected.difference(inventory.optional),
                frozenset(self.discovered),
                frozenset(self.selected),
                frozenset(self.deselected),
                (),
                (),
                dynamic=self.shared is not None,
            )
            return _hold(exc.reason, exc.status, partial)
        result = self.trace.outcome(
            self.binding,
            start,
            self.expected,
            self.expected.difference(inventory.optional),
            frozenset(self.discovered),
            frozenset(self.selected),
            frozenset(self.deselected),
            inventory.waivers,
            inventory.empty_partitions,
            dynamic=self.shared is not None,
        )
        if self.plan.keys() != self.trace.gates.keys():
            return _hold("missing-shard", result=result)
        if self.trace.results["passed"].intersection(inventory.expected_failures):
            return _hold("xpass", result=result)
        if result.xfailed != frozenset(
            self.proven_xfails
        ) or not result.xfailed.issubset(inventory.expected_failures):
            return _hold("xfail", result=result)
        judged = _judge(result, self.trace, _now(clock))
        if self.pending and judged.status == "complete":
            return _hold("retry-history", "pending", judged)
        return judged


def _receipt(
    binding: CoverageBinding, result: CoverageOutcome, clock: clocks.Clock
) -> CoverageOutcome:
    _require(type(result) is CoverageOutcome and type(result.dynamic) is bool)
    _require(
        type(result.status) is str
        and result.status in get_args(Status)
        and type(result.verdict) is str
        and result.verdict in ("allow", "hold")
        and type(result.issues) is tuple
        and all(map(_reason, result.issues))
        and len(set(result.issues)) == len(result.issues)
        and (result.reason is None or type(result.reason) is str)
        and result.reason == (result.issues[0] if result.issues else None)
        and _primary(result.status, result.reason)
    )
    for group in (
        result.expected,
        result.required,
        result.discovered,
        result.selected,
        result.executed,
        result.missing,
        result.deselected,
        result.skipped,
        result.failed,
        result.errors,
        result.retried,
        result.xfailed,
        result.xpassed,
        result.waived,
    ):
        _require(type(group) is frozenset and all(map(_id, group)))
    _require(
        type(result.attempts) is tuple
        and type(result.gates) is tuple
        and type(result.waivers) is tuple
        and type(result.empty_partitions) is tuple
    )
    if result.binding is not None:
        _match(binding, result.binding)
    if result.started_at is not None or result.status == "complete":
        _require(_stamp(result.started_at), "invalid-start")

    trace = _Trace()
    for gate in result.gates:
        trace.gate(gate)
    for row in result.attempts:
        trace.add(row, dynamic=result.dynamic, no_retry=False)
    _require(
        result.required <= result.expected
        and result.discovered <= result.expected
        and result.selected.isdisjoint(result.deselected)
        and result.selected | result.deselected == result.discovered
    )
    candidate = trace.outcome(
        result.binding,
        result.started_at,
        result.expected,
        result.required,
        result.discovered,
        result.selected,
        result.deselected,
        result.waivers,
        result.empty_partitions,
        dynamic=result.dynamic,
    )
    if result.status != "complete":
        # A partial report can stop before its expected cases or counts
        # reconcile. Rebuild only what the validated prefix establishes.
        refusal = _hold(_known(result.reason), result.status, candidate)
        if refusal != result:
            return _hold("inconsistent", result=candidate)
        return refusal
    _require(
        result.binding is not None
        and result.discovered == result.expected == result.selected
        and not result.deselected
    )
    # Never carry a caller's fabricated detail sets through a later refusal.
    _require(
        candidate
        == replace(
            result,
            verdict=candidate.verdict,
            reason=candidate.reason,
            issues=candidate.issues,
            waived=frozenset(),
        )
    )
    checked = _judge(candidate, trace, _now(clock))
    if checked.status == "complete":
        _require(checked == result)
    return checked


def _authenticate(
    binding: CoverageBinding,
    result: CoverageOutcome,
    verifier: CoverageVerifier | None,
    clock: clocks.Clock,
) -> CoverageOutcome:
    if result.status != "complete":
        return result
    if verifier is None:
        return _hold("unproven", "pending", result)
    try:
        if verifier.verify(binding, result) is not True:
            return _hold("unverified", result=result)
        # Verification may outlive an approval or the clock may move backwards.
        now = _now(clock)
        if any(waiver.expires <= now for waiver in result.waivers):
            return _hold("expired-waiver", result=result)
        if _known(result.started_at) > now:
            return _hold("invalid-start", result=result)
        return result
    except HarnessError as exc:
        return _hold(exc.code, result=result)
    except Exception:
        return _hold("unavailable", result=result)


def check_coverage(
    binding: CoverageBinding,
    *,
    adapter: CoverageAdapter | None,
    verifier: CoverageVerifier | None,
    clock: clocks.Clock = clocks.SYSTEM,
) -> CoverageOutcome:
    """Consume exactly one project batch. Only verified complete evidence is usable."""
    try:
        _binding(binding)
        batch = _known(_known(adapter).read(binding))
        _require(type(batch) is CoverageBatch)
        result = _Reader(binding, batch).read(clock)
        return _authenticate(binding, result, verifier, clock)
    except _Refusal as exc:
        return _hold(exc.reason, exc.status)
    except HarnessError as exc:
        return _hold(exc.code)
    except Exception:
        return _hold("unavailable")


def verify_coverage(
    binding: CoverageBinding,
    outcome: CoverageOutcome,
    *,
    verifier: CoverageVerifier | None,
    clock: clocks.Clock = clocks.SYSTEM,
) -> CoverageOutcome:
    """Reconcile in memory, then authenticate once against the receiver's current pins."""
    try:
        _binding(binding)
        checked = _receipt(binding, outcome, clock)
        return _authenticate(binding, checked, verifier, clock)
    except _Refusal as exc:
        return _hold(exc.reason, exc.status)
    except HarnessError as exc:
        return _hold(exc.code)
    except Exception:
        return _hold("unavailable")
