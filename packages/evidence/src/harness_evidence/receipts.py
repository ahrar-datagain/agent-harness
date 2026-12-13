"""Bind a private command to one consent, one workspace and an observed invocation."""

import hashlib
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast

from harness_core import clock, leak
from harness_core import decisions as d
from harness_core.checks import brief, claims, review
from harness_core.checks import coverage as c
from harness_core.decisions.contract import READ_BUDGET
from harness_core.decisions.model import Count, Digest, Fact, Positive, Stamp
from harness_core.errors import HarnessError

from . import run, workspace
from .artifacts import Archives, digest, require
from .pytest_events import Report, tested


def judge_version() -> str:
    return digest(
        *(
            hashlib.sha256(Path(p).read_bytes()).hexdigest()
            for p in (c.__file__, __file__)
        )
    )


@dataclass(frozen=True)
class ExceptionCase(Fact):
    case: Digest
    alternate: Digest
    reason: Digest
    expires: Stamp


@dataclass(frozen=True)
class PluginPin(Fact):
    key: Digest
    content: Digest
    local: bool
    distribution: str = field(compare=False)
    version: str = field(compare=False)


@dataclass(frozen=True)
class Plan(Fact):
    """The human's selection. Never populated from a later test result."""

    unit: Digest
    generation: Digest
    descriptor: Digest
    person: Digest
    command: Digest
    executable: Digest
    runtime: Digest
    timeout: Positive
    expires: Stamp
    approved_at: Stamp
    origin: Digest
    controls: Digest | None
    cases: tuple[Digest, ...]
    xfails: tuple[Digest, ...]
    exceptions: tuple[ExceptionCase, ...]
    excluded: tuple[Digest, ...] = ()
    kinds: tuple[str, ...] = ()
    hook_files: tuple[PluginPin, ...] | None = None
    approved_commit: str | None = None

    @property
    def recorder(self) -> str:
        return digest(self.unit, "recorder")

    @property
    def suite(self) -> str:
        return digest(self.unit, "local")

    def selection(
        self,
        observed: tuple[str, ...] = (),
        *,
        skipped: frozenset[str] | None = None,
        finished: Stamp | None = None,
    ) -> c.Inventory:
        # Keep absences in the expected set. Only the original floor can grant
        # an exception. Extra cases live for this invocation alone.
        additions = sorted(set(observed).difference(self.cases))
        active = tuple(
            w for w in self.exceptions if finished is None or w.expires > finished
        )
        waivers = tuple(
            c.OptionalSkip(
                case_id=w.case,
                environment=self.runtime,
                reason=w.reason,
                approver=self.person,
                expires=w.expires,
                alternate=w.alternate,
                approval=digest("approval", self.generation, w.to_dict()),
            )
            for w in active
            # The signed plan retains each permission. An actual run may
            # present an exception to coverage only for a matching skip.
            if skipped is None or w.case in skipped
        )
        return c.Inventory(
            suite=self.suite,
            recorder=self.recorder,
            partitions=(
                c.Partition(shard=self.suite, cases=(*self.cases, *additions)),
            ),
            optional=tuple(w.case for w in active),
            expected_failures=self.xfails,
            waivers=waivers,
        )

    @property
    def inventory(self) -> str:
        return c.inventory_digest(self.selection())


@dataclass(frozen=True)
class Input(Fact):
    grant: d.VersionRef
    run: Digest
    tree: str
    commit: str
    manifest: Digest
    files: Count
    working: Digest | None
    dirty: bool | None
    worktree: Digest
    adapter: Digest
    judge: Digest
    runtime: Digest
    roots: Digest
    admitted_at: Stamp

    @property
    def release(self) -> str:
        return digest(
            "local-only",
            self.grant.ref.key.tenant,
            self.grant.ref.key.project,
            self.run,
        )


@dataclass(frozen=True)
class Case(Fact):
    case_id: Digest
    number: Positive
    outcome: c.Disposition
    called: bool
    phases: tuple[str, ...]
    starts: Count
    returns: Count
    active: bool


@dataclass(frozen=True)
class Measurement(Fact):
    """The two inventories have different issuers, even if the digests coincide."""

    inputs: Input
    approved_inventory: Digest
    run_inventory: Digest
    started: Stamp
    finished: Stamp
    code: int
    status: int
    cause: Literal["exit", "signal", "timeout", "cancelled"]
    cleanup: bool
    left_count: Count
    remaining: Count
    gap: str | None
    created: Count
    version: str | None
    controls: Digest | None
    retry: bool
    discovered: tuple[Digest, ...]
    selected: tuple[Digest, ...]
    deselected: tuple[Digest, ...]
    attempts: tuple[Case, ...]
    errors: Count
    report_exit: int | None
    copied: Count
    origins: Digest | None
    kinds: tuple[str, ...]
    issued: Digest | None = None
    hook_files: tuple[PluginPin, ...] | None = None

    def observation_gap(self, plan: Plan) -> str | None:
        if self.report_exit is None:
            return None
        if len(self.selected) != len(self.kinds) or len(plan.cases) != len(plan.kinds):
            return "check_kind"
        kinds = dict(zip(self.selected, self.kinds, strict=True))
        for case, kind in zip(plan.cases, plan.kinds, strict=True):
            if case in kinds and kinds[case] != kind:
                return "check_kind"
        for attempt in self.attempts:
            if attempt.outcome != "passed" or kinds.get(attempt.case_id) != "python":
                continue
            if attempt.starts > 1:
                return "check_repeated"
            if not attempt.starts:
                return "check_uncalled"
            if attempt.returns != 1 or not attempt.active:
                return "check_unreturned"
        return None

    def gate(self, plan: Plan) -> d.Gate:
        count = sum(row.outcome != "skipped" for row in self.attempts)
        source = "none" if self.report_exit is None else "summary"
        verdict = (
            "red"
            if self.code
            else "UNCOUNTED"
            if source == "none"
            else "ZERO-RUN"
            if not count
            else "ok"
        )
        return d.Gate(plan.suite, self.code, count, source, False, verdict)


@dataclass(frozen=True)
class Approval:
    pin: d.VersionRef
    plan: Plan
    argv: tuple[str, ...] = field(repr=False)
    names: tuple[str, ...] = field(repr=False)
    sources: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Start:
    approval: Approval
    pin: d.VersionRef
    inputs: Input
    previous: d.VersionRef | None = None


class UnreadableFormat(HarnessError):
    def __init__(self, stamp: str) -> None:
        super().__init__("check_shape")
        self.stamp = stamp


@dataclass(frozen=True)
class Reading:
    plan: Plan
    result: Measurement | None
    outcome: c.CoverageOutcome | None
    digest: str
    dated: bool = False
    earlier: bool = False
    clock_reversed: bool = False
    previous_finish: bool = False

    @property
    def unfinished(self) -> bool:
        return self.result is None or self.previous_finish

    @property
    def extra(self) -> frozenset[str]:
        return frozenset(self.result.discovered if self.result else ()).difference(
            self.plan.cases
        )

    @property
    def successful(self) -> bool:
        """A shell chain needs the whole suite, with any approved skips honored."""
        return self._satisfied(whole=True)

    @property
    def approved_pass(self) -> bool:
        return "python" in self.plan.kinds and self.accepted

    @property
    def accepted(self) -> bool:
        """The displayed pass count never credits a skip."""
        return self._satisfied(whole=False)

    def _satisfied(self, *, whole: bool) -> bool:
        m = self.result
        o = self.outcome
        if (
            self.earlier
            or self.clock_reversed
            or self.previous_finish
            or not m
            or not o
            or m.gap
            or m.observation_gap(self.plan)
            or m.code
            or m.status
            or m.errors
            or m.deselected
            or m.cause != "exit"
        ):
            return False
        if (
            self.plan.hook_files is None
            or m.hook_files != self.plan.hook_files
            or m.controls != self.plan.controls
            or m.report_exit != m.code
            or not m.copied
            or not self.plan.cases
        ):
            return False
        rows = {a.case_id: a for a in m.attempts}
        if (
            len(rows) != len(m.attempts)
            or set(rows) != set(m.selected)
            or set(m.selected) != set(m.discovered)
            or len(m.selected) != len(rows)
            or len(m.discovered) != len(rows)
        ):
            return False
        complete = o.status == "complete" and o.verdict == "allow"
        approved = set(self.plan.cases)
        if not approved.issubset(rows) or (whole and not complete):
            return False
        expected_failures = set(self.plan.xfails)
        for key in rows if whole else approved:
            a = rows[key]
            if a.number != 1:
                return False
            # Coverage verifies the substitute, environment and expiry at
            # finish. Only an approved case can use that exact exception.
            if whole and a.outcome == "skipped" and key in approved and key in o.waived:
                continue
            if a.outcome != "passed" or not a.called or key in expected_failures:
                return False
        if complete:
            return True
        # A skip or expected failure outside the approved list is still a
        # whole-suite hold. This sentence can only describe the signed floor.
        return (
            o.reason in ("mixed-skip", "xfail")
            and bool(self.extra)
            and all(
                a.number == 1 and a.outcome in ("passed", "skipped", "xfail")
                for a in rows.values()
            )
            and len(o.attempts) == len(rows)
        )


def _answer(outcome: c.CoverageOutcome) -> str:
    return digest(
        outcome.status,
        outcome.verdict,
        outcome.issues,
        outcome.started_at,
        [(a.case_id, a.number, a.outcome, a.evidence) for a in outcome.attempts],
        [g.to_dict() for g in outcome.gates],
        sorted(outcome.waived),
    )


@dataclass
class Source:
    """One lane per process. The report alone never chooses its own binding."""

    plan: Plan
    result: Measurement
    inventory: c.Inventory
    origin: d.Provenance
    invocation: c.Invocation
    binding: c.CoverageBinding
    issued: c.CoverageOutcome | None = None

    def read(self, binding: c.CoverageBinding, /) -> c.CoverageBatch:
        require(binding == self.binding)
        m = self.result
        attempts = tuple(
            c.Attempt(
                shard=self.plan.suite,
                case_id=a.case_id,
                number=a.number,
                outcome=a.outcome,
                evidence=digest(m.inputs.run, a.to_dict()),
            )
            for a in m.attempts
        )
        counts = Counter(a.outcome for a in m.attempts)
        selection = c.Selection(
            discovered=m.discovered,
            selected=m.selected,
            deselected=m.deselected,
            discovered_count=len(m.discovered),
            selected_count=len(m.selected),
            deselected_count=len(m.deselected),
        )
        report = c.ShardReport(
            binding=binding,
            gate=m.gate(self.plan),
            report_exit=m.report_exit,
            base_judgment="failed" if m.code else "pass",
            completion="completed" if m.cause == "exit" else "interrupted",
            end=m.report_exit is not None,
            collection_errors=m.errors,
            counts=c.ReportCounts(
                attempts=len(attempts),
                retries=sum(a.number > 1 for a in m.attempts),
                passed=counts["passed"],
                failed=counts["failed"],
                error=counts["error"],
                skipped=counts["skipped"],
                xfail=counts["xfail"],
                xpass=counts["xpass"],
            ),
            selection=selection,
            discovery_digest=None,
            attempts=attempts,
            history_complete=True,
            executed_xfails=tuple(
                dict.fromkeys(
                    a.case_id for a in m.attempts if a.called and a.outcome == "xfail"
                )
            ),
        )
        return c.CoverageBatch(
            binding=binding,
            inventory=self.inventory,
            invocation=self.invocation,
            provenance=self.origin,
            started_at=m.started,
            gate_edited=m.controls != self.plan.controls,
            reports=(report,),
        )

    def verify(self, binding: c.CoverageBinding, outcome: c.CoverageOutcome, /) -> bool:
        m = self.result
        if self.issued is not None and outcome != self.issued:
            return False
        return (
            not m.gap
            and not m.observation_gap(self.plan)
            and m.cause == "exit"
            and m.report_exit == m.code == m.status
            and m.copied > 0
            and binding == self.binding == outcome.binding
            and outcome.started_at == m.started
            and outcome.gates == (m.gate(self.plan),)
            and outcome.expected == frozenset(self.inventory.partitions[0].cases)
            and outcome.selected == frozenset(m.selected)
            and not outcome.dynamic
            and outcome.waivers == self.inventory.waivers
            and outcome.xfailed.issubset(self.plan.xfails)
            and len(outcome.attempts) == len(m.attempts)
            and all(
                a.shard == self.plan.suite
                and a.case_id == row.case_id
                and a.number == row.number
                and a.outcome == row.outcome
                and a.evidence == digest(m.inputs.run, row.to_dict())
                for a, row in zip(outcome.attempts, m.attempts, strict=True)
            )
        )

    def decide(self, now: clock.Clock) -> c.CoverageOutcome:
        self.issued = c.check_coverage(
            self.binding, adapter=self, verifier=self, clock=now
        )
        if self.result.issued is None:
            return self.issued
        require(_answer(self.issued) == self.result.issued, "check_judgment")
        return c.verify_coverage(self.binding, self.issued, verifier=self, clock=now)


def _readable(*views: d.View) -> None:
    for view in views:
        if view.gaps:
            for reason in view.gaps:
                if reason in ("decision_format", "decision_sqlite_version"):
                    raise HarnessError(reason)
            raise HarnessError("check_store")


def _counter(view: d.View) -> tuple[int, int, int]:
    _readable(view)
    if view.status == "missing":
        return 0, 0, 0
    if view.version is None or view.sequence is None:
        raise HarnessError("check_store")
    return view.version.revision, view.sequence, view.version.ref.key.scope_revision


def _tagged(origin: d.Provenance, kind: str, tag: str) -> bool:
    return origin.role == origin.source == kind and origin.source_id == tag


def _origin(plan: Plan, inputs: Input) -> d.Provenance:
    return d.Provenance(
        "recorder",
        inputs.adapter,
        digest(inputs.to_dict()),
        plan.recorder,
        "recorder",
        inputs.run,
    )


def _judge(plan: Plan, m: Measurement) -> c.CoverageOutcome | None:
    # This is the original local judgment. Current grant standing and the
    # expiry notice use the reader clock separately. Never authorize a new effect here.
    now = clock.ManualClock(clock.parse_utc_stamp(m.finished))
    inputs = m.inputs
    require(plan.inventory == m.approved_inventory)
    inventory = plan.selection(
        m.discovered,
        skipped=frozenset(a.case_id for a in m.attempts if a.outcome == "skipped"),
        finished=m.finished,
    )
    require(c.inventory_digest(inventory) == m.run_inventory)
    if plan.controls is None or m.report_exit is None:
        return None
    invocation = c.Invocation(
        arguments=plan.command,
        environment=inputs.runtime,
        repository=m.controls or digest("missing"),
        plugins=digest("plugins", m.controls, m.version),
        argument_retry=False,
        environment_retry=m.retry,
        repository_retry=m.retry,
        plugin_retry=m.retry,
    )
    export = brief.Export(plan.unit, inputs.commit, inputs.commit, inputs.tree)
    binding = c.CoverageBinding(
        scope=inputs.grant,
        run=inputs.run,
        suite=plan.suite,
        invocation=c.invocation_digest(invocation),
        runner=digest("pytest"),
        runner_version=digest(m.version),
        adapter=inputs.adapter,
        revision=review.revision((export,)),
        environment=inputs.runtime,
        venue="local",
        mode="test",
        release_id=inputs.release,
        inventory=m.run_inventory,
        gate_digest=digest(plan.command, plan.controls, plan.inventory),
    )
    return Source(
        plan, m, inventory, _origin(plan, inputs), invocation, binding
    ).decide(now)


class Recorder:
    """The CLI supplies the resolved project and guards each publication with consent."""

    def __init__(
        self,
        store: d.DecisionStore,
        common: str,
        worktree: str,
        descriptor: str,
        generation: str,
    ):
        self.store = store
        self.unit = digest("local/1", store.tenant, store.project, common)
        self.worktree = worktree
        self.descriptor = descriptor
        self.generation = generation
        self.archives = Archives(store)
        self.scope = d.Family(
            self.unit, "test", "scope", digest(self.unit, "permission")
        )
        self.slot = d.Family(
            self.unit, "test", "observation", digest(self.unit, "start", worktree)
        )

    def _now(self) -> str:
        return clock.utc_stamp(clock.read_ns(clock=self.store.clock))

    def _ref(self, f: d.Family, generation: int, inputs: str) -> d.RecordRef:
        return d.RecordRef(
            d.DecisionKey(
                self.store.tenant,
                self.store.project,
                self.unit,
                "test",
                generation,
                inputs,
            ),
            f.kind,
            f.record_id,
        )

    def _head(self, f: d.Family) -> d.View:
        view = self.store.read_family(f.unit, f.action, f.kind, f.record_id)
        _readable(view)
        return view

    def previous(self) -> Plan | None:
        head = self._head(self.scope)
        if head.status == "missing" or head.record is None and not head.gaps:
            return None
        require(not head.gaps and head.version is not None, "check_store")
        if head.provenance is None:
            raise HarnessError("check_store")
        return self.archives.load(head.provenance.source_digest, Plan)

    def hook_key(self, name: str, *, local: bool = True) -> str:
        return self.archives.case(
            ("project-hook/" if local else "installed-hook/") + name
        )

    def _hook_files(
        self, report: Report | None, names: tuple[str, ...]
    ) -> tuple[PluginPin, ...] | None:
        if report is None:
            return None
        values = tuple(v for v in run.variables(names).values() if v)
        pins: list[PluginPin] = []
        for item in report.inventory:
            # Paths are always keyed. Only public, screened package labels
            # can accompany a digest in the historical reader.
            label = version = ""
            if (
                not item.local
                and item.version
                and item.name.isprintable()
                and item.version.isprintable()
                and not any(v in item.name or v in item.version for v in values)
                and leak.scan_fields(self.store.rules, [item.name, item.version]).ok
            ):
                label, version = item.name, item.version
            pins.append(
                PluginPin(
                    self.hook_key(item.name, local=item.local),
                    digest(item.digest, item.version, item.hooks),
                    item.local,
                    label,
                    version,
                )
            )
        return tuple(pins)

    def approve(
        self,
        argv: tuple[str, ...],
        snap: workspace.Snapshot,
        report: Report | None,
        *,
        timeout: int,
        expires: str,
        names: tuple[str, ...] = (),
        sources: tuple[str, ...] = (),
        exceptions: tuple[tuple[str, str, str, str], ...] = (),
    ) -> Approval:
        require(snap.dirty is False, "check_dirty")
        pinned = run.resolve(argv)
        require(report is None or run.direct(pinned), "check_inventory")
        if report is not None:
            require(
                report.exit == 0
                and not report.errors
                and not report.attempts
                and bool(report.selected)
                and len(report.kinds) == len(report.selected)
                and len(report.selected) == len(set(report.selected))
                and set(report.discovered)
                == set((*report.selected, *report.deselected))
                and len(report.discovered)
                == len(report.selected) + len(report.deselected)
                and len(set(report.discovered)) == len(report.discovered)
                and not report.working,
                "check_inventory",
            )
        rev, seq, generation = _counter(self._head(self.scope))
        self.archives.key(create=True)
        token = self.archives.case
        cases = tuple(map(token, report.selected)) if report else ()
        selected = set(cases)
        xfails = (
            tuple(key for key in map(token, report.xfails) if key in selected)
            if report
            else ()
        )
        owner = digest("person", self.unit, self.generation)
        approved = self._now()
        exceptions_signed = tuple(
            ExceptionCase(token(case), token(alt), token(reason), until)
            for case, alt, reason, until in exceptions
            if reason.strip()
        )
        optional = {w.case for w in exceptions_signed}
        require(
            len(exceptions_signed) == len(exceptions)
            and len(optional) == len(exceptions)
            and all(
                w.case in cases
                and w.alternate in cases
                and w.alternate not in optional
                and approved < w.expires <= expires
                for w in exceptions_signed
            ),
            "check_exception",
        )
        tag = self.archives.save_command(pinned, names, sources)
        plan = Plan(
            self.unit,
            self.generation,
            self.descriptor,
            owner,
            tag,
            digest(pinned[0]),
            run.runtime(pinned),
            timeout,
            expires,
            approved,
            digest(snap.commit, snap.tree, snap.manifest),
            report.controls if report else None,
            cases,
            xfails,
            exceptions_signed,
            tuple(map(token, report.deselected)) if report else (),
            report.kinds if report else (),
            self._hook_files(report, names),
            snap.commit if report else None,
        )
        proof = self.archives.save(plan)
        key = self._ref(self.scope, generation + 1, proof)
        body = d.Scope(
            1,
            plan.suite,
            plan.recorder,
            "recorder",
            owner,
            ("test",),
            (plan.suite,),
            (self.generation, self.descriptor, plan.inventory),
            (),
            expires,
        )
        provenance = d.Provenance(
            "person", self.generation, proof, owner, "person", self.generation
        )
        event = d.Event(key, secrets.token_hex(16), seq + 1, provenance, body)
        pin = self.store.append(event, expected_revision=rev).version
        return Approval(pin, plan, pinned, names, sources)

    def _plan(self, pin: d.VersionRef, body: d.Record, origin: d.Provenance) -> Plan:
        require(
            pin.ref.family == self.scope
            and pin.ref.key.input_digest == origin.source_digest
        )
        plan = self.archives.load(origin.source_digest, Plan)
        require(
            plan.unit == self.unit
            and _tagged(origin, "person", plan.generation)
            and origin.actor == plan.person
            and body
            == d.Scope(
                1,
                plan.suite,
                plan.recorder,
                "recorder",
                plan.person,
                ("test",),
                (plan.suite,),
                (plan.generation, plan.descriptor, plan.inventory),
                (),
                plan.expires,
            )
        )
        return plan

    def _permission(self, view: d.View) -> Approval:
        _readable(view)
        if (
            view.status != "current"
            or view.provenance is None
            or view.record is None
            or view.version is None
        ):
            raise HarnessError("project_unapproved")
        plan = self._plan(view.version, view.record, view.provenance)
        require(
            plan.generation == self.generation
            and plan.descriptor == self.descriptor
            and plan.approved_at <= self._now() < plan.expires,
            "project_unapproved",
        )
        argv, names, sources = self.archives.command(plan.command)
        require(
            digest(argv[0]) == plan.executable and run.resolve(argv) == argv,
            "project_recipe_changed",
        )
        run.variables(names)
        return Approval(view.version, plan, argv, names, sources)

    def permission(self) -> Approval:
        """A read-only authorization for a command whose admission could not be saved."""
        return self._permission(self._head(self.scope))

    def begin(self, snap: workspace.Snapshot) -> Start:
        # Only a definite failed comparison can be admitted again. No child
        # has been created and no event was published by the losing call.
        deadline = time.monotonic() + READ_BUDGET
        delay = 0.001
        while True:
            try:
                return self._begin(snap)
            except HarnessError as exc:
                if (
                    exc.code != "decision_conflict"
                    or time.monotonic() + delay >= deadline
                ):
                    raise
                time.sleep(delay * (0.5 + secrets.randbelow(500) / 1000))
                delay *= 2

    def _begin(self, snap: workspace.Snapshot) -> Start:
        scope, previous = self.store.check_many((self.scope, self.slot))
        approval = self._permission(scope)
        plan = approval.plan
        rev, seq, _ = _counter(previous)
        layout = workspace.source_roots(snap, approval.sources)
        inputs = Input(
            approval.pin,
            secrets.token_hex(32),
            snap.tree,
            snap.commit,
            snap.manifest,
            len(snap.files),
            snap.working,
            snap.dirty,
            self.worktree,
            run.adapter_version(),
            judge_version(),
            run.runtime(approval.argv),
            digest(layout.candidates, layout.explicit, layout.distribution),
            self._now(),
        )
        origin = _origin(plan, inputs)
        key = self._ref(
            self.slot, approval.pin.ref.key.scope_revision, origin.source_digest
        )
        body = d.Observation(
            approval.pin,
            "test",
            inputs.release,
            inputs.runtime,
            "local",
            "test",
            "recorder",
            inputs.admitted_at,
            d.ObservationStatus.UNMEASURED,
            d.Coverage(len(plan.cases), 0, plan.inventory),
            ("incomplete",),
        )
        event = d.Event(key, inputs.run[:32], seq + 1, origin, body)
        receipt = self.store.append(
            event,
            expected_revision=rev,
            preconditions=((self.scope, approval.pin.revision),),
        )
        require(not receipt.replayed, "check_incomplete")
        prior = (
            previous.version
            if isinstance(previous.record, d.Observation)
            and previous.record.parent == approval.pin
            else None
        )
        return Start(approval, receipt.version, inputs, prior)

    def current(self, start: Start) -> None:
        pin = start.approval.pin
        prior = start.previous
        if prior is not None:
            v, completed = self.store.check_many((pin, self._end(prior)))
            if completed.gaps:
                self.archives.recovery_warning = True
                prior = None
            elif completed.status == "missing":
                previous = prior
                prior = None
                with self.archives.optional_reference():
                    prior = self.archives.prior(previous)
        else:
            v = self.store.check_current(pin)
        _readable(v)
        if prior is not None:
            with self.archives.optional_reference():
                self.archives.remember(start.pin, prior)
        require(
            v.status == "current"
            and v.version == pin
            and v.fate is not None
            and v.fate.pin == pin
            and v.fate.interruption is None
            and start.approval.plan.generation == self.generation
            and self._now() < start.approval.plan.expires,
            "project_unapproved",
        )
        require(
            run.runtime(start.approval.argv) == start.inputs.runtime
            and run.adapter_version() == start.inputs.adapter,
            "check_runtime",
        )

    def _end(self, admission: d.VersionRef) -> d.Family:
        return d.Family(
            self.unit,
            "test",
            "observation",
            digest("finish", self.worktree, admission.to_dict()),
        )

    def _capture(
        self, start: Start, execution: run.Execution, created: int
    ) -> Measurement:
        plan = start.approval.plan
        i = start.inputs
        r = execution.report
        gap = execution.gap
        if (
            execution.runtime != i.runtime
            or run.adapter_version() != i.adapter
            or judge_version() != i.judge
        ):
            gap = "check_runtime"
        if not i.admitted_at <= execution.started <= execution.finished <= self._now():
            gap = "check_clock"
        if r and r.changed_plugins:
            gap = "check_changed_plugins"
        if r and not tested(r.version):
            gap = "check_pytest_version"
        if r and r.external is not None:
            gap = "check_external_import"
        if r and r.missing_source:
            gap = "check_unmapped_install"
        if r and r.working:
            gap = "check_working_import"
        token = self.archives.case
        dropped = tuple(map(token, r.deselected)) if r else ()
        # Only the exclusions explicitly confirmed with these same controls
        # are outside the approved invocation. A lost required case stays visible.
        excluded: set[str] = (
            set(dropped).intersection(plan.excluded)
            if r and r.controls == plan.controls
            else set()
        )
        found = (
            tuple(key for key in map(token, r.discovered) if key not in excluded)
            if r
            else ()
        )
        skipped: frozenset[str] = (
            frozenset(token(a.case) for a in r.attempts if a.outcome == "skipped")
            if r
            else frozenset()
        )
        inventory = c.inventory_digest(
            plan.selection(found, skipped=skipped, finished=execution.finished)
        )
        measurement = Measurement(
            i,
            plan.inventory,
            inventory,
            execution.started,
            execution.finished,
            execution.code,
            execution.status,
            cast(Literal["exit", "signal", "timeout", "cancelled"], execution.cause),
            execution.cleaned,
            execution.left_count,
            execution.remaining,
            gap,
            created,
            r.version if r else None,
            r.controls if r else None,
            bool(r and r.retry),
            found,
            tuple(map(token, r.selected)) if r else (),
            tuple(key for key in dropped if key not in excluded),
            tuple(
                Case(
                    token(a.case),
                    a.number,
                    cast(c.Disposition, a.outcome),
                    a.called,
                    a.phases,
                    a.starts,
                    a.returns,
                    a.active,
                )
                for a in r.attempts
            )
            if r
            else (),
            r.errors if r else 0,
            r.exit if r else None,
            r.copied if r else 0,
            r.origins if r else None,
            r.kinds if r else (),
            hook_files=self._hook_files(r, start.approval.names),
        )
        if not measurement.gap and (problem := measurement.observation_gap(plan)):
            measurement = replace(measurement, gap=problem)
        return measurement

    def _terminal(
        self, plan: Plan, m: Measurement, answer: c.CoverageOutcome | None, tag: str
    ) -> d.Observation:
        i = m.inputs
        expected = set(plan.cases).union(m.discovered)
        observed = {a.case_id for a in m.attempts if a.outcome != "skipped"}
        if answer:
            observed.update(answer.waived)
        status = d.ObservationStatus
        gaps: tuple[d.Gap, ...]
        if m.cause == "timeout":
            gaps = ("timeout",)
        elif m.cause == "cancelled":
            gaps = ("cancelled",)
        elif m.code:
            gaps = ("failed",)
        elif m.gap:
            gaps = ("unverifiable",)
        elif answer is None:
            gaps = ("unmeasured",)
        elif answer.status == "complete" and answer.verdict == "allow":
            gaps = ()
        else:
            gaps = ("incomplete",)
        result = status.OK if not gaps else status.FAILED if m.code else status.DEGRADED
        if answer is None and not m.code:
            result = status.UNMEASURED
        coverage = d.Coverage(
            len(expected), len(expected & observed), m.run_inventory, tag
        )
        return d.Observation(
            i.grant,
            "gate",
            i.release,
            i.runtime,
            "local",
            "test",
            "recorder",
            m.finished,
            result,
            coverage,
            gaps,
            gate=m.gate(plan),
        )

    def finish(
        self, start: Start, execution: run.Execution, *, created: int = 0
    ) -> Reading:
        plan = start.approval.plan
        m = self._capture(start, execution, created)
        outcome = _judge(plan, m)
        if outcome:
            m = replace(m, issued=_answer(outcome))
        ref = self._ref(
            self._end(start.pin),
            start.pin.ref.key.scope_revision,
            start.pin.ref.key.input_digest,
        )
        with self.archives.publishing(m, ref.family) as tag:
            body = self._terminal(plan, m, outcome, tag)
            event = d.Event(
                ref,
                digest("finish", start.pin.to_dict())[:32],
                1,
                _origin(plan, m.inputs),
                body,
            )

            def deliver() -> d.Receipt:
                return self.store.append(
                    event,
                    expected_revision=0,
                    preconditions=((self.scope, start.approval.pin.revision),),
                )

            try:
                receipt = deliver()
            except HarnessError as exc:
                if exc.code not in ("state_lock_busy", "decision_gap", "file_io_error"):
                    raise
                # Re-deliver only the exact, already measured event. A successful
                # replay still needs an independent check of its current version.
                time.sleep(0.005 + secrets.randbelow(10) / 1000)
                receipt = deliver()
            if receipt.replayed:
                view = self.store.check_current(receipt.version)
                _readable(view)
                require(
                    view.status == "current" and not view.gaps and view.record == body
                )
            if start.previous is not None:
                with self.archives.optional_reference():
                    self.archives.forget(start.pin)
            return Reading(plan, m, outcome, tag)

    def latest(self) -> Reading | None:
        head = self._head(self.slot)
        if head.status == "missing":
            return None
        if (
            head.gaps
            or head.version is None
            or not isinstance(head.record, d.Observation)
        ):
            raise HarnessError("check_store")
        start = head.version
        grant = head.record.parent
        marker, authority, terminal = self.store.check_many(
            (start, grant, self._end(start))
        )
        _readable(marker, authority, terminal)
        require(
            marker.version == start
            and marker.record == head.record
            and marker.fate is not None
            and marker.fate.pin == start
            and marker.fate.worst is None,
            "check_race",
        )
        fate = authority.fate
        if (
            fate is None
            or fate.pin != grant
            or fate.interruption
            or not isinstance(fate.original.body, d.Scope)
        ):
            raise HarnessError("check_unverified")
        dated = claims.scope_ended(grant, authority)
        try:
            plan = self._plan(grant, fate.original.body, fate.original.provenance)
        except HarnessError as exc:
            if (
                exc.code == "check_shape"
                and terminal.status == "current"
                and isinstance(terminal.record, d.Observation)
                and terminal.record.parent == grant
            ):
                raise UnreadableFormat(terminal.record.observed_at) from None
            raise
        require(
            dated
            or (
                authority.status == "current"
                and authority.version == grant
                and plan.generation == self.generation
                and plan.descriptor == self.descriptor
            )
        )
        require(dated or marker.status == "current")
        observed = head.record
        provenance = head.provenance
        previous_finish = False
        if terminal.status == "missing":
            # Never cover a current unfinished check with an earlier success.
            # Only ordinary expiry permits a separate, explicitly dated count.
            prior = None
            if dated and fate.expired:
                with self.archives.optional_reference():
                    prior = self.archives.prior(start)
            if prior is None:
                return Reading(plan, None, None, "", dated)
            require(prior.ref.family == self.slot and prior.position < start.position)
            previous, checked, terminal = self.store.check_many(
                (prior, grant, self._end(prior))
            )
            _readable(previous, checked, terminal)
            require(
                previous.version == start
                and previous.fate is not None
                and previous.fate.pin == prior
                and checked.fate is not None
                and checked.fate.pin == grant
                and checked.fate.scope_ended
                and checked.fate.expired,
                "check_race",
            )
            assert previous.fate
            original = previous.fate.original
            if (
                not isinstance(original.body, d.Observation)
                or original.body.parent != grant
            ):
                raise HarnessError("check_unverified")
            observed = original.body
            provenance = original.provenance
            start = prior
            previous_finish = True
        pin = terminal.version
        body = terminal.record
        if (
            pin is None
            or not isinstance(body, d.Observation)
            or body.coverage.result is None
        ):
            raise HarnessError("check_unverified")
        require(
            (dated or terminal.status == "current")
            and pin.revision == terminal.sequence == 1
        )
        tag = body.coverage.result
        require(body.parent == grant and body.subject == "gate")
        try:
            m = self.archives.load(tag, Measurement)
        except HarnessError as exc:
            if exc.code == "check_shape":
                raise UnreadableFormat(body.observed_at) from None
            raise
        i = m.inputs
        require(
            i.grant == grant
            and i.worktree == self.worktree
            and start.event_id == i.run[:32]
            and start.ref.key.input_digest
            == pin.ref.key.input_digest
            == digest(i.to_dict())
            and provenance == terminal.provenance == _origin(plan, i)
            and observed.observed_at == i.admitted_at
            and observed.coverage.inventory == plan.inventory
            and m.finished == body.observed_at
            and m.approved_inventory == observed.coverage.inventory
            and m.run_inventory == body.coverage.inventory
            and i.runtime == body.runtime
            and body.gate is not None
            and body.gate.exit == m.code
        )
        earlier = i.judge != judge_version() or i.adapter != run.adapter_version()
        reversed_clock = body.observed_at > self._now()
        if earlier or reversed_clock or previous_finish:
            return Reading(
                plan,
                m,
                None,
                tag,
                dated,
                earlier=earlier,
                clock_reversed=reversed_clock,
                previous_finish=previous_finish,
            )
        outcome = _judge(plan, m)
        require(body == self._terminal(plan, m, outcome, tag))
        return Reading(plan, m, outcome, tag, dated)
